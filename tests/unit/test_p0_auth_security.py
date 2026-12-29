"""Unit tests for Wave 1A P0 Auth, Revocation, Apple aud, Config/CORS, Log Privacy & SMTP OTP fixes.

Covers:
- MW-002: Config guardrails, wildcard CORS rejection, safe CORS credentials, HTTP security headers & HEAD /
- MW-004: Apple Sign-In `aud` enforcement (fail-closed, zero verify_aud=False fallback)
- MW-005: Immediate post-logout revocation (access JWT, reauth JWT, signed media URLs), bogus refreshToken rejection,
          and single-use step-up `reauth` JWT JTI consumption
- MW-006: `uvicorn.access` secret query-string redaction filter & `X-Export-Token` header download
- MW-007: Production `SmtpEmailOtpSender` (STARTTLS/SSL, zero-PII logs) & non-dev startup fail-fast
"""

from __future__ import annotations

import logging
import smtplib
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from email.message import EmailMessage
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse
from uuid import UUID

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import Depends, FastAPI
from httpx import ASGITransport
from jwt.algorithms import RSAAlgorithm
from pydantic import ValidationError
from sqlalchemy import Table
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.ext.compiler import compiles
from uvicorn.logging import AccessFormatter

from mindweave.core.clock import ManualClock
from mindweave.core.config import DEFAULT_DEV_JWT_SECRET, DEFAULT_DEV_KEK_HEX, Settings
from mindweave.core.crypto import EnvelopeCipher, EnvKekProvider
from mindweave.core.db import Base
from mindweave.core.dependencies import (
    AppContainer,
    get_current_user_scope,
    get_media_user_scope,
    require_idempotency_key,
    require_step_up_reauth,
)
from mindweave.core.errors import UnauthorizedError, register_exception_handlers
from mindweave.core.idempotency import IdempotencyService
from mindweave.core.ids import new_id
from mindweave.core.orm import (
    AuditLogRow,
    AuthIdentityRow,
    ConsumedReauthJtiRow,
    ExportJobRow,
    IdempotencyKeyRow,
    RefreshTokenRow,
    UserKeyRow,
    UserPreferenceRow,
    UserRow,
)
from mindweave.core.ratelimit import QuotaService, TokenBucketRateLimiter
from mindweave.core.security import TokenService, hash_opaque_token
from mindweave.core.storage import LocalEncryptedBlobStore
from mindweave.main import (
    AccessLogQueryRedactionFilter,
    create_app,
    install_access_log_redaction_filter,
    redact_sensitive_query_params,
)
from mindweave.modules.data_rights.api.router import router as data_rights_router
from mindweave.modules.identity.api.router import router as identity_router
from mindweave.modules.identity.application.service import IdentityService
from mindweave.modules.identity.domain.models import OtpPurpose
from mindweave.modules.identity.infra.apple_verifier import (
    APPLE_ISSUER,
    APPLE_JWKS_URL,
    AppleJwksTokenVerifier,
    NoopEmailOtpSender,
)
from mindweave.modules.identity.infra.email_sender import OtpDeliveryError, SmtpEmailOtpSender
from mindweave.shared.events import EventBus
from mindweave.shared.scopes import UserScope
from mindweave.wiring import resolve_email_otp_sender, wire_container_services


@compiles(JSONB, "sqlite")
def _compile_jsonb_sqlite(_type: Any, _compiler: Any, **_kw: Any) -> str:
    return "JSON"


_AUTH_SQLITE_TABLES: tuple[Table, ...] = (
    UserRow.__table__,  # type: ignore[assignment]
    AuthIdentityRow.__table__,
    RefreshTokenRow.__table__,
    ConsumedReauthJtiRow.__table__,
    AuditLogRow.__table__,
    UserKeyRow.__table__,
    UserPreferenceRow.__table__,
    ExportJobRow.__table__,
    IdempotencyKeyRow.__table__,
)


class _SqliteDatabaseManager:
    """In-memory SQLite DatabaseManager stand-in for fast unit testing without PostgreSQL."""

    def __init__(self) -> None:
        self._engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        self._factory = async_sessionmaker(self._engine, expire_on_commit=False, autoflush=False)

    async def init_schema(self) -> None:
        async with self._engine.begin() as conn:
            await conn.run_sync(
                lambda sync_conn: Base.metadata.create_all(
                    sync_conn, tables=list(_AUTH_SQLITE_TABLES)
                )
            )

    @asynccontextmanager
    async def system_session(self) -> AsyncIterator[AsyncSession]:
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


async def _build_sqlite_container(
    tmp_path: Path,
    *,
    settings: Settings | None = None,
    clock: ManualClock | None = None,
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
    )
    return container, db


def _generate_rsa_jwk(kid: str) -> tuple[rsa.RSAPrivateKey, dict[str, Any]]:
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk_dict = RSAAlgorithm.to_jwk(private_key.public_key(), as_dict=True)
    jwk_dict["kid"] = kid
    jwk_dict["alg"] = "RS256"
    jwk_dict["use"] = "sig"
    return private_key, jwk_dict


# ============================================================================
# MW-002: Config Guardrails, CORS Wildcard Safety, Security Headers & HEAD /
# ============================================================================


def test_mw002_config_defaults_and_non_dev_guardrails() -> None:
    # Secure default: dev mock Apple auth is OFF by default even in dev (isolated from local .env)
    default_dev = Settings(_env_file=None, environment="dev")
    assert default_dev.allow_dev_mock_apple_auth is False
    assert default_dev.expose_dev_otp_in_response is False
    assert default_dev.apple_allowed_audiences == ["app.mindweave.ios"]

    # Non-dev deployed environments strictly reject dev auth shortcuts
    for env in ("staging", "prod", "prod_cn"):
        with pytest.raises(ValidationError, match="Dev auth shortcuts"):
            Settings(
                _env_file=None,
                environment=env,
                ai_primary_provider="dashscope",
                kek_hex="bb" * 32,
                jwt_secret="s" * 40,
                allow_dev_mock_apple_auth=True,
            )
        with pytest.raises(ValidationError, match="Dev auth shortcuts"):
            Settings(
                _env_file=None,
                environment=env,
                ai_primary_provider="dashscope",
                kek_hex="bb" * 32,
                jwt_secret="s" * 40,
                expose_dev_otp_in_response=True,
            )
        with pytest.raises(ValidationError, match="DEFAULT_DEV_KEK_HEX"):
            Settings(
                _env_file=None,
                environment=env,
                ai_primary_provider="dashscope",
                kek_hex=DEFAULT_DEV_KEK_HEX,
                jwt_secret="s" * 40,
            )
        with pytest.raises(ValidationError, match="DEFAULT_DEV_JWT_SECRET"):
            Settings(
                _env_file=None,
                environment=env,
                ai_primary_provider="dashscope",
                kek_hex="bb" * 32,
                jwt_secret=DEFAULT_DEV_JWT_SECRET,
            )
        with pytest.raises(ValidationError, match="apple_allowed_audiences"):
            Settings(
                _env_file=None,
                environment=env,
                ai_primary_provider="dashscope",
                kek_hex="bb" * 32,
                jwt_secret="s" * 40,
                apple_allowed_audiences=[],
            )
        # Wildcard CORS is rejected in deployed envs even if credentials disabled
        with pytest.raises(ValidationError, match="Wildcard CORS"):
            Settings(
                _env_file=None,
                environment=env,
                ai_primary_provider="dashscope",
                kek_hex="bb" * 32,
                jwt_secret="s" * 40,
                cors_origins=["*"],
                cors_allow_credentials=False,
            )

    # Wildcard CORS + allow_credentials=True is rejected even in dev/test
    with pytest.raises(ValidationError, match="allow_credentials"):
        Settings(_env_file=None, environment="dev", cors_origins=["*"])

    # Dev allows wildcard only when credentials are explicitly disabled
    dev_wildcard_no_creds = Settings(
        _env_file=None,
        environment="dev",
        cors_origins=["*"],
        cors_allow_credentials=False,
    )
    assert dev_wildcard_no_creds.cors_allow_credentials is False

    # Tracked .env.example must keep dev auth shortcuts disabled and avoid wildcard CORS
    env_example = Path(__file__).resolve().parents[2] / ".env.example"
    env_example_text = env_example.read_text(encoding="utf-8")
    assert "MINDWEAVE_ALLOW_DEV_MOCK_APPLE_AUTH=false" in env_example_text
    assert "MINDWEAVE_ALLOW_DEV_MOCK_APPLE_AUTH=true" not in env_example_text
    assert "MINDWEAVE_EXPOSE_DEV_OTP_IN_RESPONSE=false" in env_example_text
    assert "MINDWEAVE_EXPOSE_DEV_OTP_IN_RESPONSE=true" not in env_example_text
    assert 'MINDWEAVE_CORS_ORIGINS=["*"]' not in env_example_text


@pytest.mark.asyncio
async def test_mw002_security_headers_cors_credentials_and_head_root(tmp_path: Path) -> None:
    settings = Settings(
        environment="dev",
        blob_storage_dir=tmp_path / "blobs",
        cors_origins=["*"],
        cors_allow_credentials=False,
    )
    container, db = await _build_sqlite_container(tmp_path, settings=settings)
    try:
        app = create_app(container=container)
        async with httpx.AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            health = await client.get("/healthz", headers={"Origin": "https://example.com"})
            assert health.status_code == 200
            assert health.headers["X-Content-Type-Options"] == "nosniff"
            assert health.headers["X-Frame-Options"] == "DENY"
            assert health.headers["Referrer-Policy"] == "no-referrer"
            assert "microphone=(self)" in health.headers["Permissions-Policy"]
            assert health.headers["Cross-Origin-Opener-Policy"] == "same-origin"
            assert "default-src 'self'" in health.headers["Content-Security-Policy"]
            assert "'unsafe-inline'" in health.headers["Content-Security-Policy"]
            # Wildcard CORS MUST NOT emit Access-Control-Allow-Credentials: true
            assert health.headers.get("access-control-allow-credentials") != "true"

            head_root = await client.head("/")
            assert head_root.status_code == 200
            assert head_root.headers["X-Frame-Options"] == "DENY"
    finally:
        await db.dispose()


# ============================================================================
# MW-004: Apple Sign-In `aud` Verification (Fail-Closed)
# ============================================================================


def test_mw004_apple_audiences_env_parsing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MINDWEAVE_APPLE_ALLOWED_AUDIENCES", "app.mindweave.ios, app.mindweave.web")
    settings_csv = Settings(environment="dev")
    assert settings_csv.apple_allowed_audiences == ["app.mindweave.ios", "app.mindweave.web"]

    monkeypatch.setenv(
        "MINDWEAVE_APPLE_ALLOWED_AUDIENCES", '["app.mindweave.ios", "app.mindweave.mac"]'
    )
    settings_json = Settings(environment="dev")
    assert settings_json.apple_allowed_audiences == ["app.mindweave.ios", "app.mindweave.mac"]


@pytest.mark.asyncio
async def test_mw004_apple_verifier_enforces_audience_and_fails_closed(tmp_path: Path) -> None:
    priv_key, jwk_dict = _generate_rsa_jwk("apple-aud-kid")
    now = datetime(2026, 11, 15, 8, 0, 0, tzinfo=UTC)

    def _jwks_handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == APPLE_JWKS_URL
        return httpx.Response(200, json={"keys": [jwk_dict]})

    foreign_app_token = jwt.encode(
        {
            "iss": APPLE_ISSUER,
            "sub": "001234.cross.app.attacker",
            "aud": "com.other.unrelated.iosapp",
            "iat": int(now.timestamp()),
            "exp": int((now + timedelta(minutes=10)).timestamp()),
        },
        priv_key,
        algorithm="RS256",
        headers={"kid": "apple-aud-kid"},
    )
    valid_mindweave_token = jwt.encode(
        {
            "iss": APPLE_ISSUER,
            "sub": "001234.legit.user",
            "aud": "app.mindweave.ios",
            "iat": int(now.timestamp()),
            "exp": int((now + timedelta(minutes=10)).timestamp()),
        },
        priv_key,
        algorithm="RS256",
        headers={"kid": "apple-aud-kid"},
    )

    async with httpx.AsyncClient(transport=httpx.MockTransport(_jwks_handler)) as client:
        # 1. Fail-closed when allowed_audiences is omitted or empty (NEVER verify_aud: False!)
        empty_verifier = AppleJwksTokenVerifier(
            allow_dev_mock=False,
            allowed_audiences=None,
            http_client=client,
        )
        with pytest.raises(UnauthorizedError, match="allowed audiences"):
            await empty_verifier.verify_identity_token(valid_mindweave_token, now=now)

        # 2. Enforces exact audience match: cross-app Apple token is rejected, legitimate succeeds
        strict_verifier = AppleJwksTokenVerifier(
            allow_dev_mock=False,
            allowed_audiences=("app.mindweave.ios",),
            http_client=client,
        )
        with pytest.raises(UnauthorizedError):
            await strict_verifier.verify_identity_token(foreign_app_token, now=now)

        verified = await strict_verifier.verify_identity_token(valid_mindweave_token, now=now)
        assert verified.subject == "001234.legit.user"

    # 3. IdentityService wires container.settings.apple_allowed_audiences into verifier
    settings = Settings(
        environment="dev",
        blob_storage_dir=tmp_path / "blobs",
        apple_allowed_audiences=["app.mindweave.ios", "app.mindweave.staging"],
    )
    container, db = await _build_sqlite_container(tmp_path, settings=settings)
    try:
        service = IdentityService(container)
        verifier = service._apple_verifier
        assert isinstance(verifier, AppleJwksTokenVerifier)
        assert verifier.allowed_audiences == ("app.mindweave.ios", "app.mindweave.staging")
    finally:
        await db.dispose()


# ============================================================================
# MW-005: Logout Revocation (JWT, Reauth, Media URLs), Bogus Refresh, Single-Use Reauth
# ============================================================================


@pytest.mark.asyncio
async def test_mw005_logout_revokes_access_reauth_media_and_rejects_bogus_refresh(
    tmp_path: Path,
) -> None:
    clock = ManualClock(datetime(2026, 11, 15, 8, 0, 0, tzinfo=UTC))
    container, db = await _build_sqlite_container(tmp_path, clock=clock)
    try:
        app = FastAPI()
        app.state.container = container
        register_exception_handlers(app)
        app.include_router(identity_router, prefix="/v1")

        @app.get("/v1/_test/protected")
        async def _protected(scope: UserScope = Depends(get_current_user_scope)) -> dict[str, str]:
            return {"userId": str(scope.user_id)}

        @app.get("/v1/_test/media")
        async def _media(scope: UserScope = Depends(get_media_user_scope)) -> dict[str, str]:
            return {"userId": str(scope.user_id)}

        @app.post("/v1/_test/sensitive")
        async def _sensitive(
            _auth: UserScope = Depends(get_current_user_scope),
            _idem: str = Depends(require_idempotency_key),
            scope: UserScope = Depends(require_step_up_reauth),
        ) -> dict[str, str]:
            del _auth, _idem
            return {"userId": str(scope.user_id)}

        async with httpx.AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            # 1. Login & verify access token, reauth token, and signed media URL work
            login = await client.post(
                "/v1/auth/apple",
                json={"identityToken": "dev_apple:mw005-user"},
            )
            assert login.status_code == 200
            user_id = UUID(login.json()["userId"])
            access_1 = login.json()["accessToken"]
            refresh_1 = login.json()["refreshToken"]

            reauth_resp = await client.post(
                "/v1/auth/reauth/apple",
                headers={"Authorization": f"Bearer {access_1}"},
                json={"identityToken": "dev_apple:mw005-user"},
            )
            assert reauth_resp.status_code == 200
            reauth_1 = reauth_resp.json()["reauthToken"]

            signed_media_url = container.tokens.sign_media_path(
                "/v1/_test/media", user_id=user_id, now=clock.now()
            )
            assert (await client.get(signed_media_url)).status_code == 200
            assert (
                await client.get(
                    "/v1/_test/protected", headers={"Authorization": f"Bearer {access_1}"}
                )
            ).status_code == 200

            # 2. Bogus refreshToken on logout MUST NOT silently return 200; MUST reject 401 & revoke session!
            bogus_logout = await client.post(
                "/v1/auth/logout",
                headers={"Authorization": f"Bearer {access_1}"},
                json={"refreshToken": "bogus-nonexistent-refresh-token"},
            )
            assert bogus_logout.status_code == 401
            assert bogus_logout.json()["code"] == "invalid_refresh_token"

            # Real refresh token, old access token, AND old signed media URL are IMMEDIATELY 401!
            assert (
                await client.post("/v1/auth/refresh", json={"refreshToken": refresh_1})
            ).status_code == 401
            assert (
                await client.get(
                    "/v1/_test/protected", headers={"Authorization": f"Bearer {access_1}"}
                )
            ).status_code == 401
            assert (await client.get(signed_media_url)).status_code == 401

            # 3. Re-login immediately (even on the SAME frozen ManualClock timestamp!) succeeds
            relogin = await client.post(
                "/v1/auth/apple",
                json={"identityToken": "dev_apple:mw005-user"},
            )
            assert relogin.status_code == 200
            access_2 = relogin.json()["accessToken"]
            refresh_2 = relogin.json()["refreshToken"]
            assert (
                await client.get(
                    "/v1/_test/protected", headers={"Authorization": f"Bearer {access_2}"}
                )
            ).status_code == 200

            # Stolen pre-logout reauth_1 MUST STILL be rejected with 401 even using fresh access_2!
            stale_reauth_call = await client.post(
                "/v1/_test/sensitive",
                headers={
                    "Authorization": f"Bearer {access_2}",
                    "X-Reauth-Token": reauth_1,
                    "Idempotency-Key": "idem-stale-reauth",
                },
            )
            assert stale_reauth_call.status_code == 401
            assert stale_reauth_call.json()["code"] == "token_revoked"

            # 4. Single-use Step-Up reauth JWT:
            #    - Missing Idempotency-Key returns 400 without burning the token
            #    - First valid use returns 200
            #    - Second replay of SAME X-Reauth-Token returns 403 reauth_required!
            reauth_2_resp = await client.post(
                "/v1/auth/reauth/apple",
                headers={"Authorization": f"Bearer {access_2}"},
                json={"identityToken": "dev_apple:mw005-user"},
            )
            assert reauth_2_resp.status_code == 200
            reauth_2 = reauth_2_resp.json()["reauthToken"]

            missing_idem = await client.post(
                "/v1/_test/sensitive",
                headers={"Authorization": f"Bearer {access_2}", "X-Reauth-Token": reauth_2},
            )
            assert missing_idem.status_code == 400

            first_use = await client.post(
                "/v1/_test/sensitive",
                headers={
                    "Authorization": f"Bearer {access_2}",
                    "X-Reauth-Token": reauth_2,
                    "Idempotency-Key": "idem-use-1",
                },
            )
            assert first_use.status_code == 200

            second_use_replay = await client.post(
                "/v1/_test/sensitive",
                headers={
                    "Authorization": f"Bearer {access_2}",
                    "X-Reauth-Token": reauth_2,
                    "Idempotency-Key": "idem-use-2",
                },
            )
            assert second_use_replay.status_code == 403
            assert second_use_replay.json()["code"] == "reauth_required"

            # 5. Normal logout with valid refreshToken returns 200 and revokes access_2 + new signed URL!
            clock.advance(seconds=1)
            signed_media_url_2 = container.tokens.sign_media_path(
                "/v1/_test/media", user_id=user_id, now=clock.now()
            )
            assert (await client.get(signed_media_url_2)).status_code == 200

            normal_logout = await client.post(
                "/v1/auth/logout",
                headers={"Authorization": f"Bearer {access_2}"},
                json={"refreshToken": refresh_2},
            )
            assert normal_logout.status_code == 200
            assert normal_logout.json() == {"ok": True}

            assert (
                await client.post("/v1/auth/refresh", json={"refreshToken": refresh_2})
            ).status_code == 401
            assert (
                await client.get(
                    "/v1/_test/protected", headers={"Authorization": f"Bearer {access_2}"}
                )
            ).status_code == 401
            assert (await client.get(signed_media_url_2)).status_code == 401

            # Tampering signed media URL's `iat` parameter breaks HMAC signature immediately
            parsed = urlparse(signed_media_url_2)
            qs = parse_qs(parsed.query)
            tampered_iat_url = (
                f"{parsed.path}?uid={qs['uid'][0]}&exp={qs['exp'][0]}"
                f"&iat={int(qs['iat'][0]) + 1_000_000}&sig={qs['sig'][0]}"
            )
            assert (await client.get(tampered_iat_url)).status_code == 401
    finally:
        await db.dispose()


# ============================================================================
# MW-006: Access Log Redaction Filter & X-Export-Token Header Download
# ============================================================================


def test_mw006_uvicorn_access_log_redaction_filter_preserves_formatter_tuple() -> None:
    redacted_export = redact_sensitive_query_params(
        "/v1/me/exports/0193-exp/download?token=SUPER_SECRET_EXPORT_TOKEN_999"
    )
    assert "SUPER_SECRET_EXPORT_TOKEN_999" not in redacted_export
    assert "token=[REDACTED]" in redacted_export

    redacted_media = redact_sensitive_query_params(
        "/v1/persons/p1/photos/main?uid=01a289c9-1234-5678-9abc-def012345678&exp=1797608941&sig=9f33d362abcdef"
    )
    assert "9f33d362abcdef" not in redacted_media
    assert "01a289c9-1234-5678-9abc-def012345678" not in redacted_media
    assert "sig=[REDACTED]" in redacted_media
    assert "uid=[REDACTED]" in redacted_media

    # Verify filter works end-to-end with uvicorn.logging.AccessFormatter (which unpacks 5-tuple args!)
    install_access_log_redaction_filter()
    access_logger = logging.getLogger("uvicorn.access")
    filters = [f for f in access_logger.filters if isinstance(f, AccessLogQueryRedactionFilter)]
    assert len(filters) == 1
    # Calling again is idempotent (no duplicate filters)
    install_access_log_redaction_filter()
    filters_after = [
        f for f in access_logger.filters if isinstance(f, AccessLogQueryRedactionFilter)
    ]
    assert len(filters_after) == 1

    record = access_logger.makeRecord(
        name="uvicorn.access",
        level=logging.INFO,
        fn=__file__,
        lno=1,
        msg='%s - "%s %s HTTP/%s" %d',
        args=(
            "127.0.0.1:40142",
            "GET",
            "/v1/me/exports/exp-1/download?token=ONE_TIME_SECRET_XYZ",
            "1.1",
            200,
        ),
        exc_info=None,
    )
    assert filters[0].filter(record) is True
    formatted = AccessFormatter(fmt='%(client_addr)s - "%(request_line)s" %(status_code)s').format(
        record
    )
    assert "ONE_TIME_SECRET_XYZ" not in formatted
    assert "token=[REDACTED]" in formatted


@pytest.mark.asyncio
async def test_mw006_export_download_accepts_x_export_token_header_and_query_fallback(
    tmp_path: Path,
) -> None:
    clock = ManualClock(datetime(2026, 11, 15, 8, 0, 0, tzinfo=UTC))
    container, db = await _build_sqlite_container(tmp_path, clock=clock)
    try:
        user_id = new_id()
        wrapped_dek, kek_id = container.cipher.generate_wrapped_dek(user_id)
        dek = container.cipher.load_dek(user_id=user_id, wrapped_dek=wrapped_dek, kek_id=kek_id)

        exp_header_id = new_id()
        exp_query_id = new_id()
        header_token = "header-secret-export-token-1234567890"
        query_token = "query-secret-export-token-0987654321"
        archive_key_1 = f"{user_id}/exports/{exp_header_id}.zip"
        archive_key_2 = f"{user_id}/exports/{exp_query_id}.zip"
        await container.storage.put_encrypted(
            user_id=user_id,
            dek=dek,
            object_key=archive_key_1,
            plaintext=b"PK\x03\x04header-zip-payload",
            content_type="application/zip",
        )
        await container.storage.put_encrypted(
            user_id=user_id,
            dek=dek,
            object_key=archive_key_2,
            plaintext=b"PK\x03\x04query-zip-payload",
            content_type="application/zip",
        )

        now = clock.now()
        async with db.system_session() as sess:
            sess.add(UserRow(id=user_id, status="active", created_at=now, updated_at=now))
            sess.add(
                UserKeyRow(user_id=user_id, wrapped_dek=wrapped_dek, kek_id=kek_id, created_at=now)
            )
            sess.add(
                ExportJobRow(
                    id=exp_header_id,
                    user_id=user_id,
                    status="completed",
                    archive_object_key=archive_key_1,
                    download_token_hash=hash_opaque_token(header_token),
                    byte_size=22,
                    sha256_hex="0" * 64,
                    expires_at=now + timedelta(hours=24),
                    created_at=now,
                    completed_at=now,
                )
            )
            sess.add(
                ExportJobRow(
                    id=exp_query_id,
                    user_id=user_id,
                    status="completed",
                    archive_object_key=archive_key_2,
                    download_token_hash=hash_opaque_token(query_token),
                    byte_size=21,
                    sha256_hex="1" * 64,
                    expires_at=now + timedelta(hours=24),
                    created_at=now,
                    completed_at=now,
                )
            )

        access_token, _ = container.tokens.create_access_token(user_id, now=now)
        app = FastAPI()
        app.state.container = container
        register_exception_handlers(app)
        app.include_router(data_rights_router, prefix="/v1")

        async with httpx.AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            # 1. Preferred path: X-Export-Token header (no token in URL query string!)
            dl_header = await client.get(
                f"/v1/me/exports/{exp_header_id}/download",
                headers={
                    "Authorization": f"Bearer {access_token}",
                    "X-Export-Token": header_token,
                },
            )
            assert dl_header.status_code == 200
            assert dl_header.content == b"PK\x03\x04header-zip-payload"

            # 2. Backward-compatible fallback: ?token= query param
            dl_query = await client.get(
                f"/v1/me/exports/{exp_query_id}/download",
                params={"token": query_token},
                headers={"Authorization": f"Bearer {access_token}"},
            )
            assert dl_query.status_code == 200
            assert dl_query.content == b"PK\x03\x04query-zip-payload"

            # 3. Missing both header and query -> 403 export_missing_token
            dl_missing = await client.get(
                f"/v1/me/exports/{exp_query_id}/download",
                headers={"Authorization": f"Bearer {access_token}"},
            )
            assert dl_missing.status_code == 403
            assert dl_missing.json()["code"] == "export_missing_token"
    finally:
        await db.dispose()


# ============================================================================
# MW-007: SmtpEmailOtpSender & Non-Dev Startup Fail-Fast
# ============================================================================


class _FakeSmtpClient:
    def __init__(self, *, fail: bool = False) -> None:
        self.fail = fail
        self.ehlo_calls = 0
        self.starttls_calls = 0
        self.login_args: tuple[str, str] | None = None
        self.sent_messages: list[EmailMessage] = []

    def __enter__(self) -> _FakeSmtpClient:
        return self

    def __exit__(self, *_args: object) -> None:
        return None

    def ehlo(self) -> None:
        self.ehlo_calls += 1

    def starttls(self, *, context: Any = None) -> None:
        del context
        self.starttls_calls += 1

    def login(self, user: str, password: str) -> None:
        self.login_args = (user, password)

    def send_message(self, msg: EmailMessage) -> None:
        if self.fail:
            raise smtplib.SMTPException("simulated relay error")
        self.sent_messages.append(msg)


@pytest.mark.asyncio
async def test_mw007_smtp_sender_delivery_and_zero_pii_failure() -> None:
    fake_client = _FakeSmtpClient()

    def _factory(host: str, port: int, *, timeout: float) -> _FakeSmtpClient:
        assert host == "smtp.example.com"
        assert port == 587
        assert timeout == 5.0
        return fake_client

    sender = SmtpEmailOtpSender(
        host="smtp.example.com",
        port=587,
        username="mailer@mindweave.app",
        password="super-secret-smtp-password",
        from_addr="noreply@mindweave.app",
        use_tls=True,
        use_ssl=False,
        timeout_seconds=5.0,
        smtp_factory=_factory,
    )
    assert "super-secret-smtp-password" not in repr(sender)

    await sender.send_otp(
        email="alice@example.com",
        otp_code="482910",
        purpose=OtpPurpose.REAUTH,
        expires_in_seconds=300,
    )
    assert fake_client.ehlo_calls == 2
    assert fake_client.starttls_calls == 1
    assert fake_client.login_args == ("mailer@mindweave.app", "super-secret-smtp-password")
    assert len(fake_client.sent_messages) == 1
    msg = fake_client.sent_messages[0]
    assert msg["To"] == "alice@example.com"
    assert msg["From"] == "noreply@mindweave.app"
    assert "482910" in msg.get_content()

    # SMTP failure maps cleanly to 503 OtpDeliveryError without echoing PII/OTP
    failing_client = _FakeSmtpClient(fail=True)
    failing_sender = SmtpEmailOtpSender(
        host="smtp.example.com",
        port=465,
        use_ssl=True,
        smtp_factory=lambda _h, _p, *, timeout: failing_client,
    )
    with pytest.raises(OtpDeliveryError) as exc_info:
        await failing_sender.send_otp(
            email="secret-user@example.com",
            otp_code="918273",
            purpose=OtpPurpose.LOGIN,
            expires_in_seconds=600,
        )
    assert exc_info.value.status_code == 503
    assert "secret-user@example.com" not in exc_info.value.detail
    assert "918273" not in exc_info.value.detail


@pytest.mark.asyncio
async def test_mw007_wiring_fail_fast_in_non_dev_without_real_otp_sender(tmp_path: Path) -> None:
    # 1. Non-dev environment WITHOUT smtp_host or custom otp_sender MUST fail fast at startup!
    prod_no_smtp = Settings(
        environment="prod_cn",
        blob_storage_dir=tmp_path / "blobs",
        allow_local_blob_storage_in_prod=True,
        ai_primary_provider="dashscope",
        kek_hex="bb" * 32,
        jwt_secret="p" * 40,
        allow_dev_mock_apple_auth=False,
        expose_dev_otp_in_response=False,
        smtp_host="",
    )
    container_missing, db_missing = await _build_sqlite_container(tmp_path, settings=prod_no_smtp)
    try:
        with pytest.raises(RuntimeError, match="MINDWEAVE_SMTP_HOST"):
            wire_container_services(container_missing)

        # Explicitly injecting NoopEmailOtpSender in prod_cn is also rejected!
        container_missing.extras["otp_sender"] = NoopEmailOtpSender()
        with pytest.raises(RuntimeError, match="NoopEmailOtpSender is forbidden"):
            resolve_email_otp_sender(container_missing)
    finally:
        await db_missing.dispose()

    # 2. Non-dev environment WITH smtp_host wires SmtpEmailOtpSender cleanly
    prod_with_smtp = Settings(
        environment="prod_cn",
        blob_storage_dir=tmp_path / "blobs",
        allow_local_blob_storage_in_prod=True,
        ai_primary_provider="dashscope",
        kek_hex="bb" * 32,
        jwt_secret="p" * 40,
        allow_dev_mock_apple_auth=False,
        expose_dev_otp_in_response=False,
        smtp_host="smtp.exmail.qq.com",
        smtp_port=465,
        smtp_user="noreply@mindweave.cn",
        smtp_password="smtp-prod-password",
        smtp_from="noreply@mindweave.cn",
        smtp_use_ssl=True,
    )
    container_smtp, db_smtp = await _build_sqlite_container(tmp_path, settings=prod_with_smtp)
    try:
        wire_container_services(container_smtp)
        wired_sender = container_smtp.extras["otp_sender"]
        assert isinstance(wired_sender, SmtpEmailOtpSender)
    finally:
        await db_smtp.dispose()

    # 3. Dev environment without smtp_host falls back to NoopEmailOtpSender cleanly
    dev_settings = Settings(environment="dev", blob_storage_dir=tmp_path / "blobs", smtp_host="")
    container_dev, db_dev = await _build_sqlite_container(tmp_path, settings=dev_settings)
    try:
        wire_container_services(container_dev)
        assert isinstance(container_dev.extras["otp_sender"], NoopEmailOtpSender)
    finally:
        await db_dev.dispose()
