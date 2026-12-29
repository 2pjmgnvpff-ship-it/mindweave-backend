"""TDD unit tests for Task 2: `CapturePipelineService` Non-Chat Photo/Ticket Synthesis,
PIA Shield 2 Ephemeral Wipe & Silver Shield Enforcement.
"""

from __future__ import annotations

import hashlib
import io
import json
import sqlite3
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
from PIL import Image
from sqlalchemy import ARRAY as SQLA_ARRAY
from sqlalchemy import Table, event, select
from sqlalchemy.dialects.postgresql import ARRAY as PG_ARRAY
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.ext.compiler import compiles

from mindweave.ai.adapters.fake import FakeAdapter
from mindweave.ai.schemas.contracts import (
    ExtractedFactItem,
    ExtractRecordInput,
    ExtractRecordOutput,
    ScreenshotParseOutput,
    TranscribeInput,
    TranscribeOutput,
)
from mindweave.core.clock import ManualClock
from mindweave.core.config import Settings
from mindweave.core.crypto import EnvelopeCipher, EnvKekProvider
from mindweave.core.db import Base
from mindweave.core.dependencies import AppContainer
from mindweave.core.errors import register_exception_handlers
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
from mindweave.modules.bootstrap.api.router import router as bootstrap_router
from mindweave.modules.capture.api.router import router as capture_router
from mindweave.modules.capture.application.service import (
    CaptureIngestCommand,
    CapturePipelineService,
)
from mindweave.modules.memory.api.router import router as memory_router
from mindweave.modules.people.api.router import router as people_router
from mindweave.modules.preferences.api.router import router as preferences_router
from mindweave.shared.enums import (
    CaptureSource,
    CaptureStatus,
    FactType,
    Polarity,
    RecordKind,
    RouteMode,
    SourceSpeaker,
)
from mindweave.shared.events import EventBus
from mindweave.shared.scopes import UserScope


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


class _RecordingMultimodalGateway:
    """Deterministic multimodal VLM stub recording forwarded `media_bytes` / `media_mime_type`."""

    def __init__(
        self,
        *,
        parsed_shot: ScreenshotParseOutput,
        facts: list[ExtractedFactItem] | None = None,
        use_fake_extract: bool = False,
    ) -> None:
        from mindweave.ai.gateway import ModelGateway

        self.parsed_shot = parsed_shot
        self._facts = facts
        self._use_fake_extract = use_fake_extract
        self._fake = FakeAdapter()
        self._real_gateway = ModelGateway(
            Settings(_env_file=None, environment="test", ai_primary_provider="fake"),
            adapters={"fake": self._fake},
        )
        self.fail_extract_once = False
        self.parse_calls: list[tuple[bytes, str, str | None]] = []
        self.extract_calls: list[tuple[ExtractRecordInput, bytes | None, str | None]] = []

    async def transcribe(
        self,
        *,
        scope: UserScope,
        payload: TranscribeInput,
        session: Any = None,
    ) -> TranscribeOutput:
        del scope, payload, session
        return TranscribeOutput(raw_transcript="", corrected_transcript="", duration_ms=1000)

    async def parse_screenshot(
        self,
        *,
        scope: UserScope,
        image_bytes: bytes,
        mime_type: str,
        target_person_name: str | None = None,
        session: Any = None,
    ) -> ScreenshotParseOutput:
        del scope, session
        self.parse_calls.append((image_bytes, mime_type, target_person_name))
        return self.parsed_shot

    async def extract_record(
        self,
        *,
        scope: UserScope,
        payload: ExtractRecordInput,
        session: Any = None,
        media_bytes: bytes | None = None,
        media_mime_type: str | None = None,
    ) -> tuple[ExtractRecordOutput, str, str]:
        self.extract_calls.append((payload, media_bytes, media_mime_type))
        if self.fail_extract_once:
            self.fail_extract_once = False
            raise RuntimeError("Simulated VLM extract_record timeout")
        if self._use_fake_extract:
            return await self._real_gateway.extract_record(
                scope=scope,
                payload=payload,
                session=session,
                media_bytes=media_bytes,
                media_mime_type=media_mime_type,
            )

        if self._facts is not None:
            return (
                ExtractRecordOutput(
                    scoped_person_locked=bool(payload.scoped_person_id is not None),
                    facts=list(self._facts),
                ),
                "1.1.0",
                "lora:mw-extract-safety-lora",
            )

        target_id = payload.scoped_person_id
        target_name = payload.known_persons[0].display_name if payload.known_persons else "老周"
        return (
            ExtractRecordOutput(
                scoped_person_locked=bool(target_id is not None),
                facts=[
                    ExtractedFactItem(
                        person_mention=target_name,
                        person_id=target_id,
                        fact_type=FactType.TABOO,
                        polarity=Polarity.NEGATIVE,
                        source_speaker=SourceSpeaker.NARRATOR,
                        title="不能吃辣",
                        content="吃鸳鸯火锅全程只捞清汤，吃不了辣",
                        confidence=0.95,
                    )
                ],
            ),
            "1.1.0",
            "lora:mw-extract-safety-lora",
        )


async def _build_container(
    tmp_path: Path,
    *,
    gateway: Any,
) -> tuple[AppContainer, _SqliteDatabaseManager, ManualClock]:
    settings = Settings(
        _env_file=None,
        environment="test",
        blob_storage_dir=tmp_path / "blobs",
        ephemeral_screenshot_by_default=True,
        embed_worker_in_api=False,
    )
    clock = ManualClock(datetime(2026, 12, 24, 11, 30, 0, tzinfo=UTC))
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
    email: str = "multimodal@mindweave.local",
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
        sess.add(
            UserPreferenceRow(
                user_id=uid,
                timezone="Asia/Shanghai",
                updated_at=now,
            )
        )
    access_token, _ = container.tokens.create_access_token(uid, now=now)
    return uid, scope, access_token, dek


def _auth(token: str, *, idem: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}", "Idempotency-Key": idem}


def _make_png(color: tuple[int, int, int] = (224, 132, 92)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (48, 48), color=color).save(buf, format="PNG")
    return buf.getvalue()


def _list_blob_files(container: AppContainer, uid: UUID) -> list[Path]:
    user_dir = container.settings.blob_storage_dir / str(uid)
    if not user_dir.exists():
        return []
    return [p for p in user_dir.rglob("*") if p.is_file()]


@pytest.mark.asyncio
async def test_bare_photo_ephemeral_capture_extracts_note_and_purges_bytes(
    tmp_path: Path,
) -> None:
    """Bare non-chat photo (`keepOriginalMedia=False`, `raw_text=""`) synthesizes non-empty text,
    forwards raw image bytes to `extract_record`, persists a zero-media `RecordKind.NOTE` + facts,
    and destroys all ephemeral image bytes/objects in `finally` (PIA Shield 2).
    """
    gateway = _RecordingMultimodalGateway(
        parsed_shot=ScreenshotParseOutput(
            is_group_chat=False,
            bubbles=[],
            formatted_transcript="",
            image_kind="lifestyle_photo",
            visual_summary="双人红油鸳鸯火锅餐桌，老周只捞清汤碗不碰红汤",
            ocr_text="外卖小票备注：老周严重花生过敏不能吃花生",
            detected_date="2026-10-18",
            detected_location="成都蜀九香火锅",
        ),
        use_fake_extract=True,
    )
    container, db, _ = await _build_container(tmp_path, gateway=gateway)
    try:
        uid, scope, token, dek = await _provision_user(container)
        app = _build_test_app(container)
        png_bytes = _make_png()

        async with httpx.AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            p_resp = await client.post(
                "/v1/persons",
                headers=_auth(token, idem="create-laozhou"),
                json={"nameCn": "老周", "roleTag": "大学挚友", "tier": "gold"},
            )
            assert p_resp.status_code == 201
            laozhou_id = UUID(p_resp.json()["id"])

            # 1. Inline bare photo upload (`keepOriginalMedia=false`, `text=""`)
            cap_resp = await client.post(
                "/v1/captures",
                headers=_auth(token, idem="bare-photo-inline"),
                data={
                    "source": "image",
                    "routeMode": "current",
                    "activePersonId": str(laozhou_id),
                    "keepOriginalMedia": "false",
                    "sync": "true",
                },
                files={"image": ("hotpot.png", png_bytes, "image/png")},
            )
            assert cap_resp.status_code == 201, cap_resp.text
            body = cap_resp.json()
            assert body["status"] in (
                CaptureStatus.COMPLETED.value,
                CaptureStatus.NEEDS_REVIEW.value,
            )
            assert body["status"] != CaptureStatus.SAVED_AS_NOTE.value
            assert "鸳鸯火锅" in body["transcript"]
            assert "[VISUAL_SUMMARY]" not in body["transcript"]
            assert "[图片画面]" not in body["transcript"]

            # `extract_record` received sanitized image bytes BEFORE `finally` wipe
            assert len(gateway.extract_calls) == 1
            ext_in, ext_media_bytes, ext_media_mime = gateway.extract_calls[0]
            assert ext_media_bytes is not None and len(ext_media_bytes) > 0
            assert ext_media_mime == "image/png"
            assert "花生过敏" in ext_in.text

            # PIA Shield 2: zero stored image keys in DB and zero blob files on disk
            cap_id = UUID(body["captureId"])
            async with container.db.user_session(scope) as sess:
                cap_row = await sess.get(CaptureRow, cap_id)
                assert cap_row is not None
                assert cap_row.image_object_key is None
                assert cap_row.keep_original_media is False
                assert cap_row.error_code is None

                recs = (
                    await sess.scalars(select(RecordRow).where(RecordRow.capture_id == cap_id))
                ).all()
                assert len(recs) == 1
                assert recs[0].kind == RecordKind.NOTE.value
                assert recs[0].media_object_key is None

                facts = (
                    await sess.scalars(select(FactRow).where(FactRow.capture_id == cap_id))
                ).all()
                assert len(facts) >= 1
                decrypted_facts = [
                    container.cipher.decrypt_str(
                        dek,
                        f.content_enc,
                        user_id=uid,
                        table="facts",
                        column="content_enc",
                        row_id=f.id,
                    )
                    for f in facts
                ]
                assert any("花生" in txt for txt in decrypted_facts)

            assert _list_blob_files(container, uid) == []

            # 2. Async staged `_ephemeral` object key flow (`preferAsync=True`) -> deleted in `finally`
            svc = CapturePipelineService(container)
            queued, _, code = await svc.submit_capture(
                CaptureIngestCommand(
                    scope=scope,
                    source=CaptureSource.IMAGE,
                    route_mode=RouteMode.CURRENT,
                    active_person_id=laozhou_id,
                    text="",
                    image_bytes=png_bytes,
                    keep_original_media=False,
                    prefer_async=True,
                    idem_key="bare-photo-async",
                )
            )
            assert code == 202
            assert queued is not None
            # Drain detached background task
            from mindweave.modules.capture.application.service import _DETACHED_BG_TASKS

            if _DETACHED_BG_TASKS:
                await next(iter(_DETACHED_BG_TASKS))
            assert _list_blob_files(container, uid) == []
    finally:
        await db.dispose()


@pytest.mark.asyncio
async def test_gold_photo_with_keep_media_creates_photo_ticket_and_forwards_bytes_to_extract(
    tmp_path: Path,
) -> None:
    """Gold/Crystal photo/ticket with `keepOriginalMedia=True`:
    - Forwards `img_bytes` + `img_mime` to `gateway.extract_record(...)`
    - Keeps `parsed_chat_messages` empty when `image_kind != "chat_screenshot"` even if `ocr_text` contains colons
    - Persists `RecordKind.PHOTO` via `build_photo_ticket_metadata(...)` with `detected_date` / `detected_location`
    - Keeps user `raw_text` verbatim on `cardMeta.backText` (or falls back cleanly when `raw_text` is empty).
    """
    gateway = _RecordingMultimodalGateway(
        parsed_shot=ScreenshotParseOutput(
            is_group_chat=False,
            bubbles=[],
            formatted_transcript="",
            image_kind="lifestyle_photo",
            visual_summary="红油鸳鸯锅餐桌，老周面前清汤碗堆满毛肚",
            ocr_text="桌号：A12 锅底：红油拼菌汤",
            detected_date="2026-08-22",
            detected_location="成都蜀九香火锅",
        ),
        use_fake_extract=True,
    )
    container, db, _ = await _build_container(tmp_path, gateway=gateway)
    try:
        uid, scope, token, dek = await _provision_user(container)
        app = _build_test_app(container)
        png_bytes = _make_png((235, 110, 75))

        async with httpx.AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            p_resp = await client.post(
                "/v1/persons",
                headers=_auth(token, idem="create-gold-laozhou"),
                json={"nameCn": "老周", "roleTag": "大学挚友", "tier": "gold"},
            )
            assert p_resp.status_code == 201
            laozhou_id = p_resp.json()["id"]

            user_caption = "和老周在成都吃鸳鸯锅，他嘴硬其实完全不能吃辣"
            cap_resp = await client.post(
                "/v1/captures",
                headers=_auth(token, idem="gold-photo-keep-1"),
                data={
                    "source": "image",
                    "routeMode": "current",
                    "activePersonId": laozhou_id,
                    "text": user_caption,
                    "keepOriginalMedia": "true",
                    "sync": "true",
                },
                files={"photo": ("hotpot_frame.png", png_bytes, "image/png")},
            )
            assert cap_resp.status_code == 201, cap_resp.text
            cap_body = cap_resp.json()
            assert len(cap_body["splits"]) == 1
            assert cap_body["splits"][0]["kind"] == RecordKind.PHOTO.value

            # Verify multimodal bytes reached `extract_record`
            assert len(gateway.extract_calls) == 1
            _, forwarded_bytes, forwarded_mime = gateway.extract_calls[0]
            assert forwarded_bytes is not None and len(forwarded_bytes) > 0
            assert forwarded_mime == "image/png"

            # Verify `RecordKind.PHOTO` + `PhotoTicketMetadata` (NOT misparsed as WeChat chat card!)
            mat_id = UUID(cap_body["splits"][0]["materialId"])
            async with container.db.user_session(scope) as sess:
                rec = await sess.get(RecordRow, mat_id)
                assert rec is not None
                assert rec.kind == RecordKind.PHOTO.value
                assert rec.media_object_key is not None
                assert rec.card_meta_enc is not None
                card_meta = container.cipher.decrypt_json(
                    dek,
                    rec.card_meta_enc,
                    user_id=uid,
                    table="records",
                    column="card_meta_enc",
                    row_id=rec.id,
                )

            assert "messages" not in card_meta
            assert card_meta["backText"] == user_caption
            assert card_meta["dateLabel"] == "08·22"
            assert card_meta["sceneLabel"] == "08·22 · 成都蜀九香火锅"
            assert card_meta["ticketMeta"] == {
                "year": "2026",
                "month": "08",
                "day": "22",
                "location": "成都蜀九香火锅",
                "mediaType": "photo",
                "duration": None,
            }

            # Case 2b: Bare `ticket_stub` (`text=""`) on Gold with `keepOriginalMedia=True`
            gateway.parsed_shot = ScreenshotParseOutput(
                is_group_chat=False,
                bubbles=[],
                formatted_transcript="",
                image_kind="ticket_stub",
                visual_summary="草莓音乐节双日演出实体票根",
                ocr_text="场馆：成都非遗博览园 票价：¥680",
                detected_date="2026-10-03",
                detected_location="成都非遗博览园",
            )
            stub_resp = await client.post(
                "/v1/captures",
                headers=_auth(token, idem="gold-ticket-bare-keep"),
                data={
                    "source": "image",
                    "routeMode": "current",
                    "activePersonId": laozhou_id,
                    "keepOriginalMedia": "true",
                    "sync": "true",
                },
                files={"photo": ("strawberry_stub.png", png_bytes, "image/png")},
            )
            assert stub_resp.status_code == 201, stub_resp.text
            stub_mat_id = UUID(stub_resp.json()["splits"][0]["materialId"])
            async with container.db.user_session(scope) as sess:
                stub_rec = await sess.get(RecordRow, stub_mat_id)
                assert stub_rec is not None
                assert stub_rec.kind == RecordKind.PHOTO.value
                assert stub_rec.card_meta_enc is not None
                stub_meta = container.cipher.decrypt_json(
                    dek,
                    stub_rec.card_meta_enc,
                    user_id=uid,
                    table="records",
                    column="card_meta_enc",
                    row_id=stub_rec.id,
                )
            assert "messages" not in stub_meta
            assert "草莓音乐节" in stub_meta["backText"]
            assert "[图片画面]" not in stub_meta["backText"]
            assert "[VISUAL_SUMMARY]" not in stub_meta["backText"]
            assert stub_meta["ticketMeta"]["year"] == "2026"
            assert stub_meta["ticketMeta"]["month"] == "10"
            assert stub_meta["ticketMeta"]["day"] == "03"
            assert stub_meta["ticketMeta"]["location"] == "成都非遗博览园"
    finally:
        await db.dispose()


@pytest.mark.asyncio
async def test_silver_keep_media_lifestyle_photo_purges_blob_and_blocks_photo_card(
    tmp_path: Path,
) -> None:
    """Silver Shield (`Tier.SILVER`) smuggled `lifestyle_photo` or `ticket_stub` via `POST /v1/captures`
    (both `routeMode='current'` and `routeMode='global'`, even with `keepOriginalMedia=True`)
    deletes pre-saved `capture.image_object_key` from storage, clears `image_object_key=None` and
    `keep_original_media=False`, strips `evidence_meta`, and guarantees `0` `RecordKind.PHOTO` cards
    and `0` retained lifestyle image blobs; whereas `documentary_receipt` on Silver STILL preserves
    SHA-256 `isEvidence=True` documentary receipt metadata and encrypted media!
    """
    gateway = _RecordingMultimodalGateway(
        parsed_shot=ScreenshotParseOutput(
            is_group_chat=False,
            bubbles=[],
            formatted_transcript="",
            image_kind="lifestyle_photo",
            visual_summary="合租客厅夜宵烧烤聚餐桌面照片",
            ocr_text="",
            detected_date="2026-11-12",
            detected_location="合租公寓客厅",
        ),
        use_fake_extract=True,
    )
    container, db, _ = await _build_container(tmp_path, gateway=gateway)
    try:
        uid, scope, token, dek = await _provision_user(container)
        app = _build_test_app(container)
        png_bytes = _make_png((140, 155, 175))

        async with httpx.AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            s_resp = await client.post(
                "/v1/persons",
                headers=_auth(token, idem="create-silver-zhaokai"),
                json={"nameCn": "室友赵凯", "roleTag": "合租室友", "tier": "silver"},
            )
            assert s_resp.status_code == 201
            zhaokai_id = UUID(s_resp.json()["id"])

            # 1. Smuggled `lifestyle_photo` in `routeMode='current'` with `keepOriginalMedia=true`
            smuggle_current = await client.post(
                "/v1/captures",
                headers=_auth(token, idem="silver-smuggle-lifestyle-current"),
                data={
                    "source": "image",
                    "routeMode": "current",
                    "activePersonId": str(zhaokai_id),
                    "text": "室友赵凯晚上吃烧烤没收拾餐桌",
                    "keepOriginalMedia": "true",
                    "sync": "true",
                },
                files={"image": ("bbq.png", png_bytes, "image/png")},
            )
            assert smuggle_current.status_code == 201, smuggle_current.text
            cur_cap_id = UUID(smuggle_current.json()["captureId"])

            # 2. Smuggled `ticket_stub` in `routeMode='global'` resolving to Silver `室友赵凯` with `keepOriginalMedia=true`
            gateway.parsed_shot = ScreenshotParseOutput(
                is_group_chat=False,
                bubbles=[],
                formatted_transcript="",
                image_kind="ticket_stub",
                visual_summary="Livehouse 演出票根",
                ocr_text="演出：周末摇滚夜 场馆：育音堂",
                detected_date="2026-11-15",
                detected_location="育音堂",
            )
            smuggle_global = await client.post(
                "/v1/captures",
                headers=_auth(token, idem="silver-smuggle-ticket-global"),
                data={
                    "source": "image",
                    "routeMode": "global",
                    "text": "室友赵凯把演出票根丢在玄关鞋柜上",
                    "keepOriginalMedia": "true",
                    "sync": "true",
                },
                files={"image": ("ticket.png", png_bytes, "image/png")},
            )
            assert smuggle_global.status_code == 201, smuggle_global.text
            glob_cap_id = UUID(smuggle_global.json()["captureId"])

            async with container.db.user_session(scope) as sess:
                for cid in (cur_cap_id, glob_cap_id):
                    c_row = await sess.get(CaptureRow, cid)
                    assert c_row is not None
                    assert c_row.image_object_key is None
                    assert c_row.keep_original_media is False

                    recs = (
                        await sess.scalars(select(RecordRow).where(RecordRow.capture_id == cid))
                    ).all()
                    assert len(recs) == 1
                    assert recs[0].kind == RecordKind.NOTE.value
                    assert recs[0].media_object_key is None
                    if recs[0].card_meta_enc is not None:
                        cm = container.cipher.decrypt_json(
                            dek,
                            recs[0].card_meta_enc,
                            user_id=uid,
                            table="records",
                            column="card_meta_enc",
                            row_id=recs[0].id,
                        )
                        assert "ticketMeta" not in cm
                        assert "isEvidence" not in cm
                        assert "evidenceSha256" not in cm

            # Zero retained lifestyle/ticket blobs on disk!
            assert _list_blob_files(container, uid) == []

            # 3. Legitimate `documentary_receipt` on Silver WITH `keepOriginalMedia=true` / `isEvidence=true`
            # MUST still retain encrypted blob + SHA-256 `isEvidence=True` metadata on a `RecordKind.NOTE` card!
            receipt_bytes = _make_png((200, 210, 220))
            expected_sha256 = hashlib.sha256(receipt_bytes).hexdigest()
            gateway.parsed_shot = ScreenshotParseOutput(
                is_group_chat=False,
                bubbles=[],
                formatted_transcript="",
                image_kind="documentary_receipt",
                visual_summary="微信转账电子回单",
                ocr_text="收款方：室友赵凯 金额：¥1,800.00 备注：周转借款",
                detected_date="2026-08-19",
                detected_location=None,
            )
            doc_resp = await client.post(
                "/v1/captures",
                headers=_auth(token, idem="silver-valid-receipt"),
                data={
                    "source": "image",
                    "routeMode": "current",
                    "activePersonId": str(zhaokai_id),
                    "text": "室友赵凯周转借款 ¥1,800，约定发薪日归还",
                    "keepOriginalMedia": "true",
                    "isEvidence": "true",
                    "sync": "true",
                },
                files={"image": ("transfer_receipt.png", receipt_bytes, "image/png")},
            )
            assert doc_resp.status_code == 201, doc_resp.text
            doc_cap_id = UUID(doc_resp.json()["captureId"])

            async with container.db.user_session(scope) as sess:
                doc_cap = await sess.get(CaptureRow, doc_cap_id)
                assert doc_cap is not None
                assert doc_cap.image_object_key is not None
                assert doc_cap.keep_original_media is True

                doc_recs = (
                    await sess.scalars(select(RecordRow).where(RecordRow.capture_id == doc_cap_id))
                ).all()
                assert len(doc_recs) == 1
                assert doc_recs[0].kind == RecordKind.NOTE.value
                assert doc_recs[0].media_object_key == doc_cap.image_object_key
                assert doc_recs[0].card_meta_enc is not None
                doc_cm = container.cipher.decrypt_json(
                    dek,
                    doc_recs[0].card_meta_enc,
                    user_id=uid,
                    table="records",
                    column="card_meta_enc",
                    row_id=doc_recs[0].id,
                )
                assert doc_cm["isEvidence"] is True
                assert doc_cm["recordKind"] == "evidence"
                assert doc_cm["evidenceSha256"] == expected_sha256
                assert "ticketMeta" not in doc_cm

            # Only the 1 legitimate documentary receipt blob (+ .ct content-type sidecar) exists on disk
            assert len(_list_blob_files(container, uid)) == 2
    finally:
        await db.dispose()


@pytest.mark.asyncio
async def test_chat_screenshot_backward_compat_and_crystal_photo_ticket_and_global_silver_receipt(
    tmp_path: Path,
) -> None:
    """Verify:
    - `image_kind == 'chat_screenshot'` keeps `media_bytes=None` on `extract_record` and parses chat bubbles;
    - `Tier.CRYSTAL` with `keepOriginalMedia=True` creates `RecordKind.PHOTO` with `detected_date`/`detected_location`;
    - `routeMode='global'` `documentary_receipt` resolving to `Tier.SILVER` preserves SHA-256 `isEvidence=True`.
    """
    from mindweave.ai.schemas.contracts import ScreenshotBubble

    gateway = _RecordingMultimodalGateway(
        parsed_shot=ScreenshotParseOutput(
            is_group_chat=False,
            bubbles=[
                ScreenshotBubble(
                    speaker=SourceSpeaker.TARGET_PERSON,
                    speaker_label="阿宁",
                    text="我最近对芒果严重过敏",
                ),
                ScreenshotBubble(
                    speaker=SourceSpeaker.USER_SELF,
                    speaker_label="我",
                    text="我香菜过敏，周六我帮你带椰子水",
                ),
            ],
            formatted_transcript="[LEFT_BUBBLE/阿宁]: 我最近对芒果严重过敏\n[RIGHT_BUBBLE/我]: 我香菜过敏，周六我帮你带椰子水",
            image_kind="chat_screenshot",
        ),
        use_fake_extract=True,
    )
    container, db, _ = await _build_container(tmp_path, gateway=gateway)
    try:
        uid, scope, token, dek = await _provision_user(container)
        app = _build_test_app(container)
        png_bytes = _make_png((120, 175, 210))

        async with httpx.AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            c_resp = await client.post(
                "/v1/persons",
                headers=_auth(token, idem="create-crystal-aning"),
                json={"nameCn": "阿宁", "roleTag": "乐队鼓手", "tier": "crystal"},
            )
            assert c_resp.status_code == 201
            aning_id = c_resp.json()["id"]

            s_resp = await client.post(
                "/v1/persons",
                headers=_auth(token, idem="create-silver-zk2"),
                json={"nameCn": "室友赵凯", "roleTag": "合租室友", "tier": "silver"},
            )
            assert s_resp.status_code == 201

            # 1. Chat screenshot ephemeral upload -> `media_bytes` is None on `extract_record`, `RecordKind.CHAT`
            chat_cap = await client.post(
                "/v1/captures",
                headers=_auth(token, idem="chat-shot-compat"),
                data={
                    "source": "image",
                    "routeMode": "current",
                    "activePersonId": aning_id,
                    "keepOriginalMedia": "false",
                    "sync": "true",
                },
                files={"image": ("wechat.png", png_bytes, "image/png")},
            )
            assert chat_cap.status_code == 201, chat_cap.text
            assert chat_cap.json()["splits"][0]["kind"] == RecordKind.CHAT.value
            _, chat_ext_bytes, chat_ext_mime = gateway.extract_calls[-1]
            assert chat_ext_bytes is None
            assert chat_ext_mime is None

            # 2. Crystal contact non-chat ticket stub with `keepOriginalMedia=true` -> `RecordKind.PHOTO`
            gateway.parsed_shot = ScreenshotParseOutput(
                image_kind="ticket_stub",
                visual_summary="育音堂周末独立乐队演出票根",
                ocr_text="演出：独立之夜 检票口：B2",
                detected_date="2026/11/08",
                detected_location="上海育音堂",
            )
            crystal_cap = await client.post(
                "/v1/captures",
                headers=_auth(token, idem="crystal-ticket-keep"),
                data={
                    "source": "image",
                    "routeMode": "current",
                    "activePersonId": aning_id,
                    "text": "陪阿宁试音顺便留张票根",
                    "keepOriginalMedia": "true",
                    "sync": "true",
                },
                files={"photo": ("yuyintang.png", png_bytes, "image/png")},
            )
            assert crystal_cap.status_code == 201, crystal_cap.text
            assert crystal_cap.json()["splits"][0]["kind"] == RecordKind.PHOTO.value
            crystal_mat_id = UUID(crystal_cap.json()["splits"][0]["materialId"])

            async with container.db.user_session(scope) as sess:
                c_rec = await sess.get(RecordRow, crystal_mat_id)
                assert c_rec is not None and c_rec.card_meta_enc is not None
                c_meta = container.cipher.decrypt_json(
                    dek,
                    c_rec.card_meta_enc,
                    user_id=uid,
                    table="records",
                    column="card_meta_enc",
                    row_id=c_rec.id,
                )
            assert c_meta["backText"] == "陪阿宁试音顺便留张票根"
            assert c_meta["ticketMeta"]["year"] == "2026"
            assert c_meta["ticketMeta"]["month"] == "11"
            assert c_meta["ticketMeta"]["day"] == "08"
            assert c_meta["ticketMeta"]["location"] == "上海育音堂"

            # 3. Global mode `documentary_receipt` with `keepOriginalMedia=true` resolving to Silver `室友赵凯`
            gateway.parsed_shot = ScreenshotParseOutput(
                image_kind="documentary_receipt",
                visual_summary="国家电网电费分摊账单回单",
                ocr_text="户名：室友赵凯 欠缴公摊电费 ¥312.00",
                detected_date="2026-10-05",
            )
            global_doc = await client.post(
                "/v1/captures",
                headers=_auth(token, idem="global-silver-doc"),
                data={
                    "source": "image",
                    "routeMode": "global",
                    "keepOriginalMedia": "true",
                    "sync": "true",
                },
                files={"image": ("utility_bill.png", png_bytes, "image/png")},
            )
            assert global_doc.status_code == 201, global_doc.text
            g_cap_id = UUID(global_doc.json()["captureId"])
            async with container.db.user_session(scope) as sess:
                g_cap = await sess.get(CaptureRow, g_cap_id)
                assert g_cap is not None and g_cap.image_object_key is not None
                g_recs = (
                    await sess.scalars(select(RecordRow).where(RecordRow.capture_id == g_cap_id))
                ).all()
                assert len(g_recs) == 1
                assert g_recs[0].kind == RecordKind.NOTE.value
                assert g_recs[0].media_object_key == g_cap.image_object_key
                assert g_recs[0].card_meta_enc is not None
                g_meta = container.cipher.decrypt_json(
                    dek,
                    g_recs[0].card_meta_enc,
                    user_id=uid,
                    table="records",
                    column="card_meta_enc",
                    row_id=g_recs[0].id,
                )
                assert g_meta["isEvidence"] is True
                assert g_meta["evidenceSha256"]
    finally:
        await db.dispose()


@pytest.mark.asyncio
async def test_extract_failure_still_wipes_ephemeral_and_purges_silver_lifestyle_blob(
    tmp_path: Path,
) -> None:
    """Even when `gateway.extract_record` raises an error after `parse_screenshot`:
    - Ephemeral upload deletes `_ephemeral` blob in `finally` and saves synthesized fallback note;
    - Silver smuggled `lifestyle_photo` (`keepOriginalMedia=True`, `isEvidence=True`) purges pre-saved
      `image_object_key`, clears `evidence_meta`, and leaves `0` blobs on disk.
    """
    gateway = _RecordingMultimodalGateway(
        parsed_shot=ScreenshotParseOutput(
            image_kind="lifestyle_photo",
            visual_summary="周末露营草坪野餐合照",
            detected_date="2026-09-14",
            detected_location="滴水湖露营地",
        ),
        use_fake_extract=True,
    )
    container, db, _ = await _build_container(tmp_path, gateway=gateway)
    try:
        uid, scope, token, _dek = await _provision_user(container)
        app = _build_test_app(container)
        png_bytes = _make_png((100, 180, 130))

        async with httpx.AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            s_resp = await client.post(
                "/v1/persons",
                headers=_auth(token, idem="create-silver-fallback"),
                json={"nameCn": "室友赵凯", "roleTag": "合租室友", "tier": "silver"},
            )
            assert s_resp.status_code == 201
            zhaokai_id = UUID(s_resp.json()["id"])

            # Smuggled `lifestyle_photo` with BOTH `keepOriginalMedia=true` and `isEvidence=true`
            # when `extract_record` fails -> fallback note MUST STILL purge Silver photo & strip evidence!
            gateway.fail_extract_once = True
            fb_resp = await client.post(
                "/v1/captures",
                headers=_auth(token, idem="silver-fallback-purge"),
                data={
                    "source": "image",
                    "routeMode": "current",
                    "activePersonId": str(zhaokai_id),
                    "keepOriginalMedia": "true",
                    "isEvidence": "true",
                    "sync": "true",
                },
                files={"image": ("camp.png", png_bytes, "image/png")},
            )
            assert fb_resp.status_code == 201, fb_resp.text
            assert fb_resp.json()["status"] == CaptureStatus.SAVED_AS_NOTE.value
            fb_cap_id = UUID(fb_resp.json()["captureId"])

            async with container.db.user_session(scope) as sess:
                fb_cap = await sess.get(CaptureRow, fb_cap_id)
                assert fb_cap is not None
                assert fb_cap.image_object_key is None
                assert fb_cap.keep_original_media is False

                fb_recs = (
                    await sess.scalars(select(RecordRow).where(RecordRow.capture_id == fb_cap_id))
                ).all()
                assert len(fb_recs) == 1
                assert fb_recs[0].kind == RecordKind.NOTE.value
                assert fb_recs[0].media_object_key is None
                assert fb_recs[0].card_meta_enc is None

            assert _list_blob_files(container, uid) == []
    finally:
        await db.dispose()


@pytest.mark.asyncio
async def test_silver_scoped_lifestyle_photo_with_gold_cross_person_purges_blob_and_downgrades_all_records(
    tmp_path: Path,
) -> None:
    """Silver-scoped (`routeMode='current'`) `lifestyle_photo` upload whose caption also mentions
    a `Tier.GOLD` friend (and an ambiguous homonym) downgrades ALL records to `RecordKind.NOTE`,
    sets `media_object_key=None`, mints zero `RecordKind.PHOTO` / `ticketMeta`, and deletes
    `capture.image_object_key` from storage.
    """
    gateway = _RecordingMultimodalGateway(
        parsed_shot=ScreenshotParseOutput(
            is_group_chat=False,
            bubbles=[],
            formatted_transcript="",
            image_kind="lifestyle_photo",
            visual_summary="合租客厅夜宵烧烤聚餐桌面照片",
            ocr_text="",
            detected_date="2026-11-12",
            detected_location="合租公寓客厅",
        ),
        use_fake_extract=False,
    )
    container, db, _ = await _build_container(tmp_path, gateway=gateway)
    try:
        uid, scope, token, dek = await _provision_user(container)
        app = _build_test_app(container)
        png_bytes = _make_png((145, 160, 180))

        async with httpx.AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            s_resp = await client.post(
                "/v1/persons",
                headers=_auth(token, idem="create-silver-zk-cross"),
                json={"nameCn": "室友赵凯", "roleTag": "合租室友", "tier": "silver"},
            )
            assert s_resp.status_code == 201
            zhaokai_id = UUID(s_resp.json()["id"])

            g_resp = await client.post(
                "/v1/persons",
                headers=_auth(token, idem="create-gold-lz-cross"),
                json={"nameCn": "老周", "roleTag": "大学挚友", "tier": "gold"},
            )
            assert g_resp.status_code == 201
            laozhou_id = UUID(g_resp.json()["id"])

            c1_resp = await client.post(
                "/v1/persons",
                headers=_auth(token, idem="create-gold-chen1"),
                json={"nameCn": "陈明", "aliases": ["老陈"], "roleTag": "球友", "tier": "gold"},
            )
            c2_resp = await client.post(
                "/v1/persons",
                headers=_auth(token, idem="create-gold-chen2"),
                json={"nameCn": "陈远", "aliases": ["老陈"], "roleTag": "老乡", "tier": "gold"},
            )
            assert c1_resp.status_code == 201 and c2_resp.status_code == 201

            gateway._facts = [
                ExtractedFactItem(
                    person_mention="室友赵凯",
                    person_id=zhaokai_id,
                    fact_type=FactType.EVENT,
                    polarity=Polarity.NEGATIVE,
                    source_speaker=SourceSpeaker.NARRATOR,
                    title="夜宵未收拾",
                    content="室友赵凯晚上吃烧烤没收拾餐桌",
                    confidence=0.93,
                ),
                ExtractedFactItem(
                    person_mention="老周",
                    person_id=laozhou_id,
                    fact_type=FactType.TABOO,
                    polarity=Polarity.NEGATIVE,
                    source_speaker=SourceSpeaker.NARRATOR,
                    title="老周忌夜宵油腻",
                    content="老周肠胃不适不能吃重油烧烤夜宵",
                    confidence=0.94,
                ),
                ExtractedFactItem(
                    person_mention="老陈",
                    person_id=None,
                    fact_type=FactType.NOTE,
                    polarity=Polarity.NEUTRAL,
                    source_speaker=SourceSpeaker.NARRATOR,
                    title="老陈路过提醒",
                    content="老陈路过客厅提醒早点休息",
                    confidence=0.82,
                ),
            ]

            resp = await client.post(
                "/v1/captures",
                headers=_auth(token, idem="silver-scoped-cross-gold-photo"),
                data={
                    "source": "image",
                    "routeMode": "current",
                    "activePersonId": str(zhaokai_id),
                    "text": "室友赵凯晚上吃烧烤没收拾餐桌，老周肠胃不适不能吃重油烧烤，老陈也提醒早点休息",
                    "keepOriginalMedia": "true",
                    "isEvidence": "true",
                    "sync": "true",
                },
                files={"image": ("cross_bbq.png", png_bytes, "image/png")},
            )
            assert resp.status_code == 201, resp.text
            cap_id = UUID(resp.json()["captureId"])

            async with container.db.user_session(scope) as sess:
                c_row = await sess.get(CaptureRow, cap_id)
                assert c_row is not None
                assert c_row.image_object_key is None
                assert c_row.keep_original_media is False

                recs = (
                    await sess.scalars(select(RecordRow).where(RecordRow.capture_id == cap_id))
                ).all()
                assert len(recs) >= 2
                for rec in recs:
                    assert rec.kind == RecordKind.NOTE.value
                    assert rec.media_object_key is None
                    if rec.card_meta_enc is not None:
                        cm = container.cipher.decrypt_json(
                            dek,
                            rec.card_meta_enc,
                            user_id=uid,
                            table="records",
                            column="card_meta_enc",
                            row_id=rec.id,
                        )
                        assert "ticketMeta" not in cm
                        assert "isEvidence" not in cm

            assert _list_blob_files(container, uid) == []
    finally:
        await db.dispose()


@pytest.mark.asyncio
async def test_gold_photo_pre_2000_iso_detected_date_preserves_true_year(
    tmp_path: Path,
) -> None:
    """Pre-2000 ISO dates (e.g. '1998-05-20') on vintage scanned Gold photos retain their true year."""
    gateway = _RecordingMultimodalGateway(
        parsed_shot=ScreenshotParseOutput(
            image_kind="lifestyle_photo",
            visual_summary="童年老院子槐树下合影扫描件",
            detected_date="1998-05-20",
            detected_location="青岛老城院子",
        ),
        use_fake_extract=True,
    )
    container, db, _ = await _build_container(tmp_path, gateway=gateway)
    try:
        uid, scope, token, dek = await _provision_user(container)
        app = _build_test_app(container)
        png_bytes = _make_png((190, 170, 140))

        async with httpx.AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            p_resp = await client.post(
                "/v1/persons",
                headers=_auth(token, idem="create-gold-vintage"),
                json={"nameCn": "发小阿泽", "roleTag": "童年发小", "tier": "gold"},
            )
            assert p_resp.status_code == 201
            aze_id = p_resp.json()["id"]

            cap_resp = await client.post(
                "/v1/captures",
                headers=_auth(token, idem="vintage-1998-photo"),
                data={
                    "source": "image",
                    "routeMode": "current",
                    "activePersonId": aze_id,
                    "text": "翻出和发小阿泽在老院子槐树下的老照片",
                    "keepOriginalMedia": "true",
                    "sync": "true",
                },
                files={"photo": ("vintage_1998.png", png_bytes, "image/png")},
            )
            assert cap_resp.status_code == 201, cap_resp.text
            mat_id = UUID(cap_resp.json()["splits"][0]["materialId"])

            async with container.db.user_session(scope) as sess:
                rec = await sess.get(RecordRow, mat_id)
                assert rec is not None and rec.card_meta_enc is not None
                cm = container.cipher.decrypt_json(
                    dek,
                    rec.card_meta_enc,
                    user_id=uid,
                    table="records",
                    column="card_meta_enc",
                    row_id=rec.id,
                )
            assert cm["ticketMeta"]["year"] == "1998"
            assert cm["ticketMeta"]["month"] == "05"
            assert cm["ticketMeta"]["day"] == "20"
    finally:
        await db.dispose()
