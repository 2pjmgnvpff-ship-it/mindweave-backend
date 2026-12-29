"""Unit tests for Wave 2A Backend Silver Shield, PIPL Shredding, Undo Cleanup, Capture Concurrency, Streaming Upload Limits, HTTP 206 Range & Spotlight Search Support.

Covers:
- MW-029: Silver Shield 3-path zero-photo enforcement (direct photo slots, photo materials, Gold->Silver transition purge & read block)
- MW-030: Complete PIPL Art. 47 crypto-shredding on `DELETE /v1/me` (all `background_jobs`, `email_otp_challenges`, `audit_log.target_id` scrubbing)
- MW-031: Orphan encrypted voice/image blob deletion on `POST /v1/captures/{id}:undo`
- MW-032: Async capture SSE vs worker concurrency race (`FOR UPDATE` terminal-state re-check in `_persist_extracted_capture` / `_persist_fallback_note` & passive SSE polling)
- MW-034: Bounded 64 KiB chunked streaming upload & JSON body enforcement (`413 Payload Too Large` consistently across capture/memory/people/preferences)
- MW-046: RFC 9110 HTTP `206 Partial Content`, `Accept-Ranges: bytes`, `Content-Range`, and `416 Range Not Satisfiable` on `/materials/{id}/media`, `/persons/{id}/photos/{slot}`, and `/me/wallpaper`
- MW-078: Cross-person complete material/fact/reminder retrieval (`GET /v1/bootstrap?materialsLimit=...`, `GET /v1/persons/{id}/materials?limit=100&q=...`, `GET /v1/persons/{id}/facts?q=...`)
"""

from __future__ import annotations

import asyncio
import base64
import io
import json
import sqlite3
import struct
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID

import httpx
import pytest
from fastapi import FastAPI
from httpx import ASGITransport
from PIL import Image
from sqlalchemy import ARRAY as SQLA_ARRAY
from sqlalchemy import Table, event, func, select
from sqlalchemy.dialects.postgresql import ARRAY as PG_ARRAY
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.ext.compiler import compiles

from mindweave.ai.schemas.contracts import (
    ExtractedFactItem,
    ExtractRecordInput,
    ExtractRecordOutput,
    TranscribeInput,
    TranscribeOutput,
)
from mindweave.core.clock import ManualClock
from mindweave.core.config import Settings
from mindweave.core.crypto import EnvelopeCipher, EnvKekProvider
from mindweave.core.db import Base
from mindweave.core.dependencies import AppContainer
from mindweave.core.errors import PayloadTooLargeError, register_exception_handlers
from mindweave.core.idempotency import IdempotencyService
from mindweave.core.ids import new_id
from mindweave.core.orm import (
    AuditLogRow,
    AuthIdentityRow,
    BackgroundJobRow,
    CaptureRow,
    EmailOtpChallengeRow,
    FactRow,
    IdempotencyKeyRow,
    InboxItemRow,
    PersonAliasRow,
    PersonRow,
    RecordRow,
    RefreshTokenRow,
    ReminderRow,
    UserKeyRow,
    UserPreferenceRow,
    UserRow,
)
from mindweave.core.ratelimit import QuotaService, TokenBucketRateLimiter
from mindweave.core.security import TokenService, hash_contact_lookup
from mindweave.core.storage import LocalEncryptedBlobStore
from mindweave.modules.audit.application.service import anonymize_actor_id
from mindweave.modules.bootstrap.api.router import router as bootstrap_router
from mindweave.modules.capture.api.router import router as capture_router
from mindweave.modules.capture.application.service import CapturePipelineService
from mindweave.modules.data_rights.application.service import DataRightsService
from mindweave.modules.memory.api.media_http import parse_byte_ranges, read_upload_bounded
from mindweave.modules.memory.api.router import router as memory_router
from mindweave.modules.people.api.router import router as people_router
from mindweave.modules.preferences.api.router import router as preferences_router
from mindweave.shared.enums import (
    CaptureSource,
    CaptureStatus,
    FactType,
    Polarity,
    RouteMode,
)
from mindweave.shared.events import EventBus
from mindweave.shared.scopes import UserScope

# ============================================================================
# SQLite In-Memory Test Harness (Zero PostgreSQL Dependency)
# ============================================================================


@compiles(JSONB, "sqlite")
def _compile_jsonb_sqlite(_type: Any, _compiler: Any, **_kw: Any) -> str:
    return "JSON"


@compiles(SQLA_ARRAY, "sqlite")
@compiles(PG_ARRAY, "sqlite")
def _compile_array_sqlite(_type: Any, _compiler: Any, **_kw: Any) -> str:
    return "JSON"


def _adapt_list_for_sqlite(val: list[Any]) -> str:
    return json.dumps([str(v) if isinstance(v, UUID) else v for v in val])


sqlite3.register_adapter(list, _adapt_list_for_sqlite)


@event.listens_for(ReminderRow, "load")
def _decode_sqlite_reminder_lead_days(target: ReminderRow, _context: Any) -> None:
    if isinstance(target.lead_days, str):
        target.lead_days = json.loads(target.lead_days)


@event.listens_for(InboxItemRow, "load")
def _decode_sqlite_inbox_arrays(target: InboxItemRow, _context: Any) -> None:
    if isinstance(target.fact_ids, str):
        target.fact_ids = [UUID(x) for x in json.loads(target.fact_ids)]
    if isinstance(target.candidate_person_ids, str):
        target.candidate_person_ids = [UUID(x) for x in json.loads(target.candidate_person_ids)]


@event.listens_for(CaptureRow, "load")
def _normalize_sqlite_capture_tz(target: CaptureRow, _context: Any) -> None:
    if target.undo_deadline is not None and target.undo_deadline.tzinfo is None:
        target.undo_deadline = target.undo_deadline.replace(tzinfo=UTC)
    if target.created_at is not None and target.created_at.tzinfo is None:
        target.created_at = target.created_at.replace(tzinfo=UTC)
    if target.completed_at is not None and target.completed_at.tzinfo is None:
        target.completed_at = target.completed_at.replace(tzinfo=UTC)


_UNIT_SQLITE_TABLES: tuple[Table, ...] = (
    UserRow.__table__,  # type: ignore[assignment]
    AuthIdentityRow.__table__,
    EmailOtpChallengeRow.__table__,
    RefreshTokenRow.__table__,
    BackgroundJobRow.__table__,
    AuditLogRow.__table__,
    UserKeyRow.__table__,
    UserPreferenceRow.__table__,
    PersonRow.__table__,
    PersonAliasRow.__table__,
    CaptureRow.__table__,
    RecordRow.__table__,
    FactRow.__table__,
    InboxItemRow.__table__,
    ReminderRow.__table__,
    IdempotencyKeyRow.__table__,
    Base.metadata.tables["consents"],
    Base.metadata.tables["social_circles"],
    Base.metadata.tables["proactive_sparks"],
)


class _SqliteDatabaseManager:
    def __init__(self) -> None:
        self._engine = create_async_engine("sqlite+aiosqlite:///:memory:")

        @event.listens_for(self._engine.sync_engine, "connect")
        def _enable_fk(dbapi_conn: Any, _conn_record: Any) -> None:
            cursor = dbapi_conn.cursor()
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.close()

        self._factory = async_sessionmaker(self._engine, expire_on_commit=False, autoflush=False)

    async def init_schema(self) -> None:
        async with self._engine.begin() as conn:
            await conn.run_sync(
                lambda sync_conn: Base.metadata.create_all(
                    sync_conn, tables=list(_UNIT_SQLITE_TABLES)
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


class _StubGateway:
    """Minimal deterministic AI gateway stub for capture unit tests."""

    def __init__(self, *, transcript: str = "林溪喜欢白桃乌龙") -> None:
        self.transcript = transcript
        self.extract_calls = 0

    async def transcribe(
        self,
        *,
        scope: UserScope,
        payload: TranscribeInput,
    ) -> TranscribeOutput:
        del scope, payload
        return TranscribeOutput(
            raw_transcript=self.transcript,
            corrected_transcript=self.transcript,
            duration_ms=4200,
        )

    async def parse_screenshot(
        self,
        *,
        scope: UserScope,
        image_bytes: bytes,
        mime_type: str,
        target_person_name: str | None = None,
    ) -> Any:
        del scope, image_bytes, mime_type, target_person_name
        from mindweave.ai.schemas.contracts import ParseScreenshotOutput

        return ParseScreenshotOutput(
            is_group_chat=False,
            bubbles=[],
            formatted_transcript=self.transcript,
        )

    async def extract_record(
        self,
        *,
        scope: UserScope,
        payload: ExtractRecordInput,
        session: Any = None,
        media_bytes: bytes | None = None,
        media_mime_type: str | None = None,
    ) -> tuple[ExtractRecordOutput, str, str]:
        del scope, session, media_bytes, media_mime_type
        self.extract_calls += 1
        target_id = payload.scoped_person_id
        target_name = payload.known_persons[0].display_name if payload.known_persons else "林溪"
        out = ExtractRecordOutput(
            facts=[
                ExtractedFactItem(
                    person_mention=target_name,
                    person_id=target_id,
                    fact_type=FactType.PREFERENCE,
                    polarity=Polarity.POSITIVE,
                    title="饮品偏好",
                    content=self.transcript,
                    confidence=0.95,
                )
            ]
        )
        return out, "extract_v1", "fake-unit"


async def _build_container(
    tmp_path: Path,
    *,
    max_image_bytes: int = 10 * 1024 * 1024,
    max_audio_bytes: int = 10 * 1024 * 1024,
    embed_worker_in_api: bool = False,
    gateway: Any | None = None,
) -> tuple[AppContainer, _SqliteDatabaseManager, ManualClock]:
    settings = Settings(
        _env_file=None,
        environment="test",
        blob_storage_dir=tmp_path / "blobs",
        max_image_bytes=max_image_bytes,
        max_audio_bytes=max_audio_bytes,
        embed_worker_in_api=embed_worker_in_api,
    )
    clock = ManualClock(datetime(2026, 11, 20, 9, 0, 0, tzinfo=UTC))
    db = _SqliteDatabaseManager()
    await db.init_schema()
    kek = EnvKekProvider(kek_hex=settings.kek_hex, kek_id=settings.kek_id)
    cipher = EnvelopeCipher(kek)
    tokens = TokenService(
        secret=settings.jwt_secret,
        issuer=settings.jwt_issuer,
        access_ttl_seconds=settings.access_token_ttl_seconds,
        reauth_ttl_seconds=settings.reauth_token_ttl_seconds,
    )
    storage = LocalEncryptedBlobStore(settings.blob_storage_dir, cipher)
    container = AppContainer(
        settings=settings,
        db=db,  # type: ignore[arg-type]
        clock=clock,
        cipher=cipher,
        tokens=tokens,
        storage=storage,
        idempotency=IdempotencyService(clock, cipher=cipher),
        rate_limiter=TokenBucketRateLimiter(),
        quotas=QuotaService(clock),
        events=EventBus(),
    )
    if gateway is not None:
        container.extras["gateway"] = gateway
    return container, db, clock


def _build_test_app(container: AppContainer) -> FastAPI:
    app = FastAPI()
    app.state.container = container
    register_exception_handlers(app)
    app.include_router(people_router, prefix="/v1")
    app.include_router(memory_router, prefix="/v1")
    app.include_router(capture_router, prefix="/v1")
    app.include_router(preferences_router, prefix="/v1")
    app.include_router(bootstrap_router, prefix="/v1")
    return app


async def _provision_user(
    container: AppContainer,
    *,
    email: str = "alice@mindweave.local",
) -> tuple[UUID, UserScope, str, bytes]:
    uid = new_id()
    scope = UserScope(user_id=uid)
    now = container.clock.now()
    wrapped_dek, kek_id = container.cipher.generate_wrapped_dek(uid)
    dek = container.cipher.load_dek(user_id=uid, wrapped_dek=wrapped_dek, kek_id=kek_id)
    email_hmac = hash_contact_lookup(email, secret=container.settings.jwt_secret)
    ident_id = new_id()
    contact_enc = container.cipher.encrypt_str(
        dek,
        email,
        user_id=uid,
        table="auth_identities",
        column="contact_enc",
        row_id=ident_id,
    )
    async with container.db.system_session() as sess:
        sess.add(UserRow(id=uid, status="active", created_at=now, updated_at=now))
        await sess.flush()
        sess.add(
            AuthIdentityRow(
                id=ident_id,
                user_id=uid,
                provider="email",
                subject_hmac=email_hmac,
                contact_enc=contact_enc,
                created_at=now,
                last_login_at=now,
            )
        )
        from mindweave.core.orm import ConsentRow

        sess.add(UserKeyRow(user_id=uid, wrapped_dek=wrapped_dek, kek_id=kek_id, created_at=now))
        sess.add(
            ConsentRow(
                id=new_id(),
                user_id=uid,
                consent_kind="ai_processing",
                policy_version="2026.12",
                granted=True,
                granted_at=now,
            )
        )
        sess.add(UserPreferenceRow(user_id=uid, updated_at=now))
    access_token, _ = container.tokens.create_access_token(uid, now=now)
    return uid, scope, access_token, dek


def _auth(token: str, *, idem: str | None = None) -> dict[str, str]:
    h = {"Authorization": f"Bearer {token}"}
    if idem:
        h["Idempotency-Key"] = idem
    return h


def _make_png(
    color: tuple[int, int, int] = (210, 140, 110), size: tuple[int, int] = (24, 24)
) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color=color).save(buf, format="PNG")
    return buf.getvalue()


def _make_wav(payload_len: int = 256) -> bytes:
    """Construct a minimal valid RIFF/WAVE PCM header + audio payload."""
    data_size = payload_len
    fmt_chunk = struct.pack("<4sIHHIIHH", b"fmt ", 16, 1, 1, 16000, 32000, 2, 16)
    data_chunk = struct.pack("<4sI", b"data", data_size) + (b"\x01\x02" * (data_size // 2))
    riff_size = 4 + len(fmt_chunk) + len(data_chunk)
    return struct.pack("<4sI4s", b"RIFF", riff_size, b"WAVE") + fmt_chunk + data_chunk


# ============================================================================
# MW-029: Backend Silver Shield Zero-Photo 3-Path Enforcement
# ============================================================================


@pytest.mark.asyncio
async def test_mw029_silver_blocks_direct_photos_and_photo_materials_with_422(
    tmp_path: Path,
) -> None:
    container, db, _ = await _build_container(tmp_path)
    try:
        uid, _, token, _ = await _provision_user(container)
        app = _build_test_app(container)
        png = _make_png()

        async with httpx.AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            silver_resp = await client.post(
                "/v1/persons",
                headers=_auth(token, idem="create-silver"),
                json={"nameCn": "陆主管", "roleTag": "跨组对接", "tier": "silver"},
            )
            assert silver_resp.status_code == 201
            silver_id = silver_resp.json()["id"]

            # Path 1: Direct photo upload on main / avatar / sub -> 422 silver_tier_photo_forbidden
            for slot in ("main", "avatar", "sub"):
                resp = await client.post(
                    f"/v1/persons/{silver_id}/photos/{slot}",
                    headers=_auth(token, idem=f"silver-slot-{slot}"),
                    files={"file": (f"{slot}.png", png, "image/png")},
                )
                assert resp.status_code == 422, resp.text
                assert resp.json()["code"] == "silver_tier_photo_forbidden"

            # Path 2a: Multipart photo material (`kind=photo`) -> 422 silver_tier_photo_forbidden
            mat_photo = await client.post(
                f"/v1/persons/{silver_id}/materials",
                headers=_auth(token, idem="silver-mat-photo"),
                data={"kind": "photo", "title": "留影相纸", "body": "银箭禁止相片"},
                files={"photo": ("proof.png", png, "image/png")},
            )
            assert mat_photo.status_code == 422, mat_photo.text
            assert mat_photo.json()["code"] == "silver_tier_photo_forbidden"

            # Path 2b: Multipart `kind=note` with smuggled image attachment -> 422
            mat_smuggle = await client.post(
                f"/v1/persons/{silver_id}/materials",
                headers=_auth(token, idem="silver-mat-smuggle"),
                data={"kind": "note", "title": "普通笔记", "body": "夹带图片"},
                files={"image": ("hidden.png", png, "image/png")},
            )
            assert mat_smuggle.status_code == 422, mat_smuggle.text
            assert mat_smuggle.json()["code"] == "silver_tier_photo_forbidden"

            # Path 2c: JSON `kind=photo` or JSON `photoBase64` -> 422
            mat_json_kind = await client.post(
                f"/v1/persons/{silver_id}/materials",
                headers=_auth(token, idem="silver-mat-json-kind"),
                json={"kind": "photo", "title": "相片", "body": "测试"},
            )
            assert mat_json_kind.status_code == 422
            assert mat_json_kind.json()["code"] == "silver_tier_photo_forbidden"

            mat_json_b64 = await client.post(
                f"/v1/persons/{silver_id}/materials",
                headers=_auth(token, idem="silver-mat-json-b64"),
                json={
                    "kind": "note",
                    "title": "笔记",
                    "body": "附base64图",
                    "photoBase64": base64.b64encode(png).decode("ascii"),
                },
            )
            assert mat_json_b64.status_code == 422
            assert mat_json_b64.json()["code"] == "silver_tier_photo_forbidden"

            # Non-photo text note on Silver MUST still succeed (201)
            mat_note_ok = await client.post(
                f"/v1/persons/{silver_id}/materials",
                headers=_auth(token, idem="silver-mat-note-ok"),
                json={"kind": "note", "title": "会议纪要", "body": "书面邮件留痕"},
            )
            assert mat_note_ok.status_code == 201

            # Zero blob files created on disk for the rejected silver photo attempts
            user_blob_dir = container.settings.blob_storage_dir / str(uid)
            assert not user_blob_dir.exists() or list(user_blob_dir.rglob("*")) == []
    finally:
        await db.dispose()


@pytest.mark.asyncio
async def test_mw029_gold_to_silver_transition_clears_and_purges_portraits_while_crystal_keeps_them(
    tmp_path: Path,
) -> None:
    container, db, _ = await _build_container(tmp_path)
    try:
        uid, _, token, _ = await _provision_user(container)
        app = _build_test_app(container)
        png = _make_png()

        async with httpx.AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            # Create Gold person and upload main + avatar + photo material
            p_resp = await client.post(
                "/v1/persons",
                headers=_auth(token, idem="create-gold"),
                json={"nameCn": "沈清秋", "tier": "gold"},
            )
            assert p_resp.status_code == 201
            gold_id = p_resp.json()["id"]

            up_main = await client.post(
                f"/v1/persons/{gold_id}/photos/main",
                headers=_auth(token, idem="gold-main"),
                files={"file": ("main.png", png, "image/png")},
            )
            assert up_main.status_code == 200
            main_signed_url = up_main.json()["mainPhotoUrl"]
            assert up_main.json()["hasPhoto"] is True
            assert "realWarm" in up_main.json()["visualTokens"]

            up_avatar = await client.post(
                f"/v1/persons/{gold_id}/photos/avatar",
                headers=_auth(token, idem="gold-avatar"),
                files={"file": ("avatar.png", png, "image/png")},
            )
            assert up_avatar.status_code == 200
            avatar_signed_url = up_avatar.json()["avatarUrl"]

            gold_mat = await client.post(
                f"/v1/persons/{gold_id}/materials",
                headers=_auth(token, idem="gold-photo-mat"),
                data={"kind": "photo", "title": "旧合影", "body": "海边合影"},
                files={"photo": ("old.png", png, "image/png")},
            )
            assert gold_mat.status_code == 201
            gold_mat_media_url = gold_mat.json()["mediaUrl"]

            # Legitimate Gold -> Crystal transition preserves portraits cleanly
            to_crystal = await client.patch(
                f"/v1/persons/{gold_id}/tier",
                headers=_auth(token, idem="tier-gold-crystal"),
                json={"tier": "crystal"},
            )
            assert to_crystal.status_code == 200
            crystal_get = await client.get(f"/v1/persons/{gold_id}", headers=_auth(token))
            assert crystal_get.json()["hasPhoto"] is True
            assert (await client.get(main_signed_url)).status_code == 200

            # Confirm portrait blobs exist on disk before Silver downgrade
            person_blob_dir = container.settings.blob_storage_dir / str(uid) / "persons" / gold_id
            assert len(list(person_blob_dir.glob("*"))) >= 4  # main + .ct + avatar + .ct

            # Path 3: Transition Crystal -> Silver MUST clear photo keys/meta and delete portrait blobs!
            to_silver = await client.patch(
                f"/v1/persons/{gold_id}/tier",
                headers=_auth(token, idem="tier-crystal-silver"),
                json={"tier": "silver"},
            )
            assert to_silver.status_code == 200
            assert to_silver.json()["tier"] == "silver"

            silver_get = await client.get(f"/v1/persons/{gold_id}", headers=_auth(token))
            assert silver_get.status_code == 200
            s_data = silver_get.json()
            assert s_data["hasPhoto"] is False
            assert s_data["mainPhotoUrl"] is None
            assert s_data["avatarUrl"] is None
            assert s_data["subPhotoUrl"] is None
            assert "realWarm" not in s_data["visualTokens"]
            assert "faceZone" not in s_data["visualTokens"]
            assert "sealBg" in s_data["visualTokens"]

            # Previously signed portrait URLs AND photo material media URL are NO LONGER readable!
            assert (await client.get(main_signed_url)).status_code == 404
            assert (await client.get(avatar_signed_url)).status_code == 404
            assert (await client.get(gold_mat_media_url)).status_code == 404

            # Portrait blobs physically purged from disk
            remaining_portrait_files = (
                list(person_blob_dir.glob("*")) if person_blob_dir.exists() else []
            )
            assert remaining_portrait_files == []
    finally:
        await db.dispose()


# ============================================================================
# MW-030: Complete PIPL Art. 47 Account Crypto-Shredding on DELETE /v1/me
# ============================================================================


@pytest.mark.asyncio
async def test_mw030_delete_account_purges_jobs_otp_challenges_and_scrubs_audit_target_id(
    tmp_path: Path,
) -> None:
    container, db, clock = await _build_container(tmp_path)
    try:
        user_a, scope_a, _, dek_a = await _provision_user(
            container, email="shred-a@mindweave.local"
        )
        user_b, _, _, _ = await _provision_user(container, email="keep-b@mindweave.local")
        now = clock.now()

        email_a_hmac = hash_contact_lookup(
            "shred-a@mindweave.local", secret=container.settings.jwt_secret
        )
        alt_apple_email = "apple-relay-a@privaterelay.appleid.com"
        alt_apple_hmac = hash_contact_lookup(alt_apple_email, secret=container.settings.jwt_secret)
        email_b_hmac = hash_contact_lookup(
            "keep-b@mindweave.local", secret=container.settings.jwt_secret
        )

        # Add secondary Apple identity with encrypted email contact + blobs + residual rows
        apple_ident_id = new_id()
        await container.storage.put_encrypted(
            user_id=user_a,
            dek=dek_a,
            object_key=f"{user_a}/voice/sample.wav",
            plaintext=b"secret-voice",
            content_type="audio/wav",
        )
        async with container.db.system_session() as sess:
            sess.add(
                AuthIdentityRow(
                    id=apple_ident_id,
                    user_id=user_a,
                    provider="apple",
                    subject_hmac=hash_contact_lookup(
                        "apple-sub-a", secret=container.settings.jwt_secret
                    ),
                    contact_enc=container.cipher.encrypt_str(
                        dek_a,
                        alt_apple_email,
                        user_id=user_a,
                        table="auth_identities",
                        column="contact_enc",
                        row_id=apple_ident_id,
                    ),
                    created_at=now,
                    last_login_at=now,
                )
            )
            # Background jobs in queued, running, succeeded, failed states for user_a + 2 for user_b
            for st in ("queued", "running", "succeeded", "failed"):
                sess.add(
                    BackgroundJobRow(
                        id=new_id(),
                        user_id=user_a,
                        task_name="companion.writeback_facts",
                        payload_json={"user_id": str(user_a), "status_tag": st},
                        status=st,
                        run_at=now,
                        created_at=now,
                        updated_at=now,
                    )
                )
            for st in ("queued", "succeeded"):
                sess.add(
                    BackgroundJobRow(
                        id=new_id(),
                        user_id=user_b,
                        task_name="companion.writeback_facts",
                        payload_json={"user_id": str(user_b)},
                        status=st,
                        run_at=now,
                        created_at=now,
                        updated_at=now,
                    )
                )
            # OTP challenges for primary email, secondary Apple relay email, and user_b
            for eh in (email_a_hmac, alt_apple_hmac, email_b_hmac):
                sess.add(
                    EmailOtpChallengeRow(
                        id=new_id(),
                        email_hmac=eh,
                        otp_hash=b"0" * 32,
                        purpose="login",
                        expires_at=now + timedelta(minutes=10),
                        created_at=now,
                    )
                )
            # Historical audit_log rows with plaintext user_a in target_id + one for user_b
            actor_a_hash = anonymize_actor_id(user_a, secret=container.settings.jwt_secret)
            actor_b_hash = anonymize_actor_id(user_b, secret=container.settings.jwt_secret)
            for action in ("auth.login", "auth.reauth"):
                sess.add(
                    AuditLogRow(
                        id=new_id(),
                        actor_user_hash=actor_a_hash,
                        action=action,
                        target_type="user",
                        target_id=str(user_a),
                        metadata_json={"provider": "email"},
                        created_at=now,
                    )
                )
            sess.add(
                AuditLogRow(
                    id=new_id(),
                    actor_user_hash=actor_b_hash,
                    action="auth.login",
                    target_type="user",
                    target_id=str(user_b),
                    metadata_json={"provider": "email"},
                    created_at=now,
                )
            )

        svc = DataRightsService(container)
        res = await svc.delete_account(scope=scope_a, client_ip="203.0.113.10")
        assert res.deleted is True
        assert res.crypto_shredded is True
        assert res.deleted_blobs_count == 1
        assert res.cancelled_jobs_count == 2  # queued + running

        expected_anon = anonymize_actor_id(user_a, secret=container.settings.jwt_secret)[:32]
        async with container.db.system_session() as sess:
            # 1. ZERO background_jobs rows (including succeeded/failed) remain for user_a
            rem_jobs_a = await sess.scalar(
                select(func.count())
                .select_from(BackgroundJobRow)
                .where(BackgroundJobRow.user_id == user_a)
            )
            assert rem_jobs_a == 0
            # User B's jobs untouched
            rem_jobs_b = await sess.scalar(
                select(func.count())
                .select_from(BackgroundJobRow)
                .where(BackgroundJobRow.user_id == user_b)
            )
            assert rem_jobs_b == 2

            # 2. ZERO email_otp_challenges remain for user_a primary OR secondary email
            rem_otp_a = await sess.scalar(
                select(func.count())
                .select_from(EmailOtpChallengeRow)
                .where(EmailOtpChallengeRow.email_hmac.in_([email_a_hmac, alt_apple_hmac]))
            )
            assert rem_otp_a == 0
            # User B's OTP challenge untouched
            rem_otp_b = await sess.scalar(
                select(func.count())
                .select_from(EmailOtpChallengeRow)
                .where(EmailOtpChallengeRow.email_hmac == email_b_hmac)
            )
            assert rem_otp_b == 1

            # 3. ZERO plaintext user_a UUIDs remain in audit_log.target_id
            audit_rows = list((await sess.scalars(select(AuditLogRow))).all())
            for row in audit_rows:
                assert str(user_a) not in row.target_id
            scrubbed_a_rows = [r for r in audit_rows if r.actor_user_hash == actor_a_hash]
            assert len(scrubbed_a_rows) == 3  # 2 scrubbed auth rows + 1 deletion tombstone
            assert all(r.target_id == expected_anon for r in scrubbed_a_rows)

            # User B untouched
            assert await sess.get(UserRow, user_a) is None
            assert await sess.get(UserRow, user_b) is not None
            b_audit = [r for r in audit_rows if r.actor_user_hash == actor_b_hash]
            assert len(b_audit) == 1 and b_audit[0].target_id == str(user_b)
    finally:
        await db.dispose()


# ============================================================================
# MW-031: Delete Orphan Encrypted Blobs on Capture `:undo`
# ============================================================================


@pytest.mark.asyncio
async def test_mw031_undo_voice_and_image_capture_deletes_orphan_blobs_from_disk(
    tmp_path: Path,
) -> None:
    gw = _StubGateway(transcript="林溪喜欢热美式")
    container, db, clock = await _build_container(tmp_path, gateway=gw)
    try:
        uid, _, token, _ = await _provision_user(container)
        app = _build_test_app(container)
        wav_bytes = _make_wav(512)
        png_bytes = _make_png()

        async with httpx.AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            p_resp = await client.post(
                "/v1/persons",
                headers=_auth(token, idem="undo-p1"),
                json={"nameCn": "林溪", "tier": "gold"},
            )
            assert p_resp.status_code == 201
            person_id = p_resp.json()["id"]

            # 1. Sync voice capture creates encrypted `audio.wav` + `audio.wav.ct`
            v_resp = await client.post(
                "/v1/captures?sync=true",
                headers=_auth(token, idem="undo-voice-1"),
                data={"source": "voice", "routeMode": "current", "activePersonId": person_id},
                files={"audio": ("memo.wav", wav_bytes, "audio/wav")},
            )
            assert v_resp.status_code == 201, v_resp.text
            voice_cap_id = v_resp.json()["captureId"]
            voice_dir = container.settings.blob_storage_dir / str(uid) / "captures" / voice_cap_id
            assert len(list(voice_dir.glob("*"))) == 2  # audio.wav + audio.wav.ct

            # Undo within 5s window -> blobs MUST be deleted and DB keys cleared
            clock.advance(seconds=2)
            u_voice = await client.post(
                f"/v1/captures/{voice_cap_id}:undo",
                headers=_auth(token, idem="undo-voice-exec"),
            )
            assert u_voice.status_code == 200, u_voice.text
            assert u_voice.json()["status"] == "reverted"
            assert u_voice.json()["revertedRecordCount"] == 1
            assert list(voice_dir.glob("*")) == []

            async with container.db.user_session(UserScope(user_id=uid)) as sess:
                cap_row = await sess.get(CaptureRow, UUID(voice_cap_id))
                assert cap_row is not None
                assert cap_row.audio_object_key is None
                rec_rows = list(
                    (
                        await sess.scalars(
                            select(RecordRow).where(RecordRow.capture_id == UUID(voice_cap_id))
                        )
                    ).all()
                )
                assert len(rec_rows) == 1
                assert rec_rows[0].media_object_key is None
                assert rec_rows[0].deleted_at is not None

            # 2. Kept image capture creates `screenshot.png` + `.ct`, deleted on `:undo`
            img_resp = await client.post(
                "/v1/captures?sync=true",
                headers=_auth(token, idem="undo-img-1"),
                data={
                    "source": "image",
                    "routeMode": "current",
                    "activePersonId": person_id,
                    "keepOriginalMedia": "true",
                },
                files={"image": ("shot.png", png_bytes, "image/png")},
            )
            assert img_resp.status_code == 201, img_resp.text
            img_cap_id = img_resp.json()["captureId"]
            img_dir = container.settings.blob_storage_dir / str(uid) / "captures" / img_cap_id
            assert len(list(img_dir.glob("*"))) == 2

            u_img = await client.post(
                f"/v1/captures/{img_cap_id}:undo",
                headers=_auth(token, idem="undo-img-exec"),
            )
            assert u_img.status_code == 200, u_img.text
            assert list(img_dir.glob("*")) == []

            # 3. Expired undo window (>5s) returns 409 and preserves blobs
            v2_resp = await client.post(
                "/v1/captures?sync=true",
                headers=_auth(token, idem="undo-voice-expired"),
                data={"source": "voice", "routeMode": "current", "activePersonId": person_id},
                files={"audio": ("memo2.wav", wav_bytes, "audio/wav")},
            )
            assert v2_resp.status_code == 201
            v2_cap_id = v2_resp.json()["captureId"]
            v2_dir = container.settings.blob_storage_dir / str(uid) / "captures" / v2_cap_id
            clock.advance(seconds=10)
            expired = await client.post(
                f"/v1/captures/{v2_cap_id}:undo",
                headers=_auth(token, idem="undo-voice-expired-exec"),
            )
            assert expired.status_code == 409
            assert expired.json()["code"] == "undo_window_expired"
            assert len(list(v2_dir.glob("*"))) == 2
    finally:
        await db.dispose()


# ============================================================================
# MW-032: Async Capture SSE vs Worker Concurrency Race
# ============================================================================


@pytest.mark.asyncio
async def test_mw032_persist_guard_prevents_double_persist_and_undo_resurrection(
    tmp_path: Path,
) -> None:
    gw = _StubGateway(transcript="林溪最爱喝手冲耶加雪菲")
    container, db, _ = await _build_container(tmp_path, gateway=gw)
    try:
        _uid, scope, token, _ = await _provision_user(container)
        app = _build_test_app(container)

        async with httpx.AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            p_resp = await client.post(
                "/v1/persons",
                headers=_auth(token, idem="race-p1"),
                json={"nameCn": "林溪", "tier": "gold"},
            )
            person_id = UUID(p_resp.json()["id"])

            cap_resp = await client.post(
                "/v1/captures?sync=true",
                headers=_auth(token, idem="race-cap-1"),
                json={
                    "source": "text",
                    "text": "林溪最爱喝手冲耶加雪菲",
                    "routeMode": "current",
                    "activePersonId": str(person_id),
                },
            )
            assert cap_resp.status_code == 201
            cap_id = UUID(cap_resp.json()["captureId"])

            svc = CapturePipelineService(container)
            from mindweave.ai.schemas.contracts import SafetyDecision
            from mindweave.shared.enums import SafetyCategory

            dup_extract = ExtractRecordOutput(
                facts=[
                    ExtractedFactItem(
                        person_mention="林溪",
                        person_id=person_id,
                        fact_type=FactType.PREFERENCE,
                        polarity=Polarity.POSITIVE,
                        title="重复写入测试",
                        content="不应被二次插入的重复事实",
                        confidence=0.98,
                    )
                ]
            )

            # 1. Racing worker calls `_persist_extracted_capture` AFTER capture already `completed`
            dup_res = await svc._persist_extracted_capture(
                scope=scope,
                capture_id=cap_id,
                source=CaptureSource.TEXT,
                route_mode=RouteMode.CURRENT,
                scoped_person_id=person_id,
                effective_text="林溪最爱喝手冲耶加雪菲",
                duration_ms=None,
                screenshot_is_group=False,
                safety_decision=SafetyDecision(category=SafetyCategory.NORMAL),
                extract_out=dup_extract,
                prompt_version="v1",
                model_profile="fake",
                idem_row_id=None,
                idem_status_code=201,
            )
            assert dup_res.status is CaptureStatus.COMPLETED

            # 2. Racing fallback calls `_persist_fallback_note` AFTER capture already `completed`
            fb_res = await svc._persist_fallback_note(
                scope=scope,
                capture_id=cap_id,
                source=CaptureSource.TEXT,
                route_mode=RouteMode.CURRENT,
                scoped_person_id=person_id,
                fallback_text="fallback不应写入",
                duration_ms=None,
                safety_decision=SafetyDecision(category=SafetyCategory.NORMAL),
                idem_row_id=None,
                idem_status_code=201,
            )
            assert fb_res.status is CaptureStatus.COMPLETED

            # Verify strictly 1 RecordRow and 1 FactRow exist (zero double-persist!)
            async with container.db.user_session(scope) as sess:
                rec_cnt = await sess.scalar(
                    select(func.count())
                    .select_from(RecordRow)
                    .where(RecordRow.capture_id == cap_id)
                )
                fact_cnt = await sess.scalar(
                    select(func.count()).select_from(FactRow).where(FactRow.capture_id == cap_id)
                )
                assert rec_cnt == 1
                assert fact_cnt == 1

            # 3. User invokes `:undo` -> status becomes `reverted`; racing worker MUST NOT resurrect!
            undo_resp = await client.post(
                f"/v1/captures/{cap_id}:undo",
                headers=_auth(token, idem="race-undo-1"),
            )
            assert undo_resp.status_code == 200

            resurrect_res = await svc._persist_extracted_capture(
                scope=scope,
                capture_id=cap_id,
                source=CaptureSource.TEXT,
                route_mode=RouteMode.CURRENT,
                scoped_person_id=person_id,
                effective_text="尝试复活已撤回捕获",
                duration_ms=None,
                screenshot_is_group=False,
                safety_decision=SafetyDecision(category=SafetyCategory.NORMAL),
                extract_out=dup_extract,
                prompt_version="v1",
                model_profile="fake",
                idem_row_id=None,
                idem_status_code=201,
            )
            assert resurrect_res.status is CaptureStatus.REVERTED

            async with container.db.user_session(scope) as sess:
                cap_after = await sess.get(CaptureRow, cap_id)
                assert cap_after is not None and cap_after.status == CaptureStatus.REVERTED.value
                rec_cnt_after = await sess.scalar(
                    select(func.count())
                    .select_from(RecordRow)
                    .where(RecordRow.capture_id == cap_id)
                )
                assert rec_cnt_after == 1  # No newly resurrected record!

            # 4. Defensive terminal statuses ("undone", "failed", "cancelled") also block writes
            for non_enum_terminal in ("undone", "failed", "cancelled"):
                async with container.db.user_session(scope) as sess:
                    c_row = await sess.get(CaptureRow, cap_id)
                    assert c_row is not None
                    c_row.status = non_enum_terminal
                term_res = await svc._persist_extracted_capture(
                    scope=scope,
                    capture_id=cap_id,
                    source=CaptureSource.TEXT,
                    route_mode=RouteMode.CURRENT,
                    scoped_person_id=person_id,
                    effective_text="不应写入",
                    duration_ms=None,
                    screenshot_is_group=False,
                    safety_decision=SafetyDecision(category=SafetyCategory.NORMAL),
                    extract_out=dup_extract,
                    prompt_version="v1",
                    model_profile="fake",
                    idem_row_id=None,
                    idem_status_code=201,
                )
                assert term_res.capture_id == cap_id
                async with container.db.user_session(scope) as sess:
                    rec_cnt_still = await sess.scalar(
                        select(func.count())
                        .select_from(RecordRow)
                        .where(RecordRow.capture_id == cap_id)
                    )
                    assert rec_cnt_still == 1
    finally:
        await db.dispose()


@pytest.mark.asyncio
async def test_mw032_sse_waits_passively_when_worker_claimed_capture(tmp_path: Path) -> None:
    gw = _StubGateway(transcript="林溪周六想看展")
    container, db, clock = await _build_container(tmp_path, gateway=gw, embed_worker_in_api=True)
    try:
        uid, scope, _, dek = await _provision_user(container)
        now = clock.now()
        cap_id = new_id()
        async with container.db.user_session(scope) as sess:
            sess.add(
                CaptureRow(
                    id=cap_id,
                    user_id=uid,
                    source=CaptureSource.TEXT.value,
                    route_mode=RouteMode.GLOBAL.value,
                    status=CaptureStatus.EXTRACTING.value,
                    idempotency_key="sse-wait-1",
                    created_at=now,
                )
            )

        svc = CapturePipelineService(container)

        async def _finish_in_background() -> None:
            await asyncio.sleep(0.08)
            async with container.db.user_session(scope) as sess:
                row = await sess.get(CaptureRow, cap_id)
                assert row is not None
                row.status = CaptureStatus.COMPLETED.value
                row.completed_at = clock.now()
                row.transcript_enc = container.cipher.encrypt_str(
                    dek,
                    "林溪周六想看展",
                    user_id=uid,
                    table="captures",
                    column="transcript_enc",
                    row_id=cap_id,
                )

        bg_task = asyncio.create_task(_finish_in_background())
        events = [ev async for ev in svc.stream_capture_events(scope=scope, capture_id=cap_id)]
        await bg_task

        assert gw.extract_calls == 0  # SSE never raced to invoke AI extraction!
        event_names = [e["event"] for e in events]
        assert "transcript" in event_names
        assert "done" in event_names
        done_payload = json.loads(next(e["data"] for e in events if e["event"] == "done"))
        assert done_payload["status"] == "completed"
    finally:
        await db.dispose()


# ============================================================================
# MW-034: Bounded Streaming Upload Size Enforcement -> 413 Payload Too Large
# ============================================================================


class _StreamingBombUpload:
    """Fake UploadFile yielding 64 KiB chunks up to 10 MiB to prove early chunked abort."""

    def __init__(self, total_chunks: int = 160, chunk_size: int = 64 * 1024) -> None:
        self.size: int | None = None
        self.total_chunks = total_chunks
        self.chunk_size = chunk_size
        self.reads_issued = 0
        self.bytes_read = 0
        self.closed = False

    async def read(self, size: int = -1) -> bytes:
        if self.reads_issued >= self.total_chunks:
            return b""
        self.reads_issued += 1
        n = self.chunk_size if size < 0 else min(size, self.chunk_size)
        self.bytes_read += n
        return b"A" * n

    async def close(self) -> None:
        self.closed = True


@pytest.mark.asyncio
async def test_mw034_read_upload_bounded_aborts_immediately_without_buffering_bomb() -> None:
    bomb = _StreamingBombUpload(total_chunks=200, chunk_size=64 * 1024)  # 12.8 MiB virtual stream
    with pytest.raises(PayloadTooLargeError):
        await read_upload_bounded(bomb, max_bytes=128 * 1024, label="Test bomb")  # type: ignore[arg-type]

    assert bomb.closed is True
    # Stopped at max_bytes + 1 (128 KiB + 1 byte), never buffered the remaining ~12.6 MiB!
    assert bomb.bytes_read == (128 * 1024) + 1
    assert bomb.reads_issued == 3  # 64 KiB + 64 KiB + 1 byte


@pytest.mark.asyncio
async def test_mw034_all_upload_routes_enforce_413_payload_too_large_consistently(
    tmp_path: Path,
) -> None:
    # Small 2 KiB cap to exercise all multipart and JSON upload routes rapidly
    container, db, _ = await _build_container(tmp_path, max_image_bytes=2048, max_audio_bytes=2048)
    try:
        _, _, token, _ = await _provision_user(container)
        app = _build_test_app(container)
        oversized_bytes = b"X" * 4096

        async with httpx.AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            p_resp = await client.post(
                "/v1/persons",
                headers=_auth(token, idem="lim-p1"),
                json={"nameCn": "林溪", "tier": "gold"},
            )
            person_id = p_resp.json()["id"]

            # 1. People photo upload -> 413
            r_photo = await client.post(
                f"/v1/persons/{person_id}/photos/main",
                headers=_auth(token, idem="lim-photo"),
                files={"file": ("big.png", oversized_bytes, "image/png")},
            )
            assert r_photo.status_code == 413
            assert r_photo.json()["code"] == "payload_too_large"

            # 2. Memory material multipart upload -> 413 (NOT 422!)
            r_mat_mp = await client.post(
                f"/v1/persons/{person_id}/materials",
                headers=_auth(token, idem="lim-mat-mp"),
                data={"kind": "photo", "title": "超大相片"},
                files={"photo": ("big.png", oversized_bytes, "image/png")},
            )
            assert r_mat_mp.status_code == 413
            assert r_mat_mp.json()["code"] == "payload_too_large"

            # 3. Memory material JSON base64 upload -> 413
            r_mat_b64 = await client.post(
                f"/v1/persons/{person_id}/materials",
                headers=_auth(token, idem="lim-mat-b64"),
                json={
                    "kind": "photo",
                    "title": "超大base64",
                    "body": "超大base64正文",
                    "photoBase64": base64.b64encode(oversized_bytes).decode("ascii"),
                },
            )
            assert r_mat_b64.status_code == 413
            assert r_mat_b64.json()["code"] == "payload_too_large"

            # 3b. Oversized raw JSON body (> max_json_bytes) -> 413 before JSON parsing
            huge_json = b'{"kind":"note","title":"t","body":"' + (b"Z" * (600 * 1024)) + b'"}'
            r_mat_raw = await client.post(
                f"/v1/persons/{person_id}/materials",
                headers={**_auth(token, idem="lim-mat-raw"), "Content-Type": "application/json"},
                content=huge_json,
            )
            assert r_mat_raw.status_code == 413
            assert r_mat_raw.json()["code"] == "payload_too_large"

            # 4. Capture multipart audio upload -> 413
            r_cap_audio = await client.post(
                "/v1/captures?sync=true",
                headers=_auth(token, idem="lim-cap-audio"),
                data={"source": "voice", "routeMode": "global"},
                files={"audio": ("big.wav", oversized_bytes, "audio/wav")},
            )
            assert r_cap_audio.status_code == 413
            assert r_cap_audio.json()["code"] == "payload_too_large"

            # 5. Capture multipart image upload -> 413
            r_cap_img = await client.post(
                "/v1/captures?sync=true",
                headers=_auth(token, idem="lim-cap-img"),
                data={"source": "image", "routeMode": "global"},
                files={"image": ("big.png", oversized_bytes, "image/png")},
            )
            assert r_cap_img.status_code == 413
            assert r_cap_img.json()["code"] == "payload_too_large"

            # 6. Capture JSON base64 upload -> 413
            r_cap_b64 = await client.post(
                "/v1/captures?sync=true",
                headers=_auth(token, idem="lim-cap-b64"),
                json={
                    "source": "voice",
                    "routeMode": "global",
                    "audioBase64": base64.b64encode(oversized_bytes).decode("ascii"),
                },
            )
            assert r_cap_b64.status_code == 413
            assert r_cap_b64.json()["code"] == "payload_too_large"

            # 6b. Oversized raw Capture JSON body -> 413 before JSON parsing
            r_cap_raw = await client.post(
                "/v1/captures?sync=true",
                headers={**_auth(token, idem="lim-cap-raw"), "Content-Type": "application/json"},
                content=huge_json,
            )
            assert r_cap_raw.status_code == 413
            assert r_cap_raw.json()["code"] == "payload_too_large"

            # 7. Preferences wallpaper upload -> 413
            r_wp = await client.post(
                "/v1/me/wallpaper",
                headers=_auth(token, idem="lim-wp"),
                files={"file": ("big.png", oversized_bytes, "image/png")},
            )
            assert r_wp.status_code == 413
            assert r_wp.json()["code"] == "payload_too_large"
    finally:
        await db.dispose()


# ============================================================================
# MW-046: RFC 9110 HTTP 206 Partial Content & Accept-Ranges on Media Routes
# ============================================================================


def test_mw046_parse_byte_ranges_rfc9110_conformance() -> None:
    assert parse_byte_ranges("bytes=0-1", 100) == [(0, 1)]
    assert parse_byte_ranges("BYTES=0-15", 100) == [(0, 15)]
    assert parse_byte_ranges("bytes=90-", 100) == [(90, 99)]
    assert parse_byte_ranges("bytes=-10", 100) == [(90, 99)]
    assert parse_byte_ranges("bytes=-500", 100) == [(0, 99)]
    assert parse_byte_ranges("bytes=50-9999", 100) == [(50, 99)]
    # Invalid / unsatisfiable ranges -> None (416)
    assert parse_byte_ranges("bytes=100-105", 100) is None
    assert parse_byte_ranges("bytes=20-10", 100) is None
    assert parse_byte_ranges("bytes=-0", 100) is None
    assert parse_byte_ranges("bytes=-", 100) is None
    assert parse_byte_ranges("bytes=abc-def", 100) is None
    assert parse_byte_ranges("items=0-10", 100) is None
    assert parse_byte_ranges("bytes=0-0", 0) is None


@pytest.mark.asyncio
async def test_mw046_http_206_range_and_416_across_materials_photos_and_wallpaper(
    tmp_path: Path,
) -> None:
    container, db, _ = await _build_container(tmp_path)
    try:
        uid, scope, token, dek = await _provision_user(container)
        app = _build_test_app(container)
        png = _make_png(size=(32, 32))
        wav = _make_wav(512)

        async with httpx.AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            # 1. Seed Gold person with main & avatar photos
            p_resp = await client.post(
                "/v1/persons",
                headers=_auth(token, idem="rng-p1"),
                json={"nameCn": "沈清秋", "tier": "gold"},
            )
            person_id = p_resp.json()["id"]

            up_main = await client.post(
                f"/v1/persons/{person_id}/photos/main",
                headers=_auth(token, idem="rng-main"),
                files={"file": ("main.png", png, "image/png")},
            )
            assert up_main.status_code == 200
            main_url = up_main.json()["mainPhotoUrl"]

            up_avatar = await client.post(
                f"/v1/persons/{person_id}/photos/avatar",
                headers=_auth(token, idem="rng-avatar"),
                files={"file": ("avatar.png", png, "image/png")},
            )
            assert up_avatar.status_code == 200
            avatar_url = up_avatar.json()["avatarUrl"]

            # 2. Seed voice material directly with encrypted WAV blob
            mat_id = new_id()
            wav_key = f"{uid}/materials/{mat_id}/voice.wav"
            await container.storage.put_encrypted(
                user_id=uid,
                dek=dek,
                object_key=wav_key,
                plaintext=wav,
                content_type="audio/wav",
            )
            now = container.clock.now()
            async with container.db.user_session(scope) as sess:
                sess.add(
                    RecordRow(
                        id=mat_id,
                        user_id=uid,
                        person_id=UUID(person_id),
                        kind="voice",
                        title_enc=container.cipher.encrypt_str(
                            dek,
                            "原声备忘",
                            user_id=uid,
                            table="records",
                            column="title_enc",
                            row_id=mat_id,
                        ),
                        body_enc=container.cipher.encrypt_str(
                            dek,
                            "晚安语音",
                            user_id=uid,
                            table="records",
                            column="body_enc",
                            row_id=mat_id,
                        ),
                        media_object_key=wav_key,
                        created_at=now,
                        updated_at=now,
                    )
                )
            mat_media_url = container.tokens.sign_media_path(
                f"/v1/materials/{mat_id}/media", user_id=uid, now=now
            )

            # 3. Upload custom wallpaper
            up_wp = await client.post(
                "/v1/me/wallpaper",
                headers=_auth(token, idem="rng-wp"),
                files={"file": ("wp.png", png, "image/png")},
            )
            assert up_wp.status_code == 200
            wp_url = up_wp.json()["wallpaperUrl"]

            # Verify RFC 9110 Range behavior across ALL 4 media URLs (materials, main, avatar, wallpaper)
            for media_url in (mat_media_url, main_url, avatar_url, wp_url):
                # Full GET -> 200 OK + Accept-Ranges: bytes
                full = await client.get(media_url)
                assert full.status_code == 200
                assert full.headers.get("accept-ranges") == "bytes"
                assert full.headers.get("cache-control") == "private, no-store"
                full_bytes = full.content
                total = len(full_bytes)
                assert int(full.headers["content-length"]) == total

                # iOS CoreMedia / AVPlayer 2-byte probe: Range: bytes=0-1 -> 206 Partial Content
                probe = await client.get(media_url, headers={"Range": "bytes=0-1"})
                assert probe.status_code == 206
                assert probe.headers.get("accept-ranges") == "bytes"
                assert probe.headers.get("content-range") == f"bytes 0-1/{total}"
                assert int(probe.headers["content-length"]) == 2
                assert probe.content == full_bytes[0:2]

                # Mid-stream slice: Range: bytes=4-15 -> 206 Partial Content
                mid = await client.get(media_url, headers={"Range": "bytes=4-15"})
                assert mid.status_code == 206
                assert mid.headers.get("content-range") == f"bytes 4-15/{total}"
                assert int(mid.headers["content-length"]) == 12
                assert mid.content == full_bytes[4:16]

                # Suffix range: Range: bytes=-8 -> 206 Partial Content
                tail = await client.get(media_url, headers={"Range": "bytes=-8"})
                assert tail.status_code == 206
                assert tail.headers.get("content-range") == f"bytes {total - 8}-{total - 1}/{total}"
                assert int(tail.headers["content-length"]) == 8
                assert tail.content == full_bytes[-8:]

                # Out-of-bounds range -> 416 Range Not Satisfiable
                oob = await client.get(
                    media_url, headers={"Range": f"bytes={total + 10}-{total + 20}"}
                )
                assert oob.status_code == 416
                assert oob.headers.get("content-range") == f"bytes */{total}"
                assert oob.headers.get("accept-ranges") == "bytes"

                # Reversed invalid range -> 416 Range Not Satisfiable
                rev = await client.get(media_url, headers={"Range": "bytes=15-5"})
                assert rev.status_code == 416
                assert rev.headers.get("content-range") == f"bytes */{total}"
    finally:
        await db.dispose()


# ============================================================================
# MW-078: Cross-Person Complete Material/Fact/Reminder Retrieval for Spotlight
# ============================================================================


@pytest.mark.asyncio
async def test_mw078_bootstrap_expanded_limits_and_per_person_high_limit_q_search(
    tmp_path: Path,
) -> None:
    container, db, clock = await _build_container(tmp_path)
    try:
        uid, scope, token, dek = await _provision_user(container)
        app = _build_test_app(container)
        base_ts = clock.now()

        async with httpx.AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            p1_id = UUID(
                (
                    await client.post(
                        "/v1/persons",
                        headers=_auth(token, idem="spot-p1"),
                        json={"nameCn": "沈清秋", "tier": "gold"},
                    )
                ).json()["id"]
            )
            p2_id = UUID(
                (
                    await client.post(
                        "/v1/persons",
                        headers=_auth(token, idem="spot-p2"),
                        json={"nameCn": "陈教授", "tier": "crystal"},
                    )
                ).json()["id"]
            )

            # Seed 15 materials on p1 (oldest index 0 has unique keyword beyond top-10!)
            # and 12 materials on p2 (oldest index 0 has unique cross-person keyword!)
            async with container.db.user_session(scope) as sess:
                for idx in range(15):
                    rid = new_id()
                    title = "京都宇治抹茶手帐" if idx == 0 else f"沈清秋记录-{idx:02d}"
                    body = "很早之前去宇治喝抹茶" if idx == 0 else f"日常记录内容-{idx:02d}"
                    sess.add(
                        RecordRow(
                            id=rid,
                            user_id=uid,
                            person_id=p1_id,
                            kind="note",
                            title_enc=container.cipher.encrypt_str(
                                dek,
                                title,
                                user_id=uid,
                                table="records",
                                column="title_enc",
                                row_id=rid,
                            ),
                            body_enc=container.cipher.encrypt_str(
                                dek,
                                body,
                                user_id=uid,
                                table="records",
                                column="body_enc",
                                row_id=rid,
                            ),
                            created_at=base_ts + timedelta(minutes=idx),
                            updated_at=base_ts + timedelta(minutes=idx),
                        )
                    )
                for idx in range(12):
                    rid = new_id()
                    title = "冲绳潜水计划" if idx == 0 else f"陈教授记录-{idx:02d}"
                    body = "明年夏天去冲绳看珊瑚" if idx == 0 else f"学术交流-{idx:02d}"
                    sess.add(
                        RecordRow(
                            id=rid,
                            user_id=uid,
                            person_id=p2_id,
                            kind="note",
                            title_enc=container.cipher.encrypt_str(
                                dek,
                                title,
                                user_id=uid,
                                table="records",
                                column="title_enc",
                                row_id=rid,
                            ),
                            body_enc=container.cipher.encrypt_str(
                                dek,
                                body,
                                user_id=uid,
                                table="records",
                                column="body_enc",
                                row_id=rid,
                            ),
                            created_at=base_ts + timedelta(minutes=idx),
                            updated_at=base_ts + timedelta(minutes=idx),
                        )
                    )
                # Seed facts and reminders across both persons
                fid2 = new_id()
                sess.add(
                    FactRow(
                        id=fid2,
                        user_id=uid,
                        person_id=p2_id,
                        type="preference",
                        polarity="positive",
                        content_enc=container.cipher.encrypt_str(
                            dek,
                            "偏爱武夷岩茶大红袍",
                            user_id=uid,
                            table="facts",
                            column="content_enc",
                            row_id=fid2,
                        ),
                        status="confirmed",
                        created_by="user",
                        valid_at=base_ts,
                        created_at=base_ts,
                        updated_at=base_ts,
                    )
                )
                rem_id = new_id()
                sess.add(
                    ReminderRow(
                        id=rem_id,
                        user_id=uid,
                        person_id=p2_id,
                        title_enc=container.cipher.encrypt_str(
                            dek,
                            "送陈教授教师节礼盒",
                            user_id=uid,
                            table="reminders",
                            column="title_enc",
                            row_id=rem_id,
                        ),
                        rule="once",
                        once_date=date(2026, 9, 10),
                        lead_days=[7, 1],
                        next_fire_at=base_ts + timedelta(days=10),
                        status="active",
                        created_at=base_ts,
                        updated_at=base_ts,
                    )
                )

            # 1. Default GET /v1/bootstrap preserves exact top-10 contract for backwards compatibility
            b_default = await client.get("/v1/bootstrap", headers=_auth(token))
            assert b_default.status_code == 200
            people_default = b_default.json()["people"]
            assert len(people_default[str(p1_id)]["materials"]) == 10
            assert len(people_default[str(p2_id)]["materials"]) == 10

            # 2. Expanded GET /v1/bootstrap?materialsLimit=30&factsLimit=50&remindersLimit=20
            #    exposes ALL materials beyond top-10, facts, and reminders across ALL persons!
            b_full = await client.get(
                "/v1/bootstrap?materialsLimit=30&factsLimit=50&remindersLimit=20",
                headers=_auth(token),
            )
            assert b_full.status_code == 200
            people_full = b_full.json()["people"]
            p1_titles = [m["title"] for m in people_full[str(p1_id)]["materials"]]
            p2_titles = [m["title"] for m in people_full[str(p2_id)]["materials"]]
            assert len(p1_titles) == 15
            assert "京都宇治抹茶手帐" in p1_titles
            assert len(p2_titles) == 12
            assert "冲绳潜水计划" in p2_titles
            assert any("武夷岩茶" in f["content"] for f in people_full[str(p2_id)]["facts"])
            assert any(
                "教师节礼盒" in r["title"] for r in people_full[str(p2_id)]["upcomingReminders"]
            )

            # 3. Invalid bootstrap limit -> 422
            b_bad = await client.get("/v1/bootstrap?materialsLimit=999", headers=_auth(token))
            assert b_bad.status_code == 422

            # 4. Per-person high limit (`limit=100`) & server-side `q` search on materials and facts
            m_all = await client.get(
                f"/v1/persons/{p1_id}/materials?limit=100", headers=_auth(token)
            )
            assert m_all.status_code == 200
            assert len(m_all.json()["items"]) == 15

            m_search = await client.get(
                f"/v1/persons/{p1_id}/materials?q=宇治抹茶", headers=_auth(token)
            )
            assert m_search.status_code == 200
            assert [m["title"] for m in m_search.json()["items"]] == ["京都宇治抹茶手帐"]

            f_search = await client.get(f"/v1/persons/{p2_id}/facts?q=大红袍", headers=_auth(token))
            assert f_search.status_code == 200
            assert [f["content"] for f in f_search.json()["items"]] == ["偏爱武夷岩茶大红袍"]
    finally:
        await db.dispose()
