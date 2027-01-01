"""TDD Remediation Suite for Track 2 (`fix-capture-journal`):
- Part II #19: Preserve warm spoken/written story in `RecordRow.body_enc` (zero semicolon memo mutilation / `。；`).
- Part II #3 & #14: Block descriptive non-person phrases (`复古胶片相机的主人`), stop `PROVISIONAL`
  `/v1/bootstrap` schizophrenic dual-write, preserve multi-person co-actors (`陈默`), and support
  Inbox `displayName` rename & `targetPersonId` merge.
- Part II #10: Fast lightweight `POST /v1/captures/transcribe` (`0` DB writes, active non-Silver hotwords).
- Part II #12 & #17: Fix `is_user_edited` cloud-ASR skip bug + deterministic `normalize_to_simplified_zh`.
- Part II #16 & #18: Stop bogus tomorrow `09:00` reminder on dateless `PROMISE`; create reminders for
  future-dated `EVENT` and `WISH`.
- Part II #20: Expose `audioDurationMs` & `createdAt` on `/v1/bootstrap` `BootstrapMaterialPreviewDTO`.
- Part II #11: Thread/async-safe bounded short-TTL in-memory decrypted media cache eliminating `25x HTTP 206`
  full-S3-fetch & full-decrypt storm + `Cache-Control: private, max-age=60` + explicit invalidation.
- Part II #28: Replace `"手帐人物"` with `"朋友"` and scrub double-colon `"如：标题：正文；..."` in `living_pages.py`.
"""

from __future__ import annotations

import io
import json
import sqlite3
import wave
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import UUID

import httpx
import pytest
from fastapi import FastAPI
from httpx import ASGITransport
from sqlalchemy import ARRAY as SQLA_ARRAY
from sqlalchemy import Table, event, func, select
from sqlalchemy.dialects.postgresql import ARRAY as PG_ARRAY
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.ext.compiler import compiles

from mindweave.ai.schemas.contracts import (
    ExtractedFactItem,
    ExtractedPersonCandidate,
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
from mindweave.core.errors import register_exception_handlers
from mindweave.core.idempotency import IdempotencyService
from mindweave.core.ids import new_id
from mindweave.core.orm import (
    AuditLogRow,
    AuthIdentityRow,
    BackgroundJobRow,
    CaptureRow,
    ConsentRow,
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
from mindweave.modules.capture.domain import routing as capture_routing
from mindweave.modules.capture.domain import voice_fusion
from mindweave.modules.memory.api.router import router as memory_router
from mindweave.modules.memory.domain.living_pages import synthesize_deterministic_person_page
from mindweave.modules.memory.domain.peer_representation import RawEpisodeBullet
from mindweave.modules.memory.infra.reminders_helper import upsert_reminder_for_fact
from mindweave.modules.people.api.router import router as people_router
from mindweave.modules.people.application.entity_resolver import EntityResolver
from mindweave.shared.enums import (
    ConsentKind,
    CreatedBy,
    FactStatus,
    FactType,
    Polarity,
    ReminderStatus,
    RouteMode,
    SourceSpeaker,
    Tier,
    TimeStatus,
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
    Base.metadata.tables["chat_threads"],
    Base.metadata.tables["chat_messages"],
    Base.metadata.tables["chat_citations"],
    Base.metadata.tables["social_circles"],
    Base.metadata.tables["proactive_sparks"],
    Base.metadata.tables["export_jobs"],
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


def _make_wav_bytes(*, duration_s: float = 2.4, sample_rate: int = 16000) -> bytes:
    buf = io.BytesIO()
    n_frames = max(1, int(sample_rate * duration_s))
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(b"\x10\x00" * n_frames)
    return buf.getvalue()


class _ProgrammableGateway:
    def __init__(self) -> None:
        self.raw_asr_text = ""
        self.corrected_asr_text = ""
        self.asr_duration_ms: int | None = 2400
        self.transcribe_inputs: list[TranscribeInput] = []
        self.extract_inputs: list[ExtractRecordInput] = []
        self.extract_fn: Callable[[ExtractRecordInput], ExtractRecordOutput] = lambda _inp: (
            ExtractRecordOutput(facts=[])
        )

    async def transcribe(
        self,
        *,
        scope: UserScope,
        payload: TranscribeInput,
        session: Any = None,
    ) -> TranscribeOutput:
        del scope, session
        self.transcribe_inputs.append(payload)
        return TranscribeOutput(
            raw_transcript=self.raw_asr_text or self.corrected_asr_text,
            corrected_transcript=self.corrected_asr_text or self.raw_asr_text,
            duration_ms=self.asr_duration_ms,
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
        self.extract_inputs.append(payload)
        return self.extract_fn(payload), "1.1.0", "gemini-3-flash-preview"


async def _build_harness(
    tmp_path: Path,
    *,
    now: datetime | None = None,
) -> tuple[FastAPI, AppContainer, _SqliteDatabaseManager, _ProgrammableGateway, ManualClock]:
    base_now = now or datetime(2027, 1, 1, 2, 0, 0, tzinfo=UTC)  # 2027-01-01 10:00 Asia/Shanghai
    clock = ManualClock(base_now)
    settings = Settings(
        _env_file=None,
        environment="test",
        blob_storage_dir=tmp_path / "blobs",
        jwt_secret="remediation-track2-secret-key-32bytes!",
        kek_hex="ab" * 32,
    )
    db = _SqliteDatabaseManager()
    await db.init_schema()
    kek = EnvKekProvider(kek_hex=settings.kek_hex, kek_id=settings.kek_id)
    cipher = EnvelopeCipher(kek)
    tokens = TokenService(
        secret=settings.jwt_secret,
        issuer=settings.jwt_issuer,
        access_ttl_seconds=3600,
        reauth_ttl_seconds=300,
    )
    storage = LocalEncryptedBlobStore(settings.blob_storage_dir, cipher)
    gateway = _ProgrammableGateway()
    container = AppContainer(
        settings=settings,
        db=db,  # type: ignore[arg-type]
        clock=clock,
        cipher=cipher,
        tokens=tokens,
        storage=storage,
        idempotency=IdempotencyService(clock, cipher=cipher),
        rate_limiter=TokenBucketRateLimiter(),
        quotas=QuotaService(clock, daily_chat_quota=100, daily_voice_minutes_quota=120),
        events=EventBus(),
        extras={"gateway": gateway},
    )
    app = FastAPI()
    app.state.container = container
    register_exception_handlers(app)
    app.include_router(bootstrap_router, prefix="/v1")
    app.include_router(people_router, prefix="/v1")
    app.include_router(capture_router, prefix="/v1")
    app.include_router(memory_router, prefix="/v1")
    return app, container, db, gateway, clock


async def _provision_user(
    container: AppContainer,
    *,
    email: str = "track2@mindweave.test",
) -> tuple[UUID, UserScope, str, bytes]:
    uid = new_id()
    now = container.clock.now()
    wrapped_dek, kek_id = container.cipher.generate_wrapped_dek(uid)
    dek = container.cipher.load_dek(user_id=uid, wrapped_dek=wrapped_dek, kek_id=kek_id)
    lookup_hash = hash_contact_lookup(email, secret=container.settings.jwt_secret)
    ident_id = new_id()
    async with container.db.system_session() as sess:
        sess.add(UserRow(id=uid, status="active", created_at=now, updated_at=now))
        await sess.flush()
        sess.add(
            AuthIdentityRow(
                id=ident_id,
                user_id=uid,
                provider="email",
                subject_hmac=lookup_hash,
                contact_enc=container.cipher.encrypt_str(
                    dek,
                    email,
                    user_id=uid,
                    table="auth_identities",
                    column="contact_enc",
                    row_id=ident_id,
                ),
                created_at=now,
                last_login_at=now,
            )
        )
        sess.add(UserKeyRow(user_id=uid, wrapped_dek=wrapped_dek, kek_id=kek_id, created_at=now))
        for kind in (
            ConsentKind.PRIVACY_POLICY,
            ConsentKind.SENSITIVE_PERSONAL_INFO,
            ConsentKind.AI_PROCESSING,
        ):
            sess.add(
                ConsentRow(
                    id=new_id(),
                    user_id=uid,
                    consent_kind=kind.value,
                    policy_version="2026.12",
                    granted=True,
                    granted_at=now,
                )
            )
        sess.add(UserPreferenceRow(user_id=uid, updated_at=now))
    token, _ = container.tokens.create_access_token(uid, now=now)
    return uid, UserScope(uid), token, dek


def _auth(token: str, idem: str | None = None) -> dict[str, str]:
    headers = {"Authorization": f"Bearer {token}"}
    if idem is not None:
        headers["Idempotency-Key"] = idem
    return headers


# ============================================================================
# 1. Part II #19 — Preserve Warm Spoken Story in `RecordRow.body_enc`
# ============================================================================


@pytest.mark.asyncio
async def test_part2_19_single_and_multi_person_preserve_warm_narrative_body(
    tmp_path: Path,
) -> None:
    app, container, db, gateway, _ = await _build_harness(tmp_path)
    try:
        _, scope, token, dek = await _provision_user(container)
        async with httpx.AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            xiaolu_id = (
                await client.post(
                    "/v1/persons",
                    headers=_auth(token, "seed-xiaolu"),
                    json={"nameCn": "小鹿", "tier": "gold"},
                )
            ).json()["id"]
            azhe_id = (
                await client.post(
                    "/v1/persons",
                    headers=_auth(token, "seed-azhe"),
                    json={"nameCn": "阿哲", "tier": "crystal"},
                )
            ).json()["id"]
            zhou_id = (
                await client.post(
                    "/v1/persons",
                    headers=_auth(token, "seed-zhou"),
                    json={"nameCn": "周总监", "tier": "silver"},
                )
            ).json()["id"]

            # 1A. Single-person voice capture: warm story preserved, NOT replaced by semicolon facts
            warm_story = (
                "今天跟小鹿在街角一家Bistro聊毕业旅行，她打算去大理待一周，"
                "说是下周六出发，眼睛亮晶晶的，真挺替她开心的。"
            )
            gateway.corrected_asr_text = warm_story
            gateway.extract_fn = lambda _inp: ExtractRecordOutput(
                facts=[
                    ExtractedFactItem(
                        person_mention="小鹿",
                        person_id=UUID(xiaolu_id),
                        fact_type=FactType.EVENT,
                        polarity=Polarity.POSITIVE,
                        title="大理毕业旅行",
                        content="小鹿打算去大理待一周",
                        trigger_date="2027-01-09",
                        confidence=0.96,
                    ),
                    ExtractedFactItem(
                        person_mention="小鹿",
                        person_id=UUID(xiaolu_id),
                        fact_type=FactType.DATE,
                        polarity=Polarity.POSITIVE,
                        title="大理出发日",
                        content="小鹿计划下周六出发",
                        trigger_date="2027-01-09",
                        confidence=0.95,
                    ),
                ]
            )
            r_single = await client.post(
                "/v1/captures?sync=true",
                headers=_auth(token, "cap-single-warm"),
                data={"source": "voice", "routeMode": "global"},
                files={"audio": ("story.wav", _make_wav_bytes(duration_s=6.0), "audio/wav")},
            )
            assert r_single.status_code == 201, r_single.text
            split0 = r_single.json()["splits"][0]
            assert "眼睛亮晶晶的，真挺替她开心的" in split0["body"]
            assert split0["body"] != "小鹿打算去大理待一周；小鹿计划下周六出发"
            assert "。；" not in split0["body"]

            # 1B. Silver Arrow card with period-ending extracted facts: zero `。；` mutilation
            silver_narrative = (
                "周五下午周总监临时要求周末无偿加班重做方案。"
                "我已发正式邮件抄送项目组留痕，明确按原定排期走。"
            )
            gateway.extract_fn = lambda _inp: ExtractRecordOutput(
                facts=[
                    ExtractedFactItem(
                        person_mention="周总监",
                        person_id=UUID(zhou_id),
                        fact_type=FactType.EVENT,
                        polarity=Polarity.NEGATIVE,
                        title="排期边界留痕",
                        content="周总监临时要求周末无偿加班重做方案。",
                        confidence=0.97,
                    ),
                    ExtractedFactItem(
                        person_mention="周总监",
                        person_id=UUID(zhou_id),
                        fact_type=FactType.NOTE,
                        polarity=Polarity.NEUTRAL,
                        title="邮件抄送留痕",
                        content="已发正式邮件抄送项目组留痕，明确按原定排期走。",
                        confidence=0.97,
                    ),
                ]
            )
            r_silver = await client.post(
                "/v1/captures?sync=true",
                headers=_auth(token, "cap-silver-story"),
                json={
                    "source": "text",
                    "routeMode": "current",
                    "activePersonId": zhou_id,
                    "text": silver_narrative,
                },
            )
            assert r_silver.status_code == 201, r_silver.text
            silver_body = r_silver.json()["splits"][0]["body"]
            assert "。；" not in silver_body
            assert "发正式邮件抄送项目组留痕" in silver_body

            # 1C. Multi-person capture: extracts original sentences per person without robotic `；` join
            multi_story = (
                "今天下午跟小鹿在Bistro喝咖啡聊旅行，她笑得特别开心。"
                "晚上又跟阿哲去唱片店挑坂本龙一的首版黑胶，他念叨这张好久了。"
            )
            gateway.extract_fn = lambda _inp: ExtractRecordOutput(
                facts=[
                    ExtractedFactItem(
                        person_mention="小鹿",
                        person_id=UUID(xiaolu_id),
                        fact_type=FactType.PREFERENCE,
                        polarity=Polarity.POSITIVE,
                        title="Bistro下午茶",
                        content="喜欢在Bistro喝咖啡。",
                        confidence=0.95,
                    ),
                    ExtractedFactItem(
                        person_mention="阿哲",
                        person_id=UUID(azhe_id),
                        fact_type=FactType.WISH,
                        polarity=Polarity.POSITIVE,
                        title="坂本龙一首版黑胶",
                        content="想要坂本龙一的首版黑胶。",
                        confidence=0.95,
                    ),
                ]
            )
            r_multi = await client.post(
                "/v1/captures?sync=true",
                headers=_auth(token, "cap-multi-story"),
                json={"source": "text", "routeMode": "global", "text": multi_story},
            )
            assert r_multi.status_code == 201, r_multi.text
            splits_by_name = {s["personName"]: s["body"] for s in r_multi.json()["splits"]}
            assert "笑得特别开心" in splits_by_name["小鹿"]
            assert "念叨这张好久了" in splits_by_name["阿哲"]
            assert "。；" not in splits_by_name["小鹿"]
            assert "。；" not in splits_by_name["阿哲"]

            async with db.user_session(scope) as sess:
                rec_rows = (
                    await sess.scalars(select(RecordRow).where(RecordRow.user_id == scope.user_id))
                ).all()
                for rrow in rec_rows:
                    dec_body = container.cipher.decrypt_str(
                        dek,
                        rrow.body_enc,
                        user_id=scope.user_id,
                        table="records",
                        column="body_enc",
                        row_id=rrow.id,
                    )
                    assert "。；" not in dec_body
    finally:
        await db.dispose()


# ============================================================================
# 2. Part II #3 & #14 — Block Non-Person Descriptors, Stop Bootstrap Dual-Write,
#    Support Inbox Rename/Merge & Preserve Co-Actor `陈默`
# ============================================================================


@pytest.mark.asyncio
async def test_part2_03_14_block_descriptor_phrases_and_unassigned_inbox(
    tmp_path: Path,
) -> None:
    assert hasattr(capture_routing, "is_descriptive_non_name_phrase")
    is_desc = capture_routing.is_descriptive_non_name_phrase

    for bad_phrase in (
        "复古胶片相机的主人",
        "咖啡店的老板",
        "开车的司机",
        "修相机的老师傅",
        "送外卖的小哥",
        "卖花的姑娘",
        "未知",
        "某人",
        "对方",
        "路人",
        "那天在街角偶遇的独立摄影师",
    ):
        assert is_desc(bad_phrase) is True, f"Expected descriptor rejected: {bad_phrase}"
        assert capture_routing.is_non_person_stopword_mention(bad_phrase) is True

    for valid_name in ("小鹿", "阿哲", "陈默", "周总监", "外婆", "Kevin", "新认识的老陈"):
        assert is_desc(valid_name) is False, f"Expected genuine name allowed: {valid_name}"

    app, container, db, gateway, _ = await _build_harness(tmp_path)
    try:
        _, scope, token, dek = await _provision_user(container)
        resolver = EntityResolver(container)
        async with db.user_session(scope) as sess:
            er_res = await resolver.resolve(
                sess,
                scope,
                dek,
                mention="复古胶片相机的主人",
                route_mode=RouteMode.GLOBAL,
            )
            assert er_res.person_id is None
            assert er_res.is_new_person is False

        async with httpx.AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            await client.post(
                "/v1/persons",
                headers=_auth(token, "seed-xiaolu-desc"),
                json={"nameCn": "小鹿", "tier": "gold"},
            )
            gateway.extract_fn = lambda _inp: ExtractRecordOutput(
                suggest_new_person="复古胶片相机的主人",
                persons=[
                    ExtractedPersonCandidate(
                        mention="复古胶片相机的主人",
                        is_new_person=True,
                        confidence=0.88,
                    )
                ],
                facts=[
                    ExtractedFactItem(
                        person_mention="复古胶片相机的主人",
                        fact_type=FactType.PROMISE,
                        polarity=Polarity.POSITIVE,
                        title="归还复古胶片相机",
                        content="借我玩几天，拍完改天洗出来还他",
                        confidence=0.86,
                    )
                ],
            )
            resp = await client.post(
                "/v1/captures?sync=true",
                headers=_auth(token, "cap-camera-owner"),
                json={
                    "source": "text",
                    "routeMode": "global",
                    "text": "这台复古胶片相机是借我玩几天的，拍完改天洗出来还他。",
                },
            )
            assert resp.status_code == 201, resp.text
            assert all(s["personName"] != "复古胶片相机的主人" for s in resp.json()["splits"])

            boot = (await client.get("/v1/bootstrap", headers=_auth(token))).json()
            boot_names = [p["nameCn"] for p in boot["people"].values()]
            assert "复古胶片相机的主人" not in boot_names

            inbox = (await client.get("/v1/inbox", headers=_auth(token))).json()["items"]
            assert len(inbox) == 1
            assert inbox[0]["kind"] == "person_disambiguation"
            assert inbox[0]["personName"] != "复古胶片相机的主人"
    finally:
        await db.dispose()


@pytest.mark.asyncio
async def test_part2_03_14_eliminate_provisional_bootstrap_dual_write_and_inbox_rename_merge(
    tmp_path: Path,
) -> None:
    app, container, db, gateway, _ = await _build_harness(tmp_path)
    try:
        _, _scope, token, _dek = await _provision_user(container)
        async with httpx.AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            xiaolu_id = (
                await client.post(
                    "/v1/persons",
                    headers=_auth(token, "seed-xiaolu-merge"),
                    json={"nameCn": "小鹿", "tier": "gold"},
                )
            ).json()["id"]

            # Capture mentions brand-new provisional person "阿泽" (typo for "阿哲")
            gateway.extract_fn = lambda _inp: ExtractRecordOutput(
                persons=[
                    ExtractedPersonCandidate(mention="阿泽", is_new_person=True, confidence=0.92)
                ],
                facts=[
                    ExtractedFactItem(
                        person_mention="阿泽",
                        fact_type=FactType.PREFERENCE,
                        polarity=Polarity.POSITIVE,
                        title="坂本龙一黑胶",
                        content="喜欢收藏坂本龙一的首版黑胶唱片",
                        confidence=0.94,
                    )
                ],
            )
            r_cap = await client.post(
                "/v1/captures?sync=true",
                headers=_auth(token, "cap-prov-aze"),
                json={
                    "source": "text",
                    "routeMode": "global",
                    "text": "阿泽一直喜欢收藏坂本龙一的首版黑胶唱片。",
                },
            )
            assert r_cap.status_code == 201, r_cap.text

            # BEFORE Inbox confirmation: PROVISIONAL "阿泽" MUST NOT leak into /v1/bootstrap!
            boot_before = (await client.get("/v1/bootstrap", headers=_auth(token))).json()
            assert [p["nameCn"] for p in boot_before["people"].values()] == ["小鹿"]
            assert boot_before["inboxCount"] == 1

            inbox_before = (await client.get("/v1/inbox", headers=_auth(token))).json()["items"]
            assert len(inbox_before) == 1
            aze_inbox_id = inbox_before[0]["id"]
            assert inbox_before[0]["kind"] == "new_person_confirm"

            # Confirm + Rename (`displayName="阿哲"`) via `action="confirm"` -> promotes & renames!
            res_rename = await client.post(
                f"/v1/inbox/{aze_inbox_id}:resolve",
                headers=_auth(token, "resolve-rename-azhe"),
                json={"action": "confirm", "displayName": "阿哲"},
            )
            assert res_rename.status_code == 200, res_rename.text
            azhe_id = res_rename.json()["targetPersonId"]

            boot_after = (await client.get("/v1/bootstrap", headers=_auth(token))).json()
            assert boot_after["inboxCount"] == 0
            assert azhe_id in boot_after["people"]
            assert boot_after["people"][azhe_id]["nameCn"] == "阿哲"
            assert boot_after["people"][azhe_id]["monogram"] == "哲"

            # Capture another provisional duplicate "鹿鹿" and merge into existing "小鹿" via targetPersonId
            gateway.extract_fn = lambda _inp: ExtractRecordOutput(
                persons=[
                    ExtractedPersonCandidate(mention="鹿鹿", is_new_person=True, confidence=0.90)
                ],
                facts=[
                    ExtractedFactItem(
                        person_mention="鹿鹿",
                        fact_type=FactType.TABOO,
                        polarity=Polarity.NEGATIVE,
                        title="不吃香菜",
                        content="一点香菜都不吃",
                        confidence=0.95,
                    )
                ],
            )
            await client.post(
                "/v1/captures?sync=true",
                headers=_auth(token, "cap-prov-lulu"),
                json={"source": "text", "routeMode": "global", "text": "鹿鹿一点香菜都不吃。"},
            )
            inbox_lulu = (await client.get("/v1/inbox", headers=_auth(token))).json()["items"]
            assert len(inbox_lulu) == 1
            lulu_prov_pid = inbox_lulu[0]["personId"]

            res_merge = await client.post(
                f"/v1/inbox/{inbox_lulu[0]['id']}:resolve",
                headers=_auth(token, "resolve-merge-xiaolu"),
                json={"action": "assign_person", "targetPersonId": xiaolu_id},
            )
            assert res_merge.status_code == 200, res_merge.text
            assert res_merge.json()["targetPersonId"] == xiaolu_id

            boot_merged = (await client.get("/v1/bootstrap", headers=_auth(token))).json()
            assert lulu_prov_pid not in boot_merged["people"]
            xiaolu_facts = [f["content"] for f in boot_merged["people"][xiaolu_id]["facts"]]
            assert "一点香菜都不吃" in xiaolu_facts
    finally:
        await db.dispose()


@pytest.mark.asyncio
async def test_part2_14_preserve_multi_person_named_co_actor_chen_mo_rule(
    tmp_path: Path,
) -> None:
    app, container, db, gateway, _ = await _build_harness(tmp_path)
    try:
        _, _scope, token, _dek = await _provision_user(container)
        async with httpx.AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            azhe_id = (
                await client.post(
                    "/v1/persons",
                    headers=_auth(token, "seed-azhe-coactor"),
                    json={"nameCn": "阿哲", "tier": "crystal"},
                )
            ).json()["id"]

            # Organ-1 v2 schema natively emits both 阿哲 (known) and 陈默 (new co-actor candidate)
            coactor_transcript = (
                "我刚才和陈默刚通了个电话，商量阿哲过生日的事，阿哲公历生日是1月15号，"
                "我们打算偷偷买张坂本龙一的首版黑胶送他，陈默说他再带一包瑰夏手冲咖啡豆过去。"
            )
            gateway.extract_fn = lambda _inp: ExtractRecordOutput(
                needs_disambiguation=True,
                suggest_new_persons=["陈默"],
                persons=[
                    ExtractedPersonCandidate(
                        mention="阿哲",
                        matched_person_id=UUID(azhe_id),
                        is_new_person=False,
                    ),
                    ExtractedPersonCandidate(
                        mention="陈默",
                        matched_person_id=None,
                        is_new_person=True,
                    ),
                ],
                facts=[
                    ExtractedFactItem(
                        person_mention="阿哲",
                        person_id=UUID(azhe_id),
                        fact_type=FactType.DATE,
                        polarity=Polarity.POSITIVE,
                        title="阿哲公历生日",
                        content="阿哲公历生日是1月15日",
                        trigger_date="2027-01-15",
                        confidence=0.98,
                    )
                ],
            )
            resp = await client.post(
                "/v1/captures?sync=true",
                headers=_auth(token, "cap-chenmo-coactor"),
                json={"source": "text", "routeMode": "global", "text": coactor_transcript},
            )
            assert resp.status_code == 201, resp.text
            splits_by_name = {s["personName"]: s for s in resp.json()["splits"]}
            assert "阿哲" in splits_by_name
            assert "陈默" in splits_by_name
            assert splits_by_name["陈默"]["isNewPerson"] is True
            assert "陈默" in splits_by_name["陈默"]["body"]

            inbox = (await client.get("/v1/inbox", headers=_auth(token))).json()["items"]
            new_person_mentions = [
                it["personName"] or it["mention"]
                for it in inbox
                if it["kind"] == "new_person_confirm"
            ]
            assert "陈默" in new_person_mentions
    finally:
        await db.dispose()


# ============================================================================
# 3. Part II #10 — Fast Lightweight `POST /v1/captures/transcribe` (0 DB Writes)
# ============================================================================


@pytest.mark.asyncio
async def test_part2_10_lightweight_captures_transcribe_endpoint_zero_db_writes(
    tmp_path: Path,
) -> None:
    app, container, db, gateway, _ = await _build_harness(tmp_path)
    try:
        _, scope, token, _ = await _provision_user(container)
        async with httpx.AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            await client.post(
                "/v1/persons",
                headers=_auth(token, "seed-xl-tr"),
                json={"nameCn": "小鹿", "tier": "gold"},
            )
            await client.post(
                "/v1/persons",
                headers=_auth(token, "seed-az-tr"),
                json={"nameCn": "阿哲", "tier": "crystal"},
            )
            await client.post(
                "/v1/persons",
                headers=_auth(token, "seed-zz-tr"),
                json={"nameCn": "周总监", "tier": "silver"},
            )

            raw_trad = (
                "艾丘比特，我下周想約小鹿和阿哲出來聚一下，"
                "順便把那台膠片相機還給阿哲，吃什麼比較合適呀？"
            )
            gateway.raw_asr_text = raw_trad
            gateway.corrected_asr_text = raw_trad

            wav_bytes = _make_wav_bytes(duration_s=4.5)
            resp = await client.post(
                "/v1/captures/transcribe",
                headers=_auth(token),  # No Idempotency-Key required!
                files={"audio": ("question.wav", wav_bytes, "audio/wav")},
            )
            assert resp.status_code == 200, resp.text
            body = resp.json()
            assert body["transcript"] == (
                "我下周想约小鹿和阿哲出来聚一下，顺便把那台胶片相机还给阿哲，吃什么比较合适呀？"
            )
            assert body["rawTranscript"] == raw_trad
            assert isinstance(body["durationMs"], int) and body["durationMs"] >= 4000

            # Verify active non-Silver hotwords sent & Silver excluded
            assert len(gateway.transcribe_inputs) == 1
            sent_hotwords = set(gateway.transcribe_inputs[0].known_person_names)
            assert "小鹿" in sent_hotwords
            assert "阿哲" in sent_hotwords
            assert "周总监" not in sent_hotwords

            # Verify ZERO DB rows written
            async with db.user_session(scope) as sess:
                assert await sess.scalar(select(func.count(CaptureRow.id))) == 0
                assert await sess.scalar(select(func.count(RecordRow.id))) == 0
                assert await sess.scalar(select(func.count(FactRow.id))) == 0
                assert await sess.scalar(select(func.count(InboxItemRow.id))) == 0
    finally:
        await db.dispose()


# ============================================================================
# 4. Part II #12 & #17 — `is_user_edited` Cloud-ASR Fix + Trad->Simp Normalization
# ============================================================================


@pytest.mark.asyncio
async def test_part2_12_17_is_user_edited_flag_and_deterministic_trad_to_simp_normalization(
    tmp_path: Path,
) -> None:
    assert hasattr(voice_fusion, "normalize_to_simplified_zh")
    norm_zh = voice_fusion.normalize_to_simplified_zh

    trad_sample = (
        "剛和陳默通了個電話，商量過生日準備買張坂本龍一的首版黑膠當驚喜禮物，"
        "順便點選裡邊帶瑰夏手沖咖啡豆，千萬別說漏嘴！記得發正式郵件抄送項目組留痕，"
        "確認對這塊安排沒問題，還會給大家幫忙處理聚會，實話說真替這兒的朋友歡樂開心，"
        "體驗關係都記在手帳裡，轉賬賬單也結清了。"
    )
    simp_out = norm_zh(trad_sample)
    expected_simp = (
        "刚和陈默通了个电话，商量过生日准备买张坂本龙一的首版黑胶当惊喜礼物，"
        "顺便点选里边带瑰夏手冲咖啡豆，千万别说漏嘴！记得发正式邮件抄送项目组留痕，"
        "确认对这块安排没问题，还会给大家帮忙处理聚会，实话说真替这儿的朋友欢乐开心，"
        "体验关系都记在手帐里，转账账单也结清了。"
    )
    assert simp_out == expected_simp
    assert norm_zh("我的私密生活与朋友手帐") == "我的私密生活与朋友手帐"

    app, container, db, gateway, _ = await _build_harness(tmp_path)
    try:
        _, _scope, token, _ = await _provision_user(container)
        async with httpx.AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            xiaolu_id = (
                await client.post(
                    "/v1/persons",
                    headers=_auth(token, "seed-xl-asr"),
                    json={"nameCn": "小鹿", "tier": "gold"},
                )
            ).json()["id"]

            gateway.corrected_asr_text = "小鹿剛說她下周六準備去大理畢業旅行，還買了張膠片。"
            gateway.extract_fn = lambda inp: ExtractRecordOutput(
                facts=[
                    ExtractedFactItem(
                        person_mention="小鹿",
                        person_id=UUID(xiaolu_id),
                        fact_type=FactType.NOTE,
                        polarity=Polarity.POSITIVE,
                        title="大理旅行",
                        content=inp.text,
                        confidence=0.95,
                    )
                ]
            )

            # `userEditedTranscript` omitted (`None`) even with non-empty `text` MUST run cloud ASR!
            r_unedited = await client.post(
                "/v1/captures?sync=true",
                headers=_auth(token, "cap-unedited-none"),
                data={
                    "source": "voice",
                    "routeMode": "global",
                    "text": "残留占位草稿文本",
                },
                files={"audio": ("clip.wav", _make_wav_bytes(duration_s=2.0), "audio/wav")},
            )
            assert r_unedited.status_code == 201, r_unedited.text
            assert len(gateway.transcribe_inputs) == 1
            assert r_unedited.json()["transcript"] == (
                "小鹿刚说她下周六准备去大理毕业旅行，还买了张胶片。"
            )
    finally:
        await db.dispose()


# ============================================================================
# 5. Part II #16 & #18 — No Bogus Tomorrow Reminder on Dateless PROMISE +
#    Reminders for Future-Dated EVENT / WISH
# ============================================================================


@pytest.mark.asyncio
async def test_part2_16_18_no_bogus_tomorrow_reminder_and_future_event_wish_reminders(
    tmp_path: Path,
) -> None:
    app, container, db, gateway, clock = await _build_harness(tmp_path)
    try:
        uid, scope, token, dek = await _provision_user(container)
        async with httpx.AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            xiaolu_id = (
                await client.post(
                    "/v1/persons",
                    headers=_auth(token, "seed-xl-rem"),
                    json={"nameCn": "小鹿", "tier": "gold"},
                )
            ).json()["id"]

            # 5A. Direct `upsert_reminder_for_fact` on dateless confirmed PROMISE -> None!
            async with db.user_session(scope) as sess:
                fid = new_id()
                dateless_promise = FactRow(
                    id=fid,
                    user_id=uid,
                    person_id=UUID(xiaolu_id),
                    record_id=None,
                    capture_id=None,
                    type=FactType.PROMISE.value,
                    polarity=Polarity.POSITIVE.value,
                    time_status=TimeStatus.CURRENT.value,
                    source_speaker=SourceSpeaker.USER_SELF.value,
                    content_enc=container.cipher.encrypt_str(
                        dek,
                        "借我玩几天，改天洗出来还她",
                        user_id=uid,
                        table="facts",
                        column="content_enc",
                        row_id=fid,
                    ),
                    trigger_date=None,
                    is_lunar=False,
                    status=FactStatus.CONFIRMED.value,
                    created_by=CreatedBy.USER.value,
                    valid_at=clock.now(),
                    version=1,
                    created_at=clock.now(),
                    updated_at=clock.now(),
                )
                sess.add(dateless_promise)
                await sess.flush()
                rem_none = await upsert_reminder_for_fact(
                    sess,
                    scope=scope,
                    dek=dek,
                    cipher=container.cipher,
                    fact=dateless_promise,
                    fact_content="借我玩几天，改天洗出来还她",
                    desired_status=ReminderStatus.ACTIVE,
                    now=clock.now(),
                )
                assert rem_none is None

            # 5B. Future-dated EVENT (`2027-01-09`) and WISH (`2027-01-20`) spawn reminders!
            gateway.extract_fn = lambda _inp: ExtractRecordOutput(
                facts=[
                    ExtractedFactItem(
                        person_mention="小鹿",
                        person_id=UUID(xiaolu_id),
                        fact_type=FactType.EVENT,
                        polarity=Polarity.POSITIVE,
                        title="大理毕业旅行",
                        content="小鹿去大理毕业旅行",
                        trigger_date="2027-01-09",
                        confidence=0.97,
                    ),
                    ExtractedFactItem(
                        person_mention="小鹿",
                        person_id=UUID(xiaolu_id),
                        fact_type=FactType.WISH,
                        polarity=Polarity.POSITIVE,
                        title="北海道看雪心愿",
                        content="想一起去北海道看雪",
                        trigger_date="2027-01-20",
                        confidence=0.97,
                    ),
                ]
            )
            r_trip = await client.post(
                "/v1/captures?sync=true",
                headers=_auth(token, "cap-future-event-wish"),
                json={
                    "source": "text",
                    "routeMode": "current",
                    "activePersonId": xiaolu_id,
                    "text": "小鹿1月9号出发去大理毕业旅行，还说1月20号想一起去北海道看雪。",
                },
            )
            assert r_trip.status_code == 201, r_trip.text

            boot = (await client.get("/v1/bootstrap", headers=_auth(token))).json()
            rems = boot["people"][xiaolu_id]["upcomingReminders"]
            once_dates = {r["onceDate"] for r in rems}
            assert "2027-01-09" in once_dates
            assert "2027-01-20" in once_dates
    finally:
        await db.dispose()


# ============================================================================
# 6. Part II #20 — `/v1/bootstrap` Exposes `audioDurationMs` & `createdAt`
# ============================================================================


@pytest.mark.asyncio
async def test_part2_20_bootstrap_exposes_audio_duration_ms_and_created_at(
    tmp_path: Path,
) -> None:
    base_now = datetime(2027, 1, 1, 3, 15, 0, tzinfo=UTC)
    app, container, db, gateway, _ = await _build_harness(tmp_path, now=base_now)
    try:
        _, _scope, token, _ = await _provision_user(container)
        async with httpx.AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            xiaolu_id = (
                await client.post(
                    "/v1/persons",
                    headers=_auth(token, "seed-xl-boot20"),
                    json={"nameCn": "小鹿", "tier": "gold"},
                )
            ).json()["id"]

            gateway.corrected_asr_text = "今天跟小鹿在街角喝手冲咖啡聊了一下午。"
            gateway.extract_fn = lambda _inp: ExtractRecordOutput(facts=[])
            r_voice = await client.post(
                "/v1/captures?sync=true",
                headers=_auth(token, "cap-boot20-voice"),
                data={
                    "source": "voice",
                    "routeMode": "current",
                    "activePersonId": xiaolu_id,
                },
                files={"audio": ("cafe.wav", _make_wav_bytes(duration_s=3.5), "audio/wav")},
            )
            assert r_voice.status_code == 201, r_voice.text

            boot = (await client.get("/v1/bootstrap", headers=_auth(token))).json()
            mats = boot["people"][xiaolu_id]["materials"]
            assert len(mats) == 1
            assert mats[0]["audioDurationMs"] == 3500
            assert mats[0]["createdAt"] is not None
            parsed_created = datetime.fromisoformat(mats[0]["createdAt"].replace("Z", "+00:00"))
            assert parsed_created == base_now
    finally:
        await db.dispose()


# ============================================================================
# 7. Part II #11 — Eliminate 25x HTTP 206 Full-Decrypt Storm + Cache Invalidation
# ============================================================================


@pytest.mark.asyncio
async def test_part2_11_media_range_206_in_memory_cache_and_delete_invalidation(
    tmp_path: Path,
) -> None:
    app, container, db, gateway, _ = await _build_harness(tmp_path)
    try:
        uid, _scope, token, _ = await _provision_user(container)
        _, _scope_b, token_b, _ = await _provision_user(container, email="other@mindweave.test")

        decrypt_calls = 0
        orig_get_decrypted = container.storage.get_decrypted

        async def _counted_get_decrypted(*args: Any, **kwargs: Any) -> tuple[bytes, str]:
            nonlocal decrypt_calls
            decrypt_calls += 1
            return await orig_get_decrypted(*args, **kwargs)

        container.storage.get_decrypted = _counted_get_decrypted  # type: ignore[method-assign]

        async with httpx.AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            xiaolu_id = (
                await client.post(
                    "/v1/persons",
                    headers=_auth(token, "seed-xl-media11"),
                    json={"nameCn": "小鹿", "tier": "gold"},
                )
            ).json()["id"]

            wav_payload = _make_wav_bytes(duration_s=2.0)
            gateway.corrected_asr_text = "小鹿的原声留言录音。"
            gateway.extract_fn = lambda _inp: ExtractRecordOutput(facts=[])
            r_cap = await client.post(
                "/v1/captures?sync=true",
                headers=_auth(token, "cap-media11-voice"),
                data={
                    "source": "voice",
                    "routeMode": "current",
                    "activePersonId": xiaolu_id,
                },
                files={"audio": ("memo.wav", wav_payload, "audio/wav")},
            )
            assert r_cap.status_code == 201, r_cap.text
            mat_id = r_cap.json()["splits"][0]["materialId"]

            # Reset counter after initial capture ASR read
            decrypt_calls = 0
            signed_url = container.tokens.sign_media_path(
                f"/v1/materials/{mat_id}/media",
                user_id=uid,
                now=container.clock.now(),
            )

            # Simulate 25 back-to-back iOS WebKit AVPlayer Range probes!
            total = len(wav_payload)
            for idx in range(25):
                start = (idx * 64) % max(1, total - 16)
                end = min(total - 1, start + 15)
                r_probe = await client.get(
                    signed_url,
                    headers={"Range": f"bytes={start}-{end}"},
                )
                assert r_probe.status_code == 206
                assert r_probe.content == wav_payload[start : end + 1]
                assert r_probe.headers.get("cache-control") == "private, max-age=60"

            assert decrypt_calls == 1, (
                f"Expected 1 storage decrypt across 25 Range probes, got {decrypt_calls}"
            )

            # Full non-Range 200 GET preserves Class-A `private, no-store` while hitting RAM cache (still 1 decrypt!)
            r_full = await client.get(signed_url)
            assert r_full.status_code == 200
            assert r_full.headers.get("cache-control") == "private, no-store"
            assert r_full.content == wav_payload
            assert decrypt_calls == 1

            # Cross-tenant isolation: user B cannot access user A's cached media
            r_other = await client.get(
                f"/v1/materials/{mat_id}/media",
                headers={**_auth(token_b), "Range": "bytes=0-15"},
            )
            assert r_other.status_code == 404

            # Delete material -> invalidates cache immediately
            r_del = await client.delete(
                f"/v1/materials/{mat_id}",
                headers=_auth(token, "del-media11-voice"),
            )
            assert r_del.status_code == 204
            r_after_del = await client.get(signed_url, headers={"Range": "bytes=0-15"})
            assert r_after_del.status_code == 404

        # Unit check on DecryptedMediaCache TTL & max_entries / max_total_bytes bounds
        from mindweave.modules.memory.api.media_http import DecryptedMediaCache

        fake_t = [100.0]
        bounded_cache = DecryptedMediaCache(
            ttl_seconds=60.0,
            max_entries=2,
            max_total_bytes=100,
            monotonic_clock=lambda: fake_t[0],
        )
        k1 = (new_id(), new_id(), "k1")
        k2 = (new_id(), new_id(), "k2")
        k3 = (new_id(), new_id(), "k3")
        assert bounded_cache.put(k1, plaintext=b"a" * 60, content_type="audio/wav") is True
        assert bounded_cache.put(k2, plaintext=b"b" * 60, content_type="audio/wav") is True
        # Total bytes 120 > 100 -> LRU k1 evicted!
        assert bounded_cache.get(k1) is None
        assert bounded_cache.get(k2) == (b"b" * 60, "audio/wav")
        # Oversized single blob (> max_total_bytes) bypasses cache without error
        assert bounded_cache.put(k3, plaintext=b"c" * 150, content_type="audio/wav") is False
        # Advance monotonic clock past 60s TTL -> k2 evicted
        fake_t[0] += 61.0
        assert bounded_cache.get(k2) is None
    finally:
        await db.dispose()


# ============================================================================
# 8. Part II #28 — `living_pages.py` Warm `"朋友"` & Clean Relationship Arc
# ============================================================================


def test_part2_28_living_pages_replaces_shouzhang_renwu_and_double_colon_snippet() -> None:
    now = datetime(2027, 1, 1, 8, 0, tzinfo=UTC)
    page = synthesize_deterministic_person_page(
        person_id="p-xiaolu",
        person_name="小鹿",
        role_tag="手帐人物",
        tier=Tier.GOLD,
        episodes=(
            RawEpisodeBullet(
                record_id="rec_01",
                happened_on="2027-01-01",
                kind="voice",
                summary="大理毕业旅行：今天跟小鹿在街角一家Bistro聊毕业旅行；小鹿计划下周六出发",
            ),
        ),
        practical_notes=(),
        peer_card=None,
        existing_page=None,
        latest_cursor_seq=1,
        now=now,
    )
    assert "手帐人物" not in page.relationship_arc
    assert all("手帐人物" not in g for g in page.epistemic_gaps)
    assert "朋友" in page.relationship_arc
    assert "如：大理毕业旅行：" not in page.relationship_arc

    sparse_page = synthesize_deterministic_person_page(
        person_id="p-azhe",
        person_name="阿哲",
        role_tag="手帐人物",
        tier=Tier.CRYSTAL,
        episodes=(),
        practical_notes=(),
        peer_card=None,
        existing_page=None,
        latest_cursor_seq=1,
        now=now,
    )
    assert "手帐人物" not in sparse_page.relationship_arc
    assert all("手帐人物" not in g for g in sparse_page.epistemic_gaps)
