"""TDD remediation unit tests for Track 3 (`fix-cupid-companion`):
- Part II #35: Scrub `cupid_lorebook.py` few-shot dietary/persona contamination & fix `ContextBuilder` pending-gate memory black hole (with 100% Silver exclusion)
- Part II #36: Block silent `_execute_inline_writeback` on questions/advice requests & enforce `GatePolicy` + accurate multi-person attribution
- Part II #18 (Cupid half), #33 & #34: Preserve `FactRow.trigger_date`, inject secret-surprise confidentiality guardrail, block phantom/archived/deleted citations, and polish robotic `LivingPageService` fallbacks
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
import tiktoken
from sqlalchemy import ARRAY as SQLA_ARRAY
from sqlalchemy import Table, event, select
from sqlalchemy.dialects.postgresql import ARRAY as PG_ARRAY
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.ext.compiler import compiles

from mindweave.ai.metering import estimate_token_count
from mindweave.ai.schemas.contracts import (
    CompanionChatInput,
    CompanionChatOutput,
    ExtractedFactItem,
    ExtractedPersonCandidate,
    ExtractRecordInput,
    ExtractRecordOutput,
)
from mindweave.core.clock import ManualClock
from mindweave.core.config import Settings
from mindweave.core.crypto import EnvelopeCipher, EnvKekProvider
from mindweave.core.db import Base
from mindweave.core.dependencies import AppContainer
from mindweave.core.idempotency import IdempotencyService
from mindweave.core.ids import new_id
from mindweave.core.orm import (
    AuditLogRow,
    AuthIdentityRow,
    BackgroundJobRow,
    CaptureRow,
    ChatCitationRow,
    ChatMessageRow,
    ChatThreadRow,
    ConsentRow,
    EmailOtpChallengeRow,
    FactRow,
    IdempotencyKeyRow,
    InboxItemRow,
    PersonAliasRow,
    PersonRow,
    ProactiveSparkRow,
    RecordRow,
    RefreshTokenRow,
    ReminderRow,
    SocialCircleRow,
    TelemetryEventRow,
    UserKeyRow,
    UserPreferenceRow,
    UserRow,
)
from mindweave.core.ratelimit import QuotaService, TokenBucketRateLimiter
from mindweave.core.security import TokenService
from mindweave.core.storage import LocalEncryptedBlobStore
from mindweave.modules.companion.application.living_page_service import LivingPageService
from mindweave.modules.companion.application.service import CompanionService
from mindweave.modules.companion.domain.citation_processor import (
    VerifiedCitation,
    process_complete_citations,
)
from mindweave.modules.companion.domain.cupid_lorebook import (
    CUPID_LOREBOOK_ENTRIES,
    build_cupid_static_system_instruction,
    estimate_cupid_tokens,
    lint_anti_ai_slop,
)
from mindweave.modules.companion.domain.tier_policy import should_writeback_chat_message
from mindweave.modules.companion.infra.context_builder import (
    CitationRecordMeta,
    ContextBuilder,
)
from mindweave.shared.enums import (
    FactStatus,
    FactType,
    InboxItemKind,
    InboxItemStatus,
    PendingReason,
    PersonState,
    Polarity,
    RecordKind,
    RecordReviewState,
    ReminderRule,
    ReminderStatus,
    SourceSpeaker,
    Tier,
    TimeStatus,
)
from mindweave.shared.events import EventBus
from mindweave.shared.scopes import PersonScope, UserScope

# ============================================================================
# Self-Contained SQLite Async Test Harness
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


@event.listens_for(ChatMessageRow, "load")
def _decode_sqlite_chat_msg_arrays(target: ChatMessageRow, _ctx: Any) -> None:
    if isinstance(target.referenced_record_ids, str):
        target.referenced_record_ids = [UUID(x) for x in json.loads(target.referenced_record_ids)]
    if target.created_at is not None and target.created_at.tzinfo is None:
        target.created_at = target.created_at.replace(tzinfo=UTC)


@event.listens_for(ChatThreadRow, "load")
def _decode_sqlite_chat_thread_tz(target: ChatThreadRow, _ctx: Any) -> None:
    for attr in ("session_started_at", "last_user_message_at", "created_at", "updated_at"):
        dt = getattr(target, attr, None)
        if dt is not None and dt.tzinfo is None:
            setattr(target, attr, dt.replace(tzinfo=UTC))


@event.listens_for(ReminderRow, "load")
def _decode_sqlite_rem_arrays(target: ReminderRow, _ctx: Any) -> None:
    if isinstance(target.lead_days, str):
        target.lead_days = json.loads(target.lead_days)
    if target.next_fire_at is not None and target.next_fire_at.tzinfo is None:
        target.next_fire_at = target.next_fire_at.replace(tzinfo=UTC)


@event.listens_for(InboxItemRow, "load")
def _decode_sqlite_inbox_arrays(target: InboxItemRow, _ctx: Any) -> None:
    if isinstance(target.fact_ids, str):
        target.fact_ids = [UUID(x) for x in json.loads(target.fact_ids)]
    if isinstance(target.candidate_person_ids, str):
        target.candidate_person_ids = [UUID(x) for x in json.loads(target.candidate_person_ids)]


_TABLES: tuple[Table, ...] = (
    UserRow.__table__,  # type: ignore[assignment]
    AuthIdentityRow.__table__,
    EmailOtpChallengeRow.__table__,
    RefreshTokenRow.__table__,
    BackgroundJobRow.__table__,
    AuditLogRow.__table__,
    UserKeyRow.__table__,
    UserPreferenceRow.__table__,
    ConsentRow.__table__,
    PersonRow.__table__,
    PersonAliasRow.__table__,
    CaptureRow.__table__,
    RecordRow.__table__,
    FactRow.__table__,
    InboxItemRow.__table__,
    ReminderRow.__table__,
    ChatThreadRow.__table__,
    ChatMessageRow.__table__,
    ChatCitationRow.__table__,
    TelemetryEventRow.__table__,
    IdempotencyKeyRow.__table__,
    SocialCircleRow.__table__,
    ProactiveSparkRow.__table__,
)


class _SqliteDb:
    def __init__(self) -> None:
        self._engine = create_async_engine("sqlite+aiosqlite:///:memory:")

        @event.listens_for(self._engine.sync_engine, "connect")
        def _enable_fk(dbapi_conn: Any, _rec: Any) -> None:
            cur = dbapi_conn.cursor()
            cur.execute("PRAGMA foreign_keys=ON")
            cur.close()

        self._factory = async_sessionmaker(self._engine, expire_on_commit=False, autoflush=False)

    async def init_schema(self) -> None:
        async with self._engine.begin() as conn:
            await conn.run_sync(
                lambda sync_conn: Base.metadata.create_all(sync_conn, tables=list(_TABLES))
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


async def _make_test_env(
    tmp_path: Path,
    *,
    gateway: Any = None,
    app_lock_enabled: bool = False,
) -> tuple[AppContainer, _SqliteDb, ManualClock, UserScope, bytes]:
    settings = Settings(
        _env_file=None,
        environment="test",
        blob_storage_dir=tmp_path / "blobs",
        embed_worker_in_api=False,
    )
    clock = ManualClock(datetime(2027, 1, 1, 10, 0, 0, tzinfo=UTC))
    db = _SqliteDb()
    await db.init_schema()
    kek = EnvKekProvider(kek_hex=settings.kek_hex, kek_id=settings.kek_id)
    cipher = EnvelopeCipher(kek)
    tokens = TokenService(
        secret=settings.jwt_secret,
        issuer=settings.jwt_issuer,
        access_ttl_seconds=settings.access_token_ttl_seconds,
        reauth_ttl_seconds=settings.reauth_token_ttl_seconds,
    )
    container = AppContainer(
        settings=settings,
        db=db,  # type: ignore[arg-type]
        clock=clock,
        cipher=cipher,
        tokens=tokens,
        storage=LocalEncryptedBlobStore(settings.blob_storage_dir, cipher),
        idempotency=IdempotencyService(clock, cipher=cipher),
        rate_limiter=TokenBucketRateLimiter(),
        quotas=QuotaService(clock),
        events=EventBus(),
    )
    if gateway is not None:
        container.extras["gateway"] = gateway

    uid = new_id()
    scope = UserScope(user_id=uid)
    now = clock.now()
    wrapped_dek, kek_id = cipher.generate_wrapped_dek(uid)
    dek = cipher.load_dek(user_id=uid, wrapped_dek=wrapped_dek, kek_id=kek_id)
    async with db.system_session() as sess:
        sess.add(UserRow(id=uid, status="active", created_at=now, updated_at=now))
        await sess.flush()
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
                app_lock_enabled=app_lock_enabled,
                updated_at=now,
            )
        )
    return container, db, clock, scope, dek


def _encrypt_person(
    cipher: EnvelopeCipher,
    dek: bytes,
    *,
    uid: UUID,
    name: str,
    tier: Tier = Tier.GOLD,
    state: PersonState = PersonState.ACTIVE,
    role_tag: str = "",
    archived_at: datetime | None = None,
    deleted_at: datetime | None = None,
    now: datetime,
) -> PersonRow:
    pid = new_id()
    return PersonRow(
        id=pid,
        user_id=uid,
        tier=tier.value,
        rank="a0",
        state=state.value,
        display_name_enc=cipher.encrypt_str(
            dek, name, user_id=uid, table="persons", column="display_name_enc", row_id=pid
        ),
        monogram=name[0] if name else "友",
        role_tag_enc=(
            cipher.encrypt_str(
                dek, role_tag, user_id=uid, table="persons", column="role_tag_enc", row_id=pid
            )
            if role_tag
            else None
        ),
        archived_at=archived_at,
        deleted_at=deleted_at,
        created_at=now,
        updated_at=now,
    )


def _encrypt_record(
    cipher: EnvelopeCipher,
    dek: bytes,
    *,
    uid: UUID,
    pid: UUID,
    title: str,
    body: str,
    happened_on: date = date(2027, 1, 1),
    review_state: RecordReviewState = RecordReviewState.NORMAL,
    kind: RecordKind = RecordKind.VOICE,
    now: datetime,
) -> RecordRow:
    rid = new_id()
    return RecordRow(
        id=rid,
        user_id=uid,
        person_id=pid,
        kind=kind.value,
        title_enc=cipher.encrypt_str(
            dek, title, user_id=uid, table="records", column="title_enc", row_id=rid
        ),
        body_enc=cipher.encrypt_str(
            dek, body, user_id=uid, table="records", column="body_enc", row_id=rid
        ),
        snippet_enc=cipher.encrypt_str(
            dek, body[:60], user_id=uid, table="records", column="snippet_enc", row_id=rid
        ),
        happened_on=happened_on,
        pinned=True,
        review_state=review_state.value,
        created_at=now,
        updated_at=now,
    )


def _encrypt_fact(
    cipher: EnvelopeCipher,
    dek: bytes,
    *,
    uid: UUID,
    pid: UUID,
    rid: UUID,
    content: str,
    ftype: FactType = FactType.TABOO,
    status: FactStatus = FactStatus.PENDING,
    confidence: float | None = 0.95,
    pending_reason: PendingReason | None = PendingReason.NEW_PERSON,
    trigger_date: date | None = None,
    now: datetime,
) -> FactRow:
    fid = new_id()
    return FactRow(
        id=fid,
        user_id=uid,
        person_id=pid,
        record_id=rid,
        type=ftype.value,
        polarity=Polarity.NEGATIVE.value if ftype is FactType.TABOO else Polarity.NEUTRAL.value,
        time_status=TimeStatus.CURRENT.value,
        source_speaker=SourceSpeaker.NARRATOR.value,
        content_enc=cipher.encrypt_str(
            dek, content, user_id=uid, table="facts", column="content_enc", row_id=fid
        ),
        trigger_date=trigger_date,
        status=status.value,
        pending_reason=pending_reason.value if pending_reason else None,
        confidence=confidence,
        valid_at=now,
        created_at=now,
        updated_at=now,
    )


# ============================================================================
# 1. Part II #35: Scrub `cupid_lorebook.py` Few-Shot Contamination & Pending Black Hole
# ============================================================================


@pytest.mark.parametrize(
    ("tier", "is_global"),
    [
        ("gold", False),
        ("crystal", False),
        ("silver", False),
        ("crystal", True),
    ],
)
def test_part2_35a_cupid_lorebook_scrubs_lactose_and_aze_contamination_and_adds_zero_hallucination_rule(
    tier: str,
    is_global: bool,
) -> None:
    """`cupid_lorebook.py` must have zero concrete lactose/Aze-photographer contamination and include 【零脑补铁律】."""
    prefix = build_cupid_static_system_instruction(tier=tier, is_global=is_global)

    # Zero concrete dietary/persona contamination that caused live Gemini to hallucinate on Xiaolu/Azhe
    for forbidden_contaminant in ("乳糖不耐受", "乳糖不耐", "乳糖", "胶片摄影师", "阿泽"):
        assert forbidden_contaminant not in prefix, (
            f"Contaminant {forbidden_contaminant!r} still present in static instruction ({tier=}, {is_global=})"
        )
        for entry in CUPID_LOREBOOK_ENTRIES:
            assert forbidden_contaminant not in entry.content, (
                f"Contaminant {forbidden_contaminant!r} still present in LorebookEntry {entry.id!r}"
            )

    # Explicit zero-hallucination guardrail & unmistakable bracketed meta-placeholders
    assert "【零脑补铁律】" in prefix
    assert "<memory_context>" in prefix
    assert "手帐里暂时还没记过TA的饮食偏好" in prefix
    assert "hasUnrecordedGap" in prefix
    assert "【示例" in prefix

    # Preserve Airi >= 4,200-token static KV-cache prefix invariant & zero AI slop
    assert estimate_cupid_tokens(prefix) >= 4200
    assert estimate_token_count(prefix) >= 4200
    assert len(tiktoken.get_encoding("o200k_base").encode(prefix)) >= 4200
    assert lint_anti_ai_slop(prefix) == []


async def test_part2_35b_context_builder_includes_pending_memories_with_tag_and_strictly_excludes_silver(
    tmp_path: Path,
) -> None:
    """ContextBuilder surfaces newly captured pending facts/records/reminders for non-Silver friends with `[新记待核对]`, while keeping 100% Silver exclusion in global & locked scopes."""
    container, db, clock, scope, dek = await _make_test_env(tmp_path)
    try:
        now = clock.now()
        cipher = container.cipher

        xiaolu = _encrypt_person(
            cipher,
            dek,
            uid=scope.user_id,
            name="小鹿",
            tier=Tier.GOLD,
            state=PersonState.PROVISIONAL,
            now=now,
        )
        azhe = _encrypt_person(
            cipher,
            dek,
            uid=scope.user_id,
            name="阿哲",
            tier=Tier.GOLD,
            state=PersonState.ACTIVE,
            now=now,
        )
        zhaokai_silver = _encrypt_person(
            cipher,
            dek,
            uid=scope.user_id,
            name="赵凯",
            tier=Tier.SILVER,
            state=PersonState.ACTIVE,
            now=now,
        )

        rec_xiaolu = _encrypt_record(
            cipher,
            dek,
            uid=scope.user_id,
            pid=xiaolu.id,
            title="小鹿饮食偏好",
            body="小鹿不吃香菜，最近在戒冰饮",
            now=now,
        )
        fact_xl_1 = _encrypt_fact(
            cipher,
            dek,
            uid=scope.user_id,
            pid=xiaolu.id,
            rid=rec_xiaolu.id,
            content="不吃香菜",
            ftype=FactType.TABOO,
            status=FactStatus.PENDING,
            confidence=0.93,
            pending_reason=PendingReason.NEW_PERSON,
            now=now,
        )
        fact_xl_2 = _encrypt_fact(
            cipher,
            dek,
            uid=scope.user_id,
            pid=xiaolu.id,
            rid=rec_xiaolu.id,
            content="最近在戒冰饮",
            ftype=FactType.PREFERENCE,
            status=FactStatus.PENDING,
            confidence=0.62,  # lower confidence but backed by an OPEN InboxItemRow!
            pending_reason=PendingReason.LOW_CONFIDENCE,
            now=now,
        )
        inbox_xl_id = new_id()
        inbox_xl = InboxItemRow(
            id=inbox_xl_id,
            user_id=scope.user_id,
            person_id=xiaolu.id,
            record_id=rec_xiaolu.id,
            kind=InboxItemKind.FACT_CONFIRM.value,
            status=InboxItemStatus.OPEN.value,
            fact_ids=[fact_xl_1.id, fact_xl_2.id],
            candidate_person_ids=[xiaolu.id],
            payload_enc=cipher.encrypt_json(
                dek,
                {"summary": "小鹿饮食核对"},
                user_id=scope.user_id,
                table="inbox_items",
                column="payload_enc",
                row_id=inbox_xl_id,
            ),
            created_at=now,
        )

        rec_azhe = _encrypt_record(
            cipher,
            dek,
            uid=scope.user_id,
            pid=azhe.id,
            title="阿哲生日备忘",
            body="阿哲生日是公历1月15日",
            now=now,
        )
        fact_azhe_bday = _encrypt_fact(
            cipher,
            dek,
            uid=scope.user_id,
            pid=azhe.id,
            rid=rec_azhe.id,
            content="生日是公历1月15日",
            ftype=FactType.DATE,
            status=FactStatus.PENDING,
            confidence=1.0,
            pending_reason=PendingReason.DATE_OR_PROMISE,
            trigger_date=date(2027, 1, 15),
            now=now,
        )
        rem_azhe_id = new_id()
        rem_azhe = ReminderRow(
            id=rem_azhe_id,
            user_id=scope.user_id,
            person_id=azhe.id,
            fact_id=fact_azhe_bday.id,
            title_enc=cipher.encrypt_str(
                dek,
                "阿哲生日",
                user_id=scope.user_id,
                table="reminders",
                column="title_enc",
                row_id=rem_azhe_id,
            ),
            rule=ReminderRule.YEARLY.value,
            target_month=1,
            target_day=15,
            status=ReminderStatus.PROPOSED.value,
            next_fire_at=datetime(2027, 1, 15, 1, 0, tzinfo=UTC),
            created_at=now,
            updated_at=now,
        )

        # Silver contact with both confirmed & high-confidence pending facts -> MUST NEVER leak in global!
        rec_silver = _encrypt_record(
            cipher,
            dek,
            uid=scope.user_id,
            pid=zhaokai_silver.id,
            title="赵凯欠款铁证",
            body="赵凯借款1800元逾期未还",
            now=now,
        )
        fact_silver_conf = _encrypt_fact(
            cipher,
            dek,
            uid=scope.user_id,
            pid=zhaokai_silver.id,
            rid=rec_silver.id,
            content="借款1800元逾期未还",
            ftype=FactType.EVENT,
            status=FactStatus.CONFIRMED,
            confidence=0.99,
            pending_reason=None,
            now=now,
        )
        fact_silver_pend = _encrypt_fact(
            cipher,
            dek,
            uid=scope.user_id,
            pid=zhaokai_silver.id,
            rid=rec_silver.id,
            content="银箭待确认水电差额312元",
            ftype=FactType.NOTE,
            status=FactStatus.PENDING,
            confidence=0.99,
            pending_reason=PendingReason.LOW_CONFIDENCE,
            now=now,
        )

        global_anchor_id = new_id()
        async with db.user_session(scope) as sess:
            sess.add_all([xiaolu, azhe, zhaokai_silver])
            await sess.flush()
            sess.add_all([rec_xiaolu, rec_azhe, rec_silver])
            await sess.flush()
            sess.add_all([fact_xl_1, fact_xl_2, fact_azhe_bday, fact_silver_conf, fact_silver_pend])
            await sess.flush()
            sess.add_all([inbox_xl, rem_azhe])
            await sess.flush()

            cb = ContextBuilder(cipher)
            global_ctx = await cb.build_global(
                sess,
                user_scope=scope,
                global_anchor_id=global_anchor_id,
                dek=dek,
                user_message="下周想约小鹿和阿哲出来聚一下，吃什么、喝点啥比较合适？",
            )

            # Both Xiaolu's pending dietary facts and Azhe's 1.0-confidence pending birthday are recalled!
            assert "不吃香菜" in global_ctx.memguard_markdown
            assert "最近在戒冰饮" in global_ctx.memguard_markdown
            assert "公历1月15日" in global_ctx.memguard_markdown
            assert "[新记待核对]" in global_ctx.memguard_markdown
            assert rec_xiaolu.id in global_ctx.allowed_record_ids
            assert rec_azhe.id in global_ctx.allowed_record_ids

            # 100% Silver exclusion in global scope!
            assert global_ctx.contains_silver_context is False
            assert "赵凯" not in global_ctx.memguard_markdown
            assert "1800" not in global_ctx.memguard_markdown
            assert "312" not in global_ctx.memguard_markdown
            assert rec_silver.id not in global_ctx.allowed_record_ids

            # Single-person ContextBuilder on Azhe also recalls his pending birthday with `[新记待核对]`
            azhe_ctx = await cb.build(
                sess,
                scope=PersonScope(user_id=scope.user_id, person_id=azhe.id),
                dek=dek,
                user_message="阿哲生日是哪天？",
            )
            assert "公历1月15日" in azhe_ctx.memguard_markdown
            assert "[新记待核对]" in azhe_ctx.memguard_markdown
            assert rec_azhe.id in azhe_ctx.allowed_record_ids

            # Locked Silver vault exclusion: when app_lock_enabled=True, even include_silver=True is blocked!
            pref = await sess.get(UserPreferenceRow, scope.user_id)
            assert pref is not None
            pref.app_lock_enabled = True
            await sess.flush()

            locked_ctx = await cb.build_global(
                sess,
                user_scope=scope,
                global_anchor_id=global_anchor_id,
                dek=dek,
                user_message="谁欠我1800元？",
                include_silver=True,
            )
            assert locked_ctx.contains_silver_context is False
            assert "赵凯" not in locked_ctx.memguard_markdown
            assert rec_silver.id not in locked_ctx.allowed_record_ids
    finally:
        await db.dispose()


# ============================================================================
# 2. Part II #36: Block Silent `_execute_inline_writeback` on Advice/Questions
# ============================================================================


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        # Clip 5 exact planning-advice question (with `还给` inside subordinate clause) -> MUST BE FALSE!
        (
            "艾丘比特，我下周想约小鹿和阿哲一块出来聚一下，顺便把那台胶片相机还给阿哲，你帮我想想吃什么、喝点啥，或者安排个什么地方待会儿比较合适呀？",
            False,
        ),
        # ASR spoken variant without trailing `?` -> MUST STILL BE FALSE!
        (
            "艾丘比特，我下周想约小鹿和阿哲一块出来聚一下，顺便把那台胶片相机还给阿哲，你帮我想想吃什么、喝点啥，或者安排个什么地方待会儿比较合适呀。",
            False,
        ),
        ("周末想约小鹿和阿哲吃饭，吃什么、喝点啥比较合适", False),
        ("下周阿哲过生日我想送他胶片，送什么型号比较好？", False),
        ("顺便把书还给她，怎么安排见面地方有什么建议", False),
        ("阿哲刚发微信说周末还我相机，我怎么回他比较自然？", False),
        ("下周团建去哪玩比较好", False),
        # Explicit memory-write command inside a question turn -> MUST BE TRUE!
        ("帮我记一下，小鹿不吃香菜，另外下周请她吃什么比较合适？", True),
        ("顺便记一笔，阿哲生日是1月15日，送什么礼物好？", True),
        ("记到手帐里：小鹿最近在戒冰饮。那我们喝点啥？", True),
    ],
)
def test_part2_36a_should_writeback_blocks_interrogative_and_advice_turns(
    message: str,
    expected: bool,
) -> None:
    assert should_writeback_chat_message(message) is expected


class _StubCompanionAndExtractGateway:
    def __init__(self) -> None:
        self.extract_calls = 0

    async def generate_companion_reply(
        self,
        *,
        scope: UserScope,
        payload: CompanionChatInput,
        session: Any = None,
    ) -> tuple[CompanionChatOutput, str, str]:
        del scope, payload, session
        return (
            CompanionChatOutput(
                reply_text="可以约在安静的云南菜小馆，点热普洱照顾小鹿戒冰饮。",
                whisper_note="记得避开香菜。",
                cited_record_ids=[],
                has_unrecorded_gap=False,
                alternative_perspectives=[],
                actionable_suggestions=["下周咱们三个出来吃顿热乎晚饭聚聚呀～"],
            ),
            "test_v1",
            "stub",
        )

    async def extract_record(
        self,
        *,
        scope: UserScope,
        payload: ExtractRecordInput,
        session: Any = None,
    ) -> tuple[ExtractRecordOutput, str, str]:
        del scope, session
        self.extract_calls += 1
        by_name = {kp.display_name: kp.person_id for kp in payload.known_persons}
        facts: list[ExtractedFactItem] = []
        if "小鹿" in payload.text and "不吃香菜" in payload.text:
            facts.append(
                ExtractedFactItem(
                    person_mention="小鹿",
                    person_id=by_name.get("小鹿"),
                    fact_type=FactType.TABOO,
                    polarity=Polarity.NEGATIVE,
                    title="忌口香菜",
                    content="小鹿不吃香菜",
                    confidence=0.95,
                )
            )
        if "阿哲" in payload.text and "洗胶片" in payload.text:
            facts.append(
                ExtractedFactItem(
                    person_mention="阿哲",
                    person_id=by_name.get("阿哲"),
                    fact_type=FactType.PROMISE,
                    polarity=Polarity.POSITIVE,
                    title="约定洗胶片",
                    content="和阿哲约定下周六一起去洗胶片",
                    trigger_date="2027-01-09",
                    confidence=0.94,
                )
            )
        candidates = [
            ExtractedPersonCandidate(
                mention=name,
                matched_person_id=pid,
                candidate_person_ids=[pid],
                confidence=0.98,
            )
            for name, pid in by_name.items()
            if name in payload.text
        ]
        return ExtractRecordOutput(persons=candidates, facts=facts), "extract_v1", "stub"


async def test_part2_36b_inline_writeback_skips_clip5_advice_and_enforces_gate_policy_on_multi_person(
    tmp_path: Path,
) -> None:
    """Clip 5 creates ZERO writeback pollution; explicit multi-person writeback attributes per-person and enforces `decide_chat_writeback_gate`."""
    stub_gw = _StubCompanionAndExtractGateway()
    container, db, clock, scope, dek = await _make_test_env(tmp_path, gateway=stub_gw)
    try:
        now = clock.now()
        xiaolu = _encrypt_person(container.cipher, dek, uid=scope.user_id, name="小鹿", now=now)
        azhe = _encrypt_person(container.cipher, dek, uid=scope.user_id, name="阿哲", now=now)
        async with db.user_session(scope) as sess:
            sess.add_all([xiaolu, azhe])

        svc = CompanionService(container, model_gateway=stub_gw)  # type: ignore[arg-type]

        # 1. Clip 5 consultation turn -> ZERO extract calls, ZERO records/facts created!
        clip5_turn = await svc.send_global_message_json(
            user_scope=scope,
            message="艾丘比特，我下周想约小鹿和阿哲一块出来聚一下，顺便把那台胶片相机还给阿哲，你帮我想想吃什么、喝点啥，或者安排个什么地方待会儿比较合适呀？",
            idem_key="clip5-no-wb",
            idem_path="/v1/companion/global/chat/messages",
        )
        assert clip5_turn.writeback_facts == []
        assert stub_gw.extract_calls == 0
        async with db.user_session(scope) as sess:
            all_facts_after_clip5 = list(
                (await sess.scalars(select(FactRow).where(FactRow.user_id == scope.user_id))).all()
            )
            assert all_facts_after_clip5 == []

        # 2. Explicit multi-person memory command in Global Cupid -> attributes each fact to its own person
        #    AND respects `decide_chat_writeback_gate` (multi-person / PROMISE -> PENDING, never blindly CONFIRMED!)
        explicit_turn = await svc.send_global_message_json(
            user_scope=scope,
            message="顺便记一笔：小鹿不吃香菜，另外和阿哲约定下周六一起去洗胶片。",
            idem_key="explicit-multi-wb",
            idem_path="/v1/companion/global/chat/messages",
        )
        assert stub_gw.extract_calls == 1
        assert len(explicit_turn.writeback_facts) == 2

        by_pid = {item.person_id: item for item in explicit_turn.writeback_facts}
        assert set(by_pid.keys()) == {xiaolu.id, azhe.id}
        assert "香菜" in by_pid[xiaolu.id].content
        assert by_pid[xiaolu.id].person_name == "小鹿"
        assert "洗胶片" in by_pid[azhe.id].content
        assert by_pid[azhe.id].person_name == "阿哲"
        # GatePolicy invariant: multi_person in unlocked global chat + PROMISE MUST be PENDING, not CONFIRMED!
        assert by_pid[xiaolu.id].status == FactStatus.PENDING.value
        assert by_pid[azhe.id].status == FactStatus.PENDING.value
    finally:
        await db.dispose()


# ============================================================================
# 3. Part II #18 (Cupid half), #33, #34 & LivingPageService Consumer Polish
# ============================================================================


async def test_part2_18_33_34_trigger_date_surprise_guardrail_and_phantom_citation_filter(
    tmp_path: Path,
) -> None:
    """Verify `FactRow.trigger_date` is preserved alongside `happened_on`, secret-surprise guardrail is appended, and phantom/archived/deleted citations are blocked."""
    container, db, clock, scope, dek = await _make_test_env(tmp_path)
    try:
        now = clock.now()
        cipher = container.cipher

        azhe = _encrypt_person(cipher, dek, uid=scope.user_id, name="阿哲", now=now)
        phantom_owner = _encrypt_person(
            cipher,
            dek,
            uid=scope.user_id,
            name="复古胶片相机的主人",
            state=PersonState.PROVISIONAL,
            now=now,
        )
        archived_friend = _encrypt_person(
            cipher,
            dek,
            uid=scope.user_id,
            name="老王",
            state=PersonState.ARCHIVED,
            archived_at=now,
            now=now,
        )
        deleted_friend = _encrypt_person(
            cipher,
            dek,
            uid=scope.user_id,
            name="已删好友",
            deleted_at=now,
            now=now,
        )

        # Record captured on 2027-01-01, targeting surprise party on 2027-01-09!
        rec_surprise = _encrypt_record(
            cipher,
            dek,
            uid=scope.user_id,
            pid=azhe.id,
            title="秘密庆生筹备",
            body="下周六偷偷给阿哲准备生日惊喜蛋糕，千万别说漏嘴",
            happened_on=date(2027, 1, 1),
            now=now,
        )
        fact_surprise = _encrypt_fact(
            cipher,
            dek,
            uid=scope.user_id,
            pid=azhe.id,
            rid=rec_surprise.id,
            content="下周六偷偷给阿哲办生日惊喜小聚，保密别说漏嘴",
            ftype=FactType.DATE,
            status=FactStatus.CONFIRMED,
            confidence=0.98,
            pending_reason=None,
            trigger_date=date(2027, 1, 9),
            now=now,
        )

        rec_phantom = _encrypt_record(
            cipher,
            dek,
            uid=scope.user_id,
            pid=phantom_owner.id,
            title="借相机语音",
            body="借了一台复古胶片相机",
            now=now,
        )
        rec_archived = _encrypt_record(
            cipher,
            dek,
            uid=scope.user_id,
            pid=archived_friend.id,
            title="旧记录",
            body="归档人物记录",
            now=now,
        )
        rec_deleted_p = _encrypt_record(
            cipher,
            dek,
            uid=scope.user_id,
            pid=deleted_friend.id,
            title="已删人物记录",
            body="已删人物内容",
            now=now,
        )

        async with db.user_session(scope) as sess:
            sess.add_all([azhe, phantom_owner, archived_friend, deleted_friend])
            await sess.flush()
            sess.add_all([rec_surprise, rec_phantom, rec_archived, rec_deleted_p])
            await sess.flush()
            sess.add(fact_surprise)
            await sess.flush()

            cb = ContextBuilder(cipher)
            g_ctx = await cb.build_global(
                sess,
                user_scope=scope,
                global_anchor_id=new_id(),
                dek=dek,
                user_message="下周六约阿哲出来怎么发微信邀约？",
            )
            p_ctx = await cb.build(
                sess,
                scope=PersonScope(user_id=scope.user_id, person_id=azhe.id),
                dek=dek,
                user_message="下周六约阿哲出来怎么发微信邀约？",
            )

        # #18 (Cupid half): Both 2027-01-01 AND "计划/目标日期: 2027-01-09" must surface in both global & single-person!
        assert "计划/目标日期: 2027-01-09" in g_ctx.memguard_markdown
        assert "2027-01-01" in g_ctx.memguard_markdown
        assert "计划/目标日期: 2027-01-09" in p_ctx.memguard_markdown
        assert "2027-01-01" in p_ctx.memguard_markdown

        # #33: Secret-surprise confidentiality guardrail appended in context block!
        expected_guardrail = (
            "[⚠️保密惊喜：向当事人起草群发/邀约微信话术时严禁剧透此惊喜或提及秘密筹备细节]"
        )
        assert expected_guardrail in g_ctx.memguard_markdown
        assert expected_guardrail in p_ctx.memguard_markdown

        # #34: Phantom descriptor (`…的主人`), archived, and deleted persons blocked from context & citations!
        from mindweave.modules.companion.domain.citation_processor import (
            is_phantom_citation_person,
        )

        assert is_phantom_citation_person("复古胶片相机的主人") is True
        assert is_phantom_citation_person("阿哲") is False
        assert is_phantom_citation_person("阿哲", person_archived=True) is True
        assert is_phantom_citation_person("阿哲", person_deleted=True) is True

        assert rec_phantom.id not in g_ctx.allowed_record_ids
        assert rec_archived.id not in g_ctx.allowed_record_ids
        assert rec_deleted_p.id not in g_ctx.allowed_record_ids
        assert "复古胶片相机的主人" not in g_ctx.memguard_markdown

        # Domain citation processor & CompanionService._hydrate_citations also drop phantom/archived/deleted citations
        cit_summary = process_complete_citations(
            f"下周六约阿哲 [rec_{rec_surprise.id}]，顺便还相机 [rec_{rec_phantom.id}]。",
            allowed_record_ids={rec_surprise.id, rec_phantom.id},
            phantom_record_ids={rec_phantom.id},
        )
        assert [c.record_id for c in cit_summary.citations] == [rec_surprise.id]

        svc = CompanionService(container)
        hydrated = svc._hydrate_citations(
            [
                VerifiedCitation(index=1, record_id=rec_surprise.id),
                VerifiedCitation(index=2, record_id=rec_phantom.id),
            ],
            {
                rec_surprise.id: CitationRecordMeta(
                    record_id=rec_surprise.id,
                    kind="voice",
                    title="阿哲 · 秘密庆生筹备",
                    snippet="生日惊喜",
                    person_id=azhe.id,
                    person_name="阿哲",
                ),
                rec_phantom.id: CitationRecordMeta(
                    record_id=rec_phantom.id,
                    kind="voice",
                    title="复古胶片相机的主人 · 借相机语音",
                    snippet="借相机",
                    person_id=phantom_owner.id,
                    person_name="复古胶片相机的主人",
                ),
            },
        )
        assert [h.material_id for h in hydrated] == [rec_surprise.id]
        assert all(
            "的主人" not in (h.person_name or "") and "的主人" not in h.title for h in hydrated
        )
    finally:
        await db.dispose()


async def test_part2_living_page_service_polishes_robotic_person_tag_and_double_colon_arc(
    tmp_path: Path,
) -> None:
    """`LivingPageService` replaces robotic `'手帐人物'` and `'如：标题：正文；'` with warm consumer `'朋友'` prose."""
    container, db, clock, scope, dek = await _make_test_env(tmp_path)
    try:
        now = clock.now()
        cipher = container.cipher
        xiaolu = _encrypt_person(
            cipher,
            dek,
            uid=scope.user_id,
            name="小鹿",
            role_tag="手帐人物",
            tier=Tier.GOLD,
            now=now,
        )
        rec = _encrypt_record(
            cipher,
            dek,
            uid=scope.user_id,
            pid=xiaolu.id,
            title="猫咖下午茶",
            body="周末一起去猫咖撸橘猫；聊了新工作近况；",
            now=now,
        )
        async with db.user_session(scope) as sess:
            sess.add_all([xiaolu, rec])

        lp_svc = LivingPageService(container)
        page_dto = await lp_svc.get_person_living_page(scope=scope, person_id=xiaolu.id)

        assert "手帐人物" not in page_dto.relationship_arc
        assert "手帐人物" not in page_dto.markdown
        assert all("手帐人物" not in g for g in page_dto.epistemic_gaps)
        assert "是你的朋友" in page_dto.relationship_arc
        assert "如：猫咖下午茶：" not in page_dto.relationship_arc
        assert "；）" not in page_dto.relationship_arc
    finally:
        await db.dispose()
