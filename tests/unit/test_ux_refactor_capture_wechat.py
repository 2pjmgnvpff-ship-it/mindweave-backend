"""Comprehensive unit & pipeline tests for UX Refactor Wave (`be-capture-wechat`):
- UX-P0-01: Zero active-person pollution in `RouteMode.GLOBAL` + multi-person hangout split
- UX-P0-03: User-edited composer transcript prioritized over server ASR
- UX-P0-04: WeChat multi-select timestamp headers, `我:` self-speaker filter & binary PNG/WebP safety
- UX-P0-05: Silver Shield documentary evidence (`isEvidence`, `evidenceSha256`, EXIF strip)
- UX-P0-06: Horvitz 3-band confidence gate & unnamed-note non-Silver disambiguation
- UX-P1-01 & UX-P2-01: Zero leaked QA strings in seed bundle, 3-bullet Cupid synthesis & Global Cupid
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
from sqlalchemy import Table, event
from sqlalchemy.dialects.postgresql import ARRAY as PG_ARRAY
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.ext.compiler import compiles

from mindweave.ai.adapters.fake import FakeAdapter
from mindweave.ai.gateway import ModelGateway
from mindweave.ai.schemas.contracts import CompanionChatInput, ContextFactItem
from mindweave.core.clock import ManualClock
from mindweave.core.config import Settings
from mindweave.core.crypto import EnvelopeCipher, EnvKekProvider
from mindweave.core.db import Base
from mindweave.core.dependencies import AppContainer
from mindweave.core.errors import register_exception_handlers
from mindweave.core.idempotency import IdempotencyService
from mindweave.core.ids import new_id
from mindweave.core.orm import (
    AiCallRow,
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
from mindweave.core.security import TokenService
from mindweave.core.storage import LocalEncryptedBlobStore
from mindweave.modules.capture.api.router import router as capture_router
from mindweave.modules.capture.domain import (
    GateConfig,
    GateInput,
    HorvitzBand,
    build_documentary_evidence_card_meta,
    build_photo_ticket_metadata,
    classify_horvitz_band,
    decide_gate,
    decide_horvitz_gate,
    derive_monogram,
    extract_chat_card_messages,
)
from mindweave.modules.memory.api.router import router as memory_router
from mindweave.modules.people.api.router import router as people_router
from mindweave.modules.safety.application.service import SafetyService
from mindweave.shared.enums import FactStatus, FactType, PendingReason, PersonState, Tier
from mindweave.shared.events import EventBus
from mindweave.shared.scopes import UserScope

REPO_ROOT = Path(__file__).resolve().parents[2]
CORPUS_PATH = REPO_ROOT / "tests" / "fixtures" / "raw_inbox_youth_corpus.json"
SEED_BUNDLE_PATH = (
    REPO_ROOT / "src" / "mindweave" / "webapp" / "assets" / "v16" / "seed_bundle.json"
)
VALID_WEBM_BYTES = b"\x1a\x45\xdf\xa3\x9f\x42\x86\x81mindweave-voice-clip"


@compiles(JSONB, "sqlite")
def _compile_jsonb_sqlite(_type: Any, _compiler: Any, **_kw: Any) -> str:
    return "JSON"


@compiles(SQLA_ARRAY, "sqlite")
@compiles(PG_ARRAY, "sqlite")
def _compile_array_sqlite(_type: Any, _compiler: Any, **_kw: Any) -> str:
    return "JSON"


sqlite3.register_adapter(
    list,
    lambda val: json.dumps([str(v) if isinstance(v, UUID) else v for v in val]),
)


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


_SQLITE_TABLES: tuple[Table, ...] = (
    UserRow.__table__,  # type: ignore[assignment]
    AuthIdentityRow.__table__,
    EmailOtpChallengeRow.__table__,
    RefreshTokenRow.__table__,
    BackgroundJobRow.__table__,
    AuditLogRow.__table__,
    AiCallRow.__table__,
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


class _SqliteDbManager:
    def __init__(self) -> None:
        self._engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        self._factory = async_sessionmaker(self._engine, expire_on_commit=False, autoflush=False)

    async def init_schema(self) -> None:
        async with self._engine.begin() as conn:
            await conn.run_sync(
                lambda sync_conn: Base.metadata.create_all(sync_conn, tables=list(_SQLITE_TABLES))
            )

    async def dispose(self) -> None:
        await self._engine.dispose()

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


async def _build_real_fake_stack(
    tmp_path: Path,
) -> tuple[FastAPI, AppContainer, _SqliteDbManager, str, UserScope]:
    settings = Settings(
        _env_file=None,
        environment="test",
        ai_primary_provider="fake",
        ai_fallback_provider="none",
        blob_storage_dir=tmp_path / "blobs",
    )
    clock = ManualClock(datetime(2026, 11, 20, 10, 30, 0, tzinfo=UTC))
    db = _SqliteDbManager()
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
    gateway = ModelGateway(settings, clock=clock, adapters={"fake": FakeAdapter()})
    safety = SafetyService(gateway, timeout_seconds=settings.safety_timeout_seconds)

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
    container.extras["safety"] = safety

    uid = new_id()
    scope = UserScope(user_id=uid)
    wrapped_dek, kek_id = cipher.generate_wrapped_dek(uid)
    now = clock.now()
    async with db.system_session() as sess:
        sess.add(UserRow(id=uid, status="active", created_at=now, updated_at=now))
        await sess.flush()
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
        sess.add(UserPreferenceRow(user_id=uid, timezone="Asia/Shanghai", updated_at=now))

    token, _ = tokens.create_access_token(uid, now=now)

    app = FastAPI()
    app.state.container = container
    register_exception_handlers(app)
    app.include_router(people_router, prefix="/v1")
    app.include_router(capture_router, prefix="/v1")
    app.include_router(memory_router, prefix="/v1")
    return app, container, db, token, scope


def _auth(token: str, idem: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}", "Idempotency-Key": idem}


def _make_png_with_exif_and_noise() -> bytes:
    img = Image.new("RGB", (72, 72), color=(48, 86, 128))
    # Vary pixel data so zlib IDAT stream exercises binary byte distribution
    for x in range(72):
        for y in range(72):
            img.putpixel((x, y), ((x * 37) % 256, (y * 53) % 256, ((x + y) * 19) % 256))
    exif = Image.Exif()
    exif[0x010F] = "Apple"
    exif[0x0110] = "iPhone 16 Pro"
    exif[0x0131] = "GPS-Sensitive-Receipt-Origin"
    buf = io.BytesIO()
    img.save(buf, format="PNG", exif=exif.tobytes())
    return buf.getvalue()


def _make_webp_bytes() -> bytes:
    img = Image.new("RGB", (48, 48), color=(120, 150, 90))
    buf = io.BytesIO()
    img.save(buf, format="WEBP", quality=85)
    return buf.getvalue()


# ============================================================================
# 1. UX-P0-04: Pure WeChat Multi-Select Timestamp Header & Dialogue Parser
# ============================================================================


def test_ux_p0_04_wechat_multiselect_timestamp_headers_never_split_clock_colons() -> None:
    raw_multiselect = (
        "满子 11-15 23:47:12\n"
        "最近迷上云贵酸汤火锅了，周五下班一起去炫！\n"
        "卫生间漏水刚修好，终于松口气\n\n"
        "我 11-15 23:48:05\n"
        "冲冲冲，我周五下午提前订位\n\n"
        "[23:49] 满子\n"
        "那就静安寺那家见，18:30 到门口集合\n"
        "[19:05] 老周: 从今天起戒碳水戒夜宵"
    )
    msgs = extract_chat_card_messages(raw_multiselect, default_target_label="满子")
    assert len(msgs) == 5

    # Bubble 1 & 2: burst under `满子 11-15 23:47:12` — NEVER split `23:47:12` on `:`!
    assert msgs[0]["from"] == "满子"
    assert msgs[0]["sender"] == "them"
    assert msgs[0]["is_target"] is True
    assert msgs[0]["time"] == "11-15 23:47:12"
    assert msgs[0]["text"] == "最近迷上云贵酸汤火锅了，周五下班一起去炫！"

    assert msgs[1]["from"] == "满子"
    assert msgs[1]["time"] == "11-15 23:47:12"
    assert "卫生间漏水" in msgs[1]["text"]

    # Bubble 3: `我 11-15 23:48:05`
    assert msgs[2]["from"] == "我"
    assert msgs[2]["sender"] == "me"
    assert msgs[2]["is_target"] is False
    assert msgs[2]["time"] == "11-15 23:48:05"
    assert "提前订位" in msgs[2]["text"]

    # Bubble 4: `[23:49] 满子` + body containing `18:30` clock colon (must NOT split `18:30`!)
    assert msgs[3]["from"] == "满子"
    assert msgs[3]["time"] == "23:49"
    assert "18:30" in msgs[3]["text"]

    # Bubble 5: `[19:05] 老周: ...`
    assert msgs[4]["from"] == "老周"
    assert msgs[4]["time"] == "19:05"
    assert msgs[4]["text"] == "从今天起戒碳水戒夜宵"


# ============================================================================
# 2. UX-P0-01: Global Auto-Route Zero Active-Person Pollution
# ============================================================================


@pytest.mark.asyncio
async def test_ux_p0_01_global_mode_never_pollutes_active_person_across_hangout_new_and_unnamed(
    tmp_path: Path,
) -> None:
    app, _container, db, token, _scope = await _build_real_fake_stack(tmp_path)
    try:
        async with httpx.AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            people_ids: dict[str, str] = {}
            for idx, (name, tier) in enumerate(
                (
                    ("满子", "gold"),
                    ("老周", "gold"),
                    ("大壮", "gold"),
                    ("阿宁", "gold"),
                    ("室友赵凯", "silver"),
                )
            ):
                resp = await client.post(
                    "/v1/persons",
                    headers=_auth(token, f"seed-person-{idx}"),
                    json={"nameCn": name, "tier": tier},
                )
                assert resp.status_code == 201
                people_ids[name] = resp.json()["id"]

            manzi_id = people_ids["满子"]

            # Case A: Shared 3-friend hangout while viewing 满子 -> ONLY 老周, 大壮, 阿宁 (0 on 满子!)
            r_hotpot = await client.post(
                "/v1/captures?sync=true",
                headers=_auth(token, "global-hotpot-1"),
                json={
                    "source": "text",
                    "routeMode": "global",
                    "activePersonId": manzi_id,
                    "text": "今晚和老周、大壮、阿宁吃火锅",
                },
            )
            assert r_hotpot.status_code == 201, r_hotpot.text
            hotpot_splits = {s["personName"] for s in r_hotpot.json()["splits"]}
            assert hotpot_splits == {"老周", "大壮", "阿宁"}
            assert "满子" not in hotpot_splits
            assert r_hotpot.json()["pendingCount"] == 0

            # Case B: Single cross-friend narrative in `source="chat"` while viewing 满子 -> ONLY 老周
            r_laozhou = await client.post(
                "/v1/captures?sync=true",
                headers=_auth(token, "global-laozhou-chat"),
                json={
                    "source": "chat",
                    "routeMode": "global",
                    "activePersonId": manzi_id,
                    "text": "老周刚微信跟我说他体检转氨酶高最近戒酒三个月",
                },
            )
            assert r_laozhou.status_code == 201, r_laozhou.text
            assert [s["personName"] for s in r_laozhou.json()["splits"]] == ["老周"]

            # Case C: Brand-new person mentioned while viewing 满子 -> creates provisional 陈烁, 0 on 满子
            r_new = await client.post(
                "/v1/captures?sync=true",
                headers=_auth(token, "global-new-chenshuo"),
                json={
                    "source": "text",
                    "routeMode": "global",
                    "activePersonId": manzi_id,
                    "text": "新认识的设计师陈烁对花生过敏，平时只喝冰美式",
                },
            )
            assert r_new.status_code == 201, r_new.text
            assert [s["personName"] for s in r_new.json()["splits"]] == ["陈烁"]
            assert r_new.json()["splits"][0]["isNewPerson"] is True

            # Case D: Unnamed global note while viewing 满子 -> disambiguation Inbox (0 on 满子, 0 Silver veil!)
            r_unnamed = await client.post(
                "/v1/captures?sync=true",
                headers=_auth(token, "global-unnamed-tea"),
                json={
                    "source": "text",
                    "routeMode": "global",
                    "activePersonId": manzi_id,
                    "text": "刚才吃饭听说最近在戒咖啡改喝玄米茶了",
                },
            )
            assert r_unnamed.status_code == 201, r_unnamed.text
            assert r_unnamed.json()["splits"] == []
            assert r_unnamed.json()["pendingCount"] == 1

            # Confirm 满子 STILL has ZERO phantom materials or facts from Cases A–D!
            manzi_mats = (
                await client.get(
                    f"/v1/persons/{manzi_id}/materials",
                    headers={"Authorization": f"Bearer {token}"},
                )
            ).json()["items"]
            assert manzi_mats == []

            # Confirm unnamed disambiguation candidates exclude Silver Shield `室友赵凯`!
            inbox_items = (
                await client.get(
                    "/v1/inbox?status=open", headers={"Authorization": f"Bearer {token}"}
                )
            ).json()["items"]
            unnamed_ticket = next(
                it for it in inbox_items if it["id"] == r_unnamed.json()["inboxItemIds"][0]
            )
            cand_ids = {c["personId"] for c in unnamed_ticket["candidatePersons"]}
            assert people_ids["室友赵凯"] not in cand_ids
    finally:
        await db.dispose()


# ============================================================================
# 3. UX-P0-03 & UX-P0-04: User-Edited Voice Transcript + WeChat `我:` & Binary PNG
# ============================================================================


@pytest.mark.asyncio
async def test_ux_p0_03_and_04_user_edited_voice_wechat_self_filter_and_binary_png_safety(
    tmp_path: Path,
) -> None:
    app, _container, db, token, _scope = await _build_real_fake_stack(tmp_path)
    try:
        async with httpx.AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            manzi_id = (
                await client.post(
                    "/v1/persons",
                    headers=_auth(token, "seed-manzi-voice"),
                    json={"nameCn": "满子", "tier": "gold"},
                )
            ).json()["id"]

            # 1. UX-P0-03 & Part II #12: Explicit userEditedTranscript=true preserves hand-edited text,
            # while omitted/false userEditedTranscript always runs cloud ASR even when draft text is present.
            edited_text = "满子最近超爱喝桂花乌龙，每次必点三分糖。"
            r_voice = await client.post(
                "/v1/captures?sync=true",
                headers=_auth(token, "voice-user-edited-1"),
                data={
                    "source": "voice",
                    "routeMode": "global",
                    "text": edited_text,
                    "userEditedTranscript": "true",
                },
                files={"audio": ("clip.webm", VALID_WEBM_BYTES, "audio/webm")},
            )
            assert r_voice.status_code == 201, r_voice.text
            assert r_voice.json()["transcript"] == edited_text
            assert [s["personId"] for s in r_voice.json()["splits"]] == [manzi_id]

            r_voice_cloud = await client.post(
                "/v1/captures?sync=true",
                headers=_auth(token, "voice-unedited-cloud-1"),
                data={
                    "source": "voice",
                    "routeMode": "global",
                    "text": "残留草稿占位文本",
                    "userEditedTranscript": "false",
                },
                files={"audio": ("clip.webm", VALID_WEBM_BYTES, "audio/webm")},
            )
            assert r_voice_cloud.status_code == 201, r_voice_cloud.text
            assert r_voice_cloud.json()["transcript"] != "残留草稿占位文本"

            # 2. UX-P0-04: WeChat `source="chat"` with `我: 我严重海鲜过敏` MUST NOT attribute allergy to 满子!
            chat_paste = (
                "满子 11-15 23:47:12\n"
                "周末去吃日料吗\n\n"
                "我 11-15 23:48:05\n"
                "我严重海鲜过敏不能吃刺身，我周五下午提前订位改吃寿喜烧吧"
            )
            r_chat = await client.post(
                "/v1/captures?sync=true",
                headers=_auth(token, "wechat-self-filter-1"),
                json={
                    "source": "chat",
                    "routeMode": "current",
                    "activePersonId": manzi_id,
                    "text": chat_paste,
                },
            )
            assert r_chat.status_code == 201, r_chat.text
            chat_mat_id = r_chat.json()["splits"][0]["materialId"]
            chat_mat = (
                await client.get(
                    f"/v1/materials/{chat_mat_id}",
                    headers={"Authorization": f"Bearer {token}"},
                )
            ).json()
            assert len(chat_mat["cardMeta"]["messages"]) == 2
            assert chat_mat["cardMeta"]["messages"][0]["time"] == "11-15 23:47:12"

            manzi_confirmed = (
                await client.get(
                    f"/v1/persons/{manzi_id}/facts?status=confirmed",
                    headers={"Authorization": f"Bearer {token}"},
                )
            ).json()["items"]
            manzi_pending = (
                await client.get(
                    f"/v1/persons/{manzi_id}/facts?status=pending",
                    headers={"Authorization": f"Bearer {token}"},
                )
            ).json()["items"]
            all_fact_texts = [f["content"] for f in [*manzi_confirmed, *manzi_pending]]
            assert not any("海鲜过敏" in t for t in all_fact_texts)
            assert any("提前订位" in t for t in all_fact_texts)

            # 3. UX-P0-04: Real binary PNG & WebP screenshot uploads return 201 (ZERO HTTP 500!)
            for idx, (ext, mime, blob) in enumerate(
                [
                    ("png", "image/png", _make_png_with_exif_and_noise()),
                    ("webp", "image/webp", _make_webp_bytes()),
                ]
            ):
                r_img = await client.post(
                    "/v1/captures?sync=true",
                    headers=_auth(token, f"bin-shot-{idx}"),
                    data={"source": "image", "routeMode": "current", "activePersonId": manzi_id},
                    files={"image": (f"shot.{ext}", blob, mime)},
                )
                assert r_img.status_code == 201, r_img.text
                assert r_img.json()["status"] == "completed"
                assert "\x00" not in r_img.json()["transcript"]
    finally:
        await db.dispose()


# ============================================================================
# 4. UX-P0-05: Silver Shield Documentary Evidence (SHA-256 + EXIF GPS Strip)
# ============================================================================


@pytest.mark.asyncio
async def test_ux_p0_05_silver_shield_retains_encrypted_documentary_evidence_with_sha256_and_exif_strip(
    tmp_path: Path,
) -> None:
    # Emotional photo tickets remain strictly forbidden on Silver Shield
    assert (
        build_photo_ticket_metadata(
            tier=Tier.SILVER,
            captured_at="2026-11-20",
            location="合租客厅",
            paired_back_text="不该生成情绪相片票根",
        )
        is None
    )

    raw_png = _make_png_with_exif_and_noise()
    expected_sha256 = hashlib.sha256(raw_png).hexdigest()
    ev_unit = build_documentary_evidence_card_meta(
        raw_png,
        ingested_at=datetime(2026, 11, 20, 10, 30, tzinfo=UTC),
        evidence_kind="transfer_receipt",
    )
    assert ev_unit.evidence_sha256 == expected_sha256
    assert ev_unit.to_card_meta_dict()["isEvidence"] is True

    app, _container, db, token, _scope = await _build_real_fake_stack(tmp_path)
    try:
        async with httpx.AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            zk_id = (
                await client.post(
                    "/v1/persons",
                    headers=_auth(token, "seed-zhaokai"),
                    json={"nameCn": "室友赵凯", "tier": "silver"},
                )
            ).json()["id"]

            # 1. Default non-evidence ephemeral screenshot on Silver -> media NOT retained (404)
            r_ephemeral = await client.post(
                "/v1/captures?sync=true",
                headers=_auth(token, "silver-ephemeral-1"),
                data={"source": "image", "routeMode": "current", "activePersonId": zk_id},
                files={"image": ("chat.png", raw_png, "image/png")},
            )
            assert r_ephemeral.status_code == 201, r_ephemeral.text
            eph_mid = r_ephemeral.json()["splits"][0]["materialId"]
            assert (
                await client.get(
                    f"/v1/materials/{eph_mid}/media",
                    headers={"Authorization": f"Bearer {token}"},
                )
            ).status_code == 404

            # 2. Documentary evidence upload (`isEvidence=true`, `evidenceKind=transfer_receipt`)
            r_ev = await client.post(
                "/v1/captures?sync=true",
                headers=_auth(token, "silver-doc-evidence-1"),
                data={
                    "source": "image",
                    "routeMode": "current",
                    "activePersonId": zk_id,
                    "isEvidence": "true",
                    "recordKind": "evidence",
                    "evidenceKind": "transfer_receipt",
                    "keepOriginalMedia": "true",
                    "text": "微信转账借出 ¥1,800 电子回单留证",
                },
                files={"image": ("receipt_1800.png", raw_png, "image/png")},
            )
            assert r_ev.status_code == 201, r_ev.text
            ev_mid = r_ev.json()["splits"][0]["materialId"]

            mat_dto = (
                await client.get(
                    f"/v1/materials/{ev_mid}",
                    headers={"Authorization": f"Bearer {token}"},
                )
            ).json()
            assert mat_dto["kind"] in ("note", "chat")  # NEVER emotional `photo` ticket!
            assert mat_dto["hasMedia"] is True
            cm = mat_dto["cardMeta"]
            assert cm["isEvidence"] is True
            assert cm["recordKind"] == "evidence"
            assert cm["evidenceKind"] == "transfer_receipt"
            assert cm["evidenceSha256"] == expected_sha256
            assert cm["evidenceIngestedAt"].startswith("2026-11-20T10:30:00")

            # Stream decrypted receipt image & verify EXIF GPS tags were 100% stripped!
            media_resp = await client.get(
                f"/v1/materials/{ev_mid}/media",
                headers={"Authorization": f"Bearer {token}"},
            )
            assert media_resp.status_code == 200
            with Image.open(io.BytesIO(media_resp.content)) as clean_im:
                assert len(clean_im.getexif()) == 0
    finally:
        await db.dispose()


# ============================================================================
# 5. UX-P0-06: Horvitz 3-Band Confidence Gate
# ============================================================================


def test_ux_p0_06_horvitz_three_band_confidence_classification() -> None:
    cfg = GateConfig(confidence_threshold=0.80, auto_commit_threshold=0.85)

    # Band 1: >= 0.85 unambiguous -> AUTO_COMMIT (0 inbox chore, no review badge needed)
    b1 = decide_gate(GateInput(fact_type=FactType.TABOO, confidence=0.92), cfg)
    assert b1.status is FactStatus.CONFIRMED
    assert b1.horvitz_band is HorvitzBand.AUTO_COMMIT
    assert b1.inline_review_hint is False

    # Band 2: [0.80, 0.85) unambiguous -> SILENT_ANNOTATE (0 inbox chore, inline hint=True)
    b2 = decide_gate(GateInput(fact_type=FactType.PREFERENCE, confidence=0.82), cfg)
    assert b2.status is FactStatus.CONFIRMED
    assert b2.horvitz_band is HorvitzBand.SILENT_ANNOTATE
    assert b2.inline_review_hint is True
    assert classify_horvitz_band(GateInput(confidence=0.83), cfg) is HorvitzBand.SILENT_ANNOTATE

    # Band 3: < 0.80 or provisional / ambiguous -> DEFER_TO_INBOX
    b3_low = decide_gate(GateInput(fact_type=FactType.NOTE, confidence=0.72), cfg)
    assert b3_low.status is FactStatus.PENDING
    assert b3_low.horvitz_band is HorvitzBand.DEFER_TO_INBOX
    assert b3_low.pending_reason is PendingReason.LOW_CONFIDENCE

    b3_prov = decide_gate(
        GateInput(person_state=PersonState.PROVISIONAL, confidence=0.96),
        cfg,
    )
    assert b3_prov.horvitz_band is HorvitzBand.DEFER_TO_INBOX
    assert b3_prov.pending_reason is PendingReason.NEW_PERSON

    # Opt-in Horvitz date gate auto-commits >= 0.85 unambiguous dates while deferring < 0.85
    hd_high = decide_horvitz_gate(GateInput(fact_type=FactType.DATE, confidence=0.93))
    assert hd_high.is_confirmed and hd_high.horvitz_band is HorvitzBand.AUTO_COMMIT
    hd_mid = decide_horvitz_gate(GateInput(fact_type=FactType.DATE, confidence=0.82))
    assert hd_mid.is_pending and hd_mid.pending_reason is PendingReason.DATE_OR_PROMISE


# ============================================================================
# 6. UX-P1-01 & UX-P2-01: Zero Leaked QA Strings + 3-Bullet & Global Cupid
# ============================================================================


def test_ux_p1_01_and_p2_01_zero_qa_leaks_monograms_three_bullet_and_global_cupid() -> None:
    assert derive_monogram("室友赵凯") == "赵"
    assert derive_monogram("阿K") == "K"
    assert derive_monogram("阿哲") == "哲"

    banned_qa_leaks = ("去备忘化", "无主图态", "极简碎念压测", "边缘压测", "不必强行编造深交总结")
    for path in (CORPUS_PATH, SEED_BUNDLE_PATH):
        raw_json = path.read_text(encoding="utf-8")
        for leaked in banned_qa_leaks:
            assert leaked not in raw_json, f"Leaked QA string {leaked!r} found in {path.name}"

    fake = FakeAdapter()

    # 1. Single-person sparse profile with legacy prompt-leak string & trailing period -> ZERO `。。` or leak!
    ak_out = fake._handle_companion_reply(
        {
            "payload": CompanionChatInput(
                person_id=new_id(),
                person_name="阿K",
                tier=Tier.GOLD,
                traits=[
                    "人物备注：刚记下1条打球记录，保持自然舒服的节奏就好，不必强行编造深交总结。"
                ],
                user_message="下次约阿K打羽毛球怎么随口开场？",
            ).model_dump(mode="json")
        }
    )
    assert "。。" not in ak_out.reply_text
    assert "不必强行编造深交总结" not in ak_out.reply_text
    assert "🎯 速览：" not in ak_out.reply_text
    assert "💡 建议：" not in ak_out.reply_text
    assert "📌 依据：" not in ak_out.reply_text
    assert ak_out.reply_text.strip()
    assert any("阿K" in s for s in ak_out.actionable_suggestions)

    # 2. Global Cross-Friend Cupid (`全局友圈`): answers allergy/drinking & debt/moving queries!
    rec_aning = new_id()
    rec_laozhou = new_id()
    rec_zhaokai = new_id()
    rec_dazhuang = new_id()
    global_facts = [
        ContextFactItem(
            record_id=rec_aning,
            fact_id=new_id(),
            fact_type=FactType.TABOO,
            content="【阿宁】芒果轻微过敏，吃芒果嘴唇发痒",
        ),
        ContextFactItem(
            record_id=rec_laozhou,
            fact_id=new_id(),
            fact_type=FactType.TABOO,
            content="【老周】体检转氨酶偏高，医生嘱咐戒酒三个月一滴酒没碰",
        ),
        ContextFactItem(
            record_id=rec_zhaokai,
            fact_id=new_id(),
            fact_type=FactType.EVENT,
            content="【室友赵凯】微信转账借出 ¥1,800，月底确定不续租退租清算",
        ),
        ContextFactItem(
            record_id=rec_dazhuang,
            fact_id=new_id(),
            fact_type=FactType.DATE,
            content="【大壮】12月14日搬家去浦东张江",
        ),
    ]

    g1 = fake._handle_companion_reply(
        {
            "payload": CompanionChatInput(
                person_id=new_id(),
                person_name="全局友圈",
                tier=Tier.GOLD,
                role_tag="global",
                confirmed_facts=global_facts,
                user_message="谁对芒果过敏来着？周末想约不喝酒的朋友吃清淡点叫谁合适？",
            ).model_dump(mode="json")
        }
    )
    assert "阿宁" in g1.reply_text and "芒果" in g1.reply_text
    assert "老周" in g1.reply_text and "戒酒" in g1.reply_text
    assert rec_aning in g1.cited_record_ids
    assert rec_laozhou in g1.cited_record_ids
    assert "🎯 速览：" not in g1.reply_text

    g2 = fake._handle_companion_reply(
        {
            "payload": CompanionChatInput(
                person_id=new_id(),
                person_name="全局友圈",
                tier=Tier.GOLD,
                role_tag="global",
                confirmed_facts=global_facts,
                user_message="这个月谁要退租搬家或者还我1800块钱来着？",
            ).model_dump(mode="json")
        }
    )
    assert "室友赵凯" in g2.reply_text and "1,800" in g2.reply_text
    assert "大壮" in g2.reply_text
    assert rec_zhaokai in g2.cited_record_ids
    assert rec_dazhuang in g2.cited_record_ids
