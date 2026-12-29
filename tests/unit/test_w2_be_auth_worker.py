"""Unit tests for Wave 2A Backend Auth OTP Hardening, Embedded Worker Resilience & Security Headers.

Covers:
- MW-033: `POST /v1/auth/email/otp:request` reauth Bearer+ownership gate, per-IP & per-(IP,email)
          TokenBucketRateLimiter enforcement (plus `otp:verify` IP rate limiting), and active login
          OTP preservation against unauthenticated spam invalidation.
- MW-035: Embedded worker `install_signal_handlers=False` & graceful `stop_event` shutdown,
          `PeriodicScheduler` time-bucket in-memory caching (eliminating idle write-tx hammering),
          adaptive idle polling backoff, resilient transient DB error supervision (zero-PII logs),
          and `/readyz` embedded worker liveness probe.
- MW-036: All 6 HTTP security headers across GET/HEAD/error responses, `HEAD /` 200 OK, and zero
          OpenAPI snapshot drift.
"""

from __future__ import annotations

import asyncio
import json
import signal
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import UUID

import httpx
import pytest
from fastapi import FastAPI
from httpx import ASGITransport
from sqlalchemy import Table, select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.ext.compiler import compiles

from mindweave.core.clock import ManualClock
from mindweave.core.config import Settings
from mindweave.core.crypto import EnvelopeCipher, EnvKekProvider
from mindweave.core.db import Base
from mindweave.core.dependencies import AppContainer
from mindweave.core.errors import RateLimitedError, register_exception_handlers
from mindweave.core.idempotency import IdempotencyService
from mindweave.core.ids import new_id
from mindweave.core.orm import (
    AuditLogRow,
    AuthIdentityRow,
    BackgroundJobRow,
    ConsumedReauthJtiRow,
    EmailOtpChallengeRow,
    RefreshTokenRow,
    UserKeyRow,
    UserPreferenceRow,
    UserRow,
)
from mindweave.core.ratelimit import QuotaService, TokenBucketRateLimiter
from mindweave.core.security import TokenService
from mindweave.core.storage import LocalEncryptedBlobStore
from mindweave.main import create_app
from mindweave.modules.identity.api.router import router as identity_router
from mindweave.modules.identity.application.service import IdentityService
from mindweave.modules.identity.domain.models import OtpPurpose
from mindweave.shared.events import EventBus
from mindweave.shared.scopes import UserScope
from mindweave.tools.export_openapi import generate_openapi_dict
from mindweave.workers.runner import WorkerRunner
from mindweave.workers.scheduler import PeriodicScheduler, PeriodicTaskSpec


@compiles(JSONB, "sqlite")
def _compile_jsonb_sqlite(_type: Any, _compiler: Any, **_kw: Any) -> str:
    return "JSON"


_SQLITE_TABLES: tuple[Table, ...] = (
    UserRow.__table__,  # type: ignore[assignment]
    AuthIdentityRow.__table__,
    EmailOtpChallengeRow.__table__,
    RefreshTokenRow.__table__,
    ConsumedReauthJtiRow.__table__,
    BackgroundJobRow.__table__,
    AuditLogRow.__table__,
    UserKeyRow.__table__,
    UserPreferenceRow.__table__,
)


class _SqliteDatabaseManager:
    """In-memory SQLite DatabaseManager stand-in for fast unit testing without PostgreSQL."""

    def __init__(self) -> None:
        self._engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        self._factory = async_sessionmaker(self._engine, expire_on_commit=False, autoflush=False)
        self.system_session_opens: int = 0

    async def init_schema(self) -> None:
        async with self._engine.begin() as conn:
            await conn.run_sync(
                lambda sync_conn: Base.metadata.create_all(sync_conn, tables=list(_SQLITE_TABLES))
            )

    @asynccontextmanager
    async def system_session(self) -> AsyncIterator[AsyncSession]:
        self.system_session_opens += 1
        async with self._factory() as session:
            async with session.begin():
                yield session

    @asynccontextmanager
    async def user_session(self, scope: UserScope) -> AsyncIterator[AsyncSession]:
        del scope
        async with self._factory() as session:
            async with session.begin():
                yield session

    async def dispose(self) -> None:
        await self._engine.dispose()


class _RecordingOtpSender:
    """In-memory OTP sender recording deliveries for assertions (works in prod settings too)."""

    def __init__(self) -> None:
        self.deliveries: list[tuple[str, str, OtpPurpose]] = []

    async def send_otp(
        self,
        *,
        email: str,
        otp_code: str,
        purpose: OtpPurpose,
        expires_in_seconds: int,
    ) -> None:
        del expires_in_seconds
        self.deliveries.append((email, otp_code, purpose))


async def _build_sqlite_container(
    tmp_path: Path,
    *,
    settings: Settings | None = None,
    clock: ManualClock | None = None,
    otp_sender: _RecordingOtpSender | None = None,
) -> tuple[AppContainer, _SqliteDatabaseManager]:
    resolved_settings = settings or Settings(
        _env_file=None,
        environment="test",
        blob_storage_dir=tmp_path / "blobs",
        allow_dev_mock_apple_auth=True,
        expose_dev_otp_in_response=True,
    )
    clk = clock or ManualClock(datetime(2026, 11, 15, 8, 0, 0, tzinfo=UTC))
    db = _SqliteDatabaseManager()
    await db.init_schema()
    kek = EnvKekProvider(kek_hex=resolved_settings.kek_hex, kek_id=resolved_settings.kek_id)
    cipher = EnvelopeCipher(kek)
    tokens = TokenService(
        secret=resolved_settings.jwt_secret,
        issuer=resolved_settings.jwt_issuer,
        access_ttl_seconds=resolved_settings.access_token_ttl_seconds,
        reauth_ttl_seconds=resolved_settings.reauth_token_ttl_seconds,
    )
    storage = LocalEncryptedBlobStore(resolved_settings.blob_storage_dir, cipher)
    extras: dict[str, Any] = {}
    if otp_sender is not None:
        extras["otp_sender"] = otp_sender
    container = AppContainer(
        settings=resolved_settings,
        db=db,  # type: ignore[arg-type]
        clock=clk,
        cipher=cipher,
        tokens=tokens,
        storage=storage,
        idempotency=IdempotencyService(clk, cipher=cipher),
        rate_limiter=TokenBucketRateLimiter(),
        quotas=QuotaService(clk),
        events=EventBus(),
        extras=extras,
    )
    return container, db


def _build_identity_app(container: AppContainer) -> FastAPI:
    app = FastAPI()
    app.state.container = container
    register_exception_handlers(app)
    app.include_router(identity_router, prefix="/v1")
    return app


# ============================================================================
# MW-033: OTP Request Hardening (Reauth Gate, Active OTP Shield, IP Limits)
# ============================================================================


@pytest.mark.asyncio
async def test_mw033_reauth_otp_request_requires_bearer_and_email_ownership(
    tmp_path: Path,
) -> None:
    clock = ManualClock(datetime(2026, 11, 15, 8, 0, 0, tzinfo=UTC))
    sender = _RecordingOtpSender()
    container, db = await _build_sqlite_container(tmp_path, clock=clock, otp_sender=sender)
    try:
        app = _build_identity_app(container)
        async with httpx.AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            # Provision User A (email OTP), User B (email OTP), and User C (Apple + displayEmail)
            req_a = await client.post(
                "/v1/auth/email/otp:request",
                json={"email": "victim@example.com", "purpose": "login"},
            )
            assert req_a.status_code == 200
            ver_a = await client.post(
                "/v1/auth/email/otp:verify",
                json={
                    "challengeId": req_a.json()["challengeId"],
                    "email": "victim@example.com",
                    "code": req_a.json()["devOtpCode"],
                },
            )
            assert ver_a.status_code == 200
            token_a = ver_a.json()["accessToken"]

            req_b = await client.post(
                "/v1/auth/email/otp:request",
                json={"email": "attacker@example.com", "purpose": "login"},
            )
            assert req_b.status_code == 200
            ver_b = await client.post(
                "/v1/auth/email/otp:verify",
                json={
                    "challengeId": req_b.json()["challengeId"],
                    "email": "attacker@example.com",
                    "code": req_b.json()["devOtpCode"],
                },
            )
            assert ver_b.status_code == 200
            token_b = ver_b.json()["accessToken"]

            apple_c = await client.post(
                "/v1/auth/apple",
                json={
                    "identityToken": "dev_apple:mw033-apple-user",
                    "displayEmail": "apple.owner@example.com",
                },
            )
            assert apple_c.status_code == 200
            token_c = apple_c.json()["accessToken"]

            deliveries_before_attacks = len(sender.deliveries)

            # 1. Unauthenticated purpose="reauth" MUST be rejected with 401
            unauth_reauth = await client.post(
                "/v1/auth/email/otp:request",
                json={"email": "victim@example.com", "purpose": "reauth"},
            )
            assert unauth_reauth.status_code == 401

            # 2. Non-Bearer / invalid Bearer on purpose="reauth" -> 401
            basic_reauth = await client.post(
                "/v1/auth/email/otp:request",
                headers={"Authorization": "Basic dXNlcjpwYXNz"},
                json={"email": "victim@example.com", "purpose": "reauth"},
            )
            assert basic_reauth.status_code == 401

            bad_bearer_reauth = await client.post(
                "/v1/auth/email/otp:request",
                headers={"Authorization": "Bearer not-a-valid-jwt"},
                json={"email": "victim@example.com", "purpose": "reauth"},
            )
            assert bad_bearer_reauth.status_code == 401

            # 3. Authenticated User B requesting reauth for User A's email -> 403 Forbidden!
            cross_user_reauth = await client.post(
                "/v1/auth/email/otp:request",
                headers={"Authorization": f"Bearer {token_b}"},
                json={"email": "victim@example.com", "purpose": "reauth"},
            )
            assert cross_user_reauth.status_code == 403

            # ZERO emails sent and ZERO reauth rows created by any of those 4 blocked attacks!
            assert len(sender.deliveries) == deliveries_before_attacks
            async with db.system_session() as sess:
                reauth_rows = list(
                    (
                        await sess.scalars(
                            select(EmailOtpChallengeRow).where(
                                EmailOtpChallengeRow.purpose == OtpPurpose.REAUTH.value
                            )
                        )
                    ).all()
                )
                assert reauth_rows == []

            # 4. Authenticated owner (case-insensitive email) succeeds & reauth resend supersedes prior reauth
            reauth_1 = await client.post(
                "/v1/auth/email/otp:request",
                headers={"Authorization": f"Bearer {token_a}"},
                json={"email": "  VICTIM@Example.COM ", "purpose": "reauth"},
            )
            assert reauth_1.status_code == 200
            reauth_2 = await client.post(
                "/v1/auth/email/otp:request",
                headers={"Authorization": f"Bearer {token_a}"},
                json={"email": "victim@example.com", "purpose": "reauth"},
            )
            assert reauth_2.status_code == 200

            old_reauth_ver = await client.post(
                "/v1/auth/email/otp:verify",
                headers={"Authorization": f"Bearer {token_a}"},
                json={
                    "challengeId": reauth_1.json()["challengeId"],
                    "email": "victim@example.com",
                    "code": reauth_1.json()["devOtpCode"],
                },
            )
            assert old_reauth_ver.status_code == 401
            assert old_reauth_ver.json()["code"] == "otp_already_consumed"

            ok_reauth_ver = await client.post(
                "/v1/auth/email/otp:verify",
                headers={"Authorization": f"Bearer {token_a}"},
                json={
                    "challengeId": reauth_2.json()["challengeId"],
                    "email": "victim@example.com",
                    "code": reauth_2.json()["devOtpCode"],
                },
            )
            assert ok_reauth_ver.status_code == 200
            assert ok_reauth_ver.json()["reauthToken"]

            # 5. Apple-provisioned user with encrypted contact_enc can request reauth for own email
            apple_reauth = await client.post(
                "/v1/auth/email/otp:request",
                headers={"Authorization": f"Bearer {token_c}"},
                json={"email": "apple.owner@example.com", "purpose": "reauth"},
            )
            assert apple_reauth.status_code == 200

            # 6. Stale/invalid Bearer header on purpose="login" does NOT break legitimate re-login
            login_with_stale_bearer = await client.post(
                "/v1/auth/email/otp:request",
                headers={"Authorization": "Bearer expired-or-stale-jwt"},
                json={"email": "fresh.login@example.com", "purpose": "login"},
            )
            assert login_with_stale_bearer.status_code == 200
    finally:
        await db.dispose()


@pytest.mark.asyncio
async def test_mw033_unauthenticated_login_spam_preserves_victim_active_otp(
    tmp_path: Path,
) -> None:
    clock = ManualClock(datetime(2026, 11, 15, 8, 0, 0, tzinfo=UTC))
    container, db = await _build_sqlite_container(tmp_path, clock=clock)
    try:
        app = _build_identity_app(container)
        async with httpx.AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            # 1. Victim requests a login OTP
            victim_req = await client.post(
                "/v1/auth/email/otp:request",
                json={"email": "dos.victim@example.com", "purpose": "login"},
            )
            assert victim_req.status_code == 200
            victim_cid = victim_req.json()["challengeId"]
            victim_code = victim_req.json()["devOtpCode"]

            # 2. Attacker spams login OTP request right after (t + 2s)
            clock.advance(seconds=2)
            attacker_req = await client.post(
                "/v1/auth/email/otp:request",
                json={"email": "dos.victim@example.com", "purpose": "login"},
            )
            assert attacker_req.status_code == 200
            attacker_cid = attacker_req.json()["challengeId"]
            attacker_code = attacker_req.json()["devOtpCode"]

            # 3. Victim's original unexpired OTP MUST STILL SUCCEED (NOT wiped with 401!)
            victim_verify = await client.post(
                "/v1/auth/email/otp:verify",
                json={
                    "challengeId": victim_cid,
                    "email": "dos.victim@example.com",
                    "code": victim_code,
                },
            )
            assert victim_verify.status_code == 200
            assert victim_verify.json()["accessToken"]

            # 4. Once victim logs in, the sibling spam challenge MUST also be invalidated immediately
            sibling_verify = await client.post(
                "/v1/auth/email/otp:verify",
                json={
                    "challengeId": attacker_cid,
                    "email": "dos.victim@example.com",
                    "code": attacker_code,
                },
            )
            assert sibling_verify.status_code == 401
            assert sibling_verify.json()["code"] == "otp_already_consumed"

            # 5. Stale challenges older than OTP_ACTIVE_PROTECTION_SECONDS ARE pruned on fresh reissue
            stale_req = await client.post(
                "/v1/auth/email/otp:request",
                json={"email": "stale.prune@example.com", "purpose": "login"},
            )
            assert stale_req.status_code == 200
            clock.advance(seconds=IdentityService.OTP_ACTIVE_PROTECTION_SECONDS + 1)

            fresh_req = await client.post(
                "/v1/auth/email/otp:request",
                json={"email": "stale.prune@example.com", "purpose": "login"},
            )
            assert fresh_req.status_code == 200

            stale_verify = await client.post(
                "/v1/auth/email/otp:verify",
                json={
                    "challengeId": stale_req.json()["challengeId"],
                    "email": "stale.prune@example.com",
                    "code": stale_req.json()["devOtpCode"],
                },
            )
            assert stale_verify.status_code == 401
            assert stale_verify.json()["code"] == "otp_already_consumed"

            fresh_verify = await client.post(
                "/v1/auth/email/otp:verify",
                json={
                    "challengeId": fresh_req.json()["challengeId"],
                    "email": "stale.prune@example.com",
                    "code": fresh_req.json()["devOtpCode"],
                },
            )
            assert fresh_verify.status_code == 200
    finally:
        await db.dispose()


@pytest.mark.asyncio
async def test_mw033_per_ip_and_per_ip_email_rate_limits_prevent_victim_lockout(
    tmp_path: Path,
) -> None:
    clock = ManualClock(datetime(2026, 11, 15, 8, 0, 0, tzinfo=UTC))
    sender = _RecordingOtpSender()
    prod_settings = Settings(
        _env_file=None,
        environment="prod",
        ai_primary_provider="dashscope",
        kek_hex="bb" * 32,
        jwt_secret="p" * 40,
        blob_storage_dir=tmp_path / "blobs-prod",
        allow_local_blob_storage_in_prod=True,
        cors_origins=["https://mindweave.app"],
    )
    container, db = await _build_sqlite_container(
        tmp_path, settings=prod_settings, clock=clock, otp_sender=sender
    )
    try:
        service = IdentityService(container, otp_sender=sender)

        # 1. Single attacker IP cannot exhaust victim's 5/min global email quota in prod (cap=2/IP/email)
        for _ in range(IdentityService.OTP_REQUEST_IP_EMAIL_CAPACITY_PROD):
            res = await service.request_email_otp(
                email="target.victim@example.com",
                purpose=OtpPurpose.LOGIN,
                client_ip="198.51.100.9",
            )
            assert res.dev_otp_code is None

        with pytest.raises(RateLimitedError) as exc_info:
            await service.request_email_otp(
                email="target.victim@example.com",
                purpose=OtpPurpose.LOGIN,
                client_ip="198.51.100.9",
            )
        assert exc_info.value.extensions.get("retryAfterSeconds", 0) >= 1

        # Legitimate victim on a different IP STILL succeeds immediately!
        victim_res = await service.request_email_otp(
            email="target.victim@example.com",
            purpose=OtpPurpose.LOGIN,
            client_ip="203.0.113.42",
        )
        assert victim_res.challenge_id

        # 2. Per-IP spray across distinct emails is capped at OTP_REQUEST_IP_CAPACITY_PROD (10/min)
        for idx in range(IdentityService.OTP_REQUEST_IP_CAPACITY_PROD):
            await service.request_email_otp(
                email=f"spray.{idx}@example.com",
                purpose=OtpPurpose.LOGIN,
                client_ip="198.51.100.77",
            )
        with pytest.raises(RateLimitedError):
            await service.request_email_otp(
                email="spray.overflow@example.com",
                purpose=OtpPurpose.LOGIN,
                client_ip="198.51.100.77",
            )

        # 3. Per-IP `otp:verify` flood is capped at OTP_VERIFY_IP_CAPACITY_PROD (20/min)
        dummy_cid = new_id()
        for _ in range(IdentityService.OTP_VERIFY_IP_CAPACITY_PROD):
            with pytest.raises(Exception) as verify_exc:
                await service.verify_email_otp(
                    challenge_id=dummy_cid,
                    email="target.victim@example.com",
                    code="123456",
                    client_ip="198.51.100.88",
                )
            assert not isinstance(verify_exc.value, RateLimitedError)

        with pytest.raises(RateLimitedError):
            await service.verify_email_otp(
                challenge_id=dummy_cid,
                email="target.victim@example.com",
                code="123456",
                client_ip="198.51.100.88",
            )
    finally:
        await db.dispose()

    # 4. In `dev` / `test`, localhost bursts up to dev cap succeed cleanly (never breaking tests),
    #    while excessive IP floods still hit 429, and `dev` still caps single-IP per-email at 3 < 5!
    dev_settings = Settings(
        _env_file=None,
        environment="dev",
        blob_storage_dir=tmp_path / "blobs-dev",
        expose_dev_otp_in_response=True,
    )
    dev_container, dev_db = await _build_sqlite_container(
        tmp_path, settings=dev_settings, clock=clock, otp_sender=sender
    )
    try:
        dev_service = IdentityService(dev_container, otp_sender=sender)
        for _ in range(IdentityService.OTP_REQUEST_IP_EMAIL_CAPACITY_DEV):
            await dev_service.request_email_otp(
                email="dev.victim@example.com",
                purpose=OtpPurpose.LOGIN,
                client_ip="198.51.100.10",
            )
        with pytest.raises(RateLimitedError):
            await dev_service.request_email_otp(
                email="dev.victim@example.com",
                purpose=OtpPurpose.LOGIN,
                client_ip="198.51.100.10",
            )
        # Victim on another IP is NOT locked out in dev either!
        ok_dev_victim = await dev_service.request_email_otp(
            email="dev.victim@example.com",
            purpose=OtpPurpose.LOGIN,
            client_ip="203.0.113.99",
        )
        assert ok_dev_victim.challenge_id

        # Loopback multi-request burst up to 20 different emails succeeds, then 31st triggers 429
        for idx in range(IdentityService.OTP_REQUEST_IP_CAPACITY_DEV):
            await dev_service.request_email_otp(
                email=f"local.{idx}@example.com",
                purpose=OtpPurpose.LOGIN,
                client_ip="127.0.0.1",
            )
        with pytest.raises(RateLimitedError):
            await dev_service.request_email_otp(
                email="local.overflow@example.com",
                purpose=OtpPurpose.LOGIN,
                client_ip="127.0.0.1",
            )
    finally:
        await dev_db.dispose()


# ============================================================================
# MW-035: Embedded Worker Signal Safety, Zero Idle Writes & Resilient Loop
# ============================================================================


@pytest.mark.asyncio
async def test_mw035_embedded_worker_signal_safety_graceful_stop_and_readyz_liveness(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = Settings(
        _env_file=None,
        environment="test",
        embed_worker_in_api=True,
        blob_storage_dir=tmp_path / "blobs-worker",
    )
    container, db = await _build_sqlite_container(tmp_path, settings=settings)

    # Track any signal handler registrations on the running event loop
    loop = asyncio.get_running_loop()
    registered_signals: list[int] = []
    removed_signals: list[int] = []

    def _spy_add_signal_handler(sig: int, callback: Any, *args: Any) -> None:
        del callback, args
        registered_signals.append(sig)

    def _spy_remove_signal_handler(sig: int) -> bool:
        removed_signals.append(sig)
        return True

    monkeypatch.setattr(loop, "add_signal_handler", _spy_add_signal_handler)
    monkeypatch.setattr(loop, "remove_signal_handler", _spy_remove_signal_handler)

    try:
        # Use a lightweight runner wired to our SQLite container so lifespan never touches PG
        fake_scheduler = PeriodicScheduler(
            db,  # type: ignore[arg-type]
            queue=_InMemoryFakeQueue(),  # type: ignore[arg-type]
            clock=container.clock,
        )
        embedded_runner = WorkerRunner(
            db,  # type: ignore[arg-type]
            clock=container.clock,
            scheduler=fake_scheduler,
        )
        monkeypatch.setattr(
            "mindweave.workers.__main__.build_default_worker_runner",
            lambda _c: embedded_runner,
        )

        app = create_app(container=container)
        async with app.router.lifespan_context(app):
            await asyncio.sleep(0.03)
            # 1. Embedded mode MUST NOT register SIGINT/SIGTERM handlers (preserves Uvicorn signals!)
            assert registered_signals == []
            worker_task = app.state.embedded_worker_task
            assert worker_task is not None
            assert not worker_task.done()

            async with httpx.AsyncClient(
                transport=ASGITransport(app=app), base_url="http://testserver"
            ) as client:
                ready_ok = await client.get("/readyz")
                assert ready_ok.status_code == 200
                assert ready_ok.json() == {"status": "ready", "database": "ok"}

                # 2. If embedded worker task dies unexpectedly, /readyz MUST report 503 worker_unavailable
                dead_task: asyncio.Task[None] = asyncio.create_task(asyncio.sleep(0))
                await dead_task
                app.state.embedded_worker_task = dead_task
                ready_dead = await client.get("/readyz")
                assert ready_dead.status_code == 503
                assert ready_dead.json()["code"] == "worker_unavailable"
                # Restore live task so lifespan teardown shuts it down cleanly
                app.state.embedded_worker_task = worker_task

        # 3. After lifespan exit, embedded worker stopped cleanly via stop_event!
        assert worker_task.done()
        assert not worker_task.cancelled()
        assert app.state.embedded_worker_task is None

        # 4. Standalone mode (install_signal_handlers=True) DOES install & clean up SIGINT/SIGTERM
        standalone_stop = asyncio.Event()
        standalone_stop.set()
        await embedded_runner.run_forever(
            poll_interval=0.05,
            stop_event=standalone_stop,
            install_signal_handlers=True,
        )
        assert signal.SIGINT in registered_signals
        assert signal.SIGTERM in registered_signals
        assert signal.SIGINT in removed_signals
        assert signal.SIGTERM in removed_signals
    finally:
        await db.dispose()


class _InMemoryFakeQueue:
    """In-memory JobQueuePort test double counting enqueue calls and deduplicating by idempotency_key."""

    def __init__(self) -> None:
        self.enqueue_calls: int = 0
        self.fail_next: bool = False
        self._by_key: dict[str, UUID] = {}

    async def enqueue(
        self,
        session: AsyncSession,
        *,
        task_name: str,
        payload: dict[str, Any],
        user_id: UUID | None = None,
        run_at: datetime | None = None,
        idempotency_key: str | None = None,
        max_attempts: int = 5,
    ) -> UUID:
        del session, task_name, payload, user_id, run_at, max_attempts
        self.enqueue_calls += 1
        if self.fail_next:
            self.fail_next = False
            raise RuntimeError("transient DB write failure for user@example.com")
        if idempotency_key is not None and idempotency_key in self._by_key:
            return self._by_key[idempotency_key]
        jid = new_id()
        if idempotency_key is not None:
            self._by_key[idempotency_key] = jid
        return jid


@pytest.mark.asyncio
async def test_mw035_periodic_scheduler_bucket_cache_eliminates_idle_writes(
    tmp_path: Path,
) -> None:
    clock = ManualClock(datetime(2026, 11, 15, 8, 0, 0, tzinfo=UTC))
    _, db = await _build_sqlite_container(tmp_path, clock=clock)
    queue = _InMemoryFakeQueue()
    try:
        scheduler = PeriodicScheduler(
            db,  # type: ignore[arg-type]
            queue,  # type: ignore[arg-type]
            clock=clock,
            tasks=(
                PeriodicTaskSpec(task_name="reminders.scan_due", interval_seconds=60),
                PeriodicTaskSpec(task_name="inbox.expire_venting", interval_seconds=900),
                PeriodicTaskSpec(
                    task_name="maintenance.purge_soft_deleted", interval_seconds=86400
                ),
            ),
        )

        # First tick writes all 3 buckets once (1 session, 3 enqueues)
        ids_t0 = await scheduler.tick()
        assert len(ids_t0) == 3
        assert db.system_session_opens == 1
        assert queue.enqueue_calls == 3

        # 60 repeated idle ticks within the same minute -> ZERO DB sessions and ZERO enqueues!
        for _ in range(60):
            clock.advance(seconds=0.5)
            ids_idle = await scheduler.tick()
            assert ids_idle == ids_t0
        assert db.system_session_opens == 1
        assert queue.enqueue_calls == 3

        # Crossing the 60s boundary enqueues ONLY the 1 due task (reminders.scan_due)!
        clock.advance(seconds=31)
        ids_min1 = await scheduler.tick()
        assert ids_min1[0] != ids_t0[0]
        assert ids_min1[1:] == ids_t0[1:]
        assert db.system_session_opens == 2
        assert queue.enqueue_calls == 4

        # Transient DB failure when bucket advances MUST NOT poison the cache
        clock.advance(seconds=60)
        queue.fail_next = True
        with pytest.raises(RuntimeError, match="transient DB write failure"):
            await scheduler.tick()

        ids_min2 = await scheduler.tick()
        assert ids_min2[0] != ids_min1[0]
        assert ids_min2[1:] == ids_t0[1:]
    finally:
        await db.dispose()


@pytest.mark.asyncio
async def test_mw035_worker_runner_adaptive_idle_backoff_and_transient_db_resilience(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = ManualClock(datetime(2026, 11, 15, 8, 0, 0, tzinfo=UTC))
    _, db = await _build_sqlite_container(tmp_path, clock=clock)
    try:
        runner = WorkerRunner(db, clock=clock)  # type: ignore[arg-type]
        stop_event = asyncio.Event()

        # Script ticks:
        # 1..3: transient DB errors (must survive with exponential backoff + zero-PII log!)
        # 4..7: idle (processed=0 -> adaptive backoff 0.01 -> 0.02 -> 0.04 -> 0.08)
        # 8: busy (processed=1 -> resets idle interval back to 0.01)
        # 9: idle (processed=0 -> waits 0.01 again, then stops!)
        outcomes: list[int | Exception] = [
            ConnectionError("PG hiccup for leak@example.com phone 13812345678"),
            TimeoutError("statement timeout raw_text=秘密内容"),
            RuntimeError("connection reset"),
            0,
            0,
            0,
            0,
            1,
            0,
        ]
        call_idx = 0

        async def _scripted_run_once() -> int:
            nonlocal call_idx
            item = outcomes[call_idx]
            call_idx += 1
            if isinstance(item, Exception):
                raise item
            return item

        recorded_waits: list[float] = []

        async def _spy_wait_for(awaitable: Any, **kwargs: Any) -> Any:
            wait_sec = kwargs.get("timeout")
            if isinstance(wait_sec, int | float):
                recorded_waits.append(round(float(wait_sec), 4))
            # Close the coroutine immediately and simulate timeout without real sleeping
            if hasattr(awaitable, "close"):
                awaitable.close()
            if call_idx >= len(outcomes):
                stop_event.set()
                return True
            raise TimeoutError

        logged_events: list[tuple[str, dict[str, Any]]] = []

        def _spy_error(event_name: str, **kwargs: Any) -> None:
            logged_events.append((event_name, kwargs))

        def _spy_info(event_name: str, **kwargs: Any) -> None:
            logged_events.append((event_name, kwargs))

        monkeypatch.setattr(runner, "run_once", _scripted_run_once)
        monkeypatch.setattr(asyncio, "wait_for", _spy_wait_for)
        monkeypatch.setattr("mindweave.workers.runner.logger.error", _spy_error)
        monkeypatch.setattr("mindweave.workers.runner.logger.info", _spy_info)

        await runner.run_forever(
            poll_interval=0.01,
            max_idle_poll_interval=0.08,
            max_error_backoff=0.05,
            stop_event=stop_event,
            install_signal_handlers=False,
        )

        # Survived all 3 transient DB failures and executed every subsequent tick!
        assert call_idx == len(outcomes)
        # Waits: 3 error backoffs [0.01, 0.02, 0.04], 4 idle backoffs [0.01, 0.02, 0.04, 0.08],
        # busy tick resets idle back to [0.01] on the final idle tick!
        assert recorded_waits == [0.01, 0.02, 0.04, 0.01, 0.02, 0.04, 0.08, 0.01]

        error_logs = [kw for name, kw in logged_events if name == "worker.tick_failed"]
        assert len(error_logs) == 3
        for payload in error_logs:
            serialized = json.dumps(payload, ensure_ascii=False)
            assert "leak@example.com" not in serialized
            assert "13812345678" not in serialized
            assert "秘密内容" not in serialized

        recovered_logs = [kw for name, kw in logged_events if name == "worker.recovered"]
        assert len(recovered_logs) == 1
        assert recovered_logs[0]["previous_consecutive_errors"] == 3
    finally:
        await db.dispose()


# ============================================================================
# MW-036: 6 Security Headers, HEAD /, & OpenAPI Snapshot Alignment
# ============================================================================


@pytest.mark.asyncio
async def test_mw036_six_security_headers_and_head_root(
    tmp_path: Path,
) -> None:
    settings = Settings(
        _env_file=None,
        environment="dev",
        blob_storage_dir=tmp_path / "blobs-sec",
    )
    container, db = await _build_sqlite_container(tmp_path, settings=settings)
    try:
        app = create_app(container=container)
        async with httpx.AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            for method, path, expected_status in (
                ("GET", "/", 200),
                ("HEAD", "/", 200),
                ("GET", "/healthz", 200),
                ("GET", "/v1/bootstrap", 401),
            ):
                resp = await client.request(method, path)
                assert resp.status_code == expected_status, f"{method} {path}: {resp.status_code}"
                assert resp.headers["X-Content-Type-Options"] == "nosniff"
                assert resp.headers["X-Frame-Options"] == "DENY"
                assert resp.headers["Referrer-Policy"] == "no-referrer"
                assert "microphone=(self)" in resp.headers["Permissions-Policy"]
                assert "camera=()" in resp.headers["Permissions-Policy"]
                assert resp.headers["Cross-Origin-Opener-Policy"] == "same-origin"
                csp = resp.headers["Content-Security-Policy"]
                assert "default-src 'self'" in csp
                assert "frame-ancestors 'none'" in csp
                assert "object-src 'none'" in csp
                if method == "HEAD" and path == "/":
                    assert resp.content == b""
                    assert resp.headers.get("Cache-Control") == "no-cache"

            # /docs keeps 5 security headers while exempting CSP for Swagger UI assets
            docs_resp = await client.get("/docs")
            assert docs_resp.status_code == 200
            assert docs_resp.headers["X-Content-Type-Options"] == "nosniff"
            assert docs_resp.headers["X-Frame-Options"] == "DENY"
            assert "Content-Security-Policy" not in docs_resp.headers
    finally:
        await db.dispose()


def test_mw036_openapi_snapshot_remains_aligned() -> None:
    snapshot_path = Path(__file__).resolve().parents[2] / "openapi" / "openapi.json"
    expected_text = (
        json.dumps(generate_openapi_dict(), indent=2, ensure_ascii=False, sort_keys=True) + "\n"
    )
    assert snapshot_path.read_text(encoding="utf-8") == expected_text
