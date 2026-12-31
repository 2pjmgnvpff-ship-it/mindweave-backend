"""Track 2 Holistic Fusion Unit Tests: Pure-Domain Forget Matcher, Collateral-Wipe & Service Hardening,
Organ-2 Ephemeral Sandbox (Sync + Stream + Prefill + Taboo Visibility), Robotic Prefix Output Guard,
W4A16 ATEM First-Turn Stopping Criteria, and Canonical 银箭 Terminology.
"""

from __future__ import annotations

import ast
import json
import sqlite3
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import UUID

import httpx
import pytest
from ml.lora.export_cupid_4bit_g4 import (
    _build_atem_stopping_criteria_list,
    truncate_atem_first_turn_output,
)
from sqlalchemy import Table, event, select
from sqlalchemy.dialects.postgresql import ARRAY as PG_ARRAY
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.types import ARRAY as SQLA_ARRAY

from mindweave.ai.adapters.base import AdapterCallRequest, AdapterCallResponse
from mindweave.ai.adapters.openai_compatible import OpenAICompatibleAdapter
from mindweave.ai.gateway import ModelGateway, _build_ephemeral_payload_sandbox
from mindweave.ai.schemas.contracts import (
    CompanionChatInput,
    CompanionChatOutput,
    ContextFactItem,
    ContextMaterialItem,
)
from mindweave.core.clock import ManualClock
from mindweave.core.config import Settings
from mindweave.core.crypto import EnvelopeCipher, EnvKekProvider
from mindweave.core.dependencies import AppContainer
from mindweave.core.idempotency import IdempotencyService
from mindweave.core.ids import new_id
from mindweave.core.orm import (
    BackgroundJobRow,
    Base,
    CaptureRow,
    ChatCitationRow,
    ChatMessageRow,
    ChatThreadRow,
    ExportJobRow,
    FactRow,
    IdempotencyKeyRow,
    InboxItemRow,
    PersonAliasRow,
    PersonRow,
    ProactiveSparkRow,
    RecordRow,
    ReminderRow,
    SocialCircleRow,
    UserKeyRow,
    UserRow,
)
from mindweave.core.ratelimit import QuotaService, TokenBucketRateLimiter
from mindweave.core.security import TokenService
from mindweave.core.storage import LocalEncryptedBlobStore
from mindweave.modules.companion.application.dto import CompanionForgetRequest
from mindweave.modules.companion.application.forget_service import CompanionForgetService
from mindweave.modules.companion.domain.agent_tools import _is_pure_practical_slice
from mindweave.modules.companion.domain.atem_protocol import AtemToolCall
from mindweave.modules.companion.domain.output_guard import (
    sanitize_companion_output,
    sanitize_text,
)
from mindweave.modules.memory.domain.forget_matcher import (
    ForgetScrubMatcher,
    _extract_json_string_values,
)
from mindweave.modules.memory.infra import forget_provenance
from mindweave.modules.memory.infra.forget_provenance import (
    scrub_forgotten_provenance_in_session,
)
from mindweave.shared.enums import FactType, Tier
from mindweave.shared.events import EventBus
from mindweave.shared.scopes import UserScope
from mindweave.workers.ports import (
    TASK_BUILD_EXPORT_ARCHIVE,
    TASK_SUMMARIZE_THREAD,
    TASK_WRITEBACK_CHAT_FACTS,
)

REPO_ROOT = Path(__file__).resolve().parents[2]


# ============================================================================
# SQLite In-Memory Harness for Forget Provenance & Service Tests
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


@event.listens_for(InboxItemRow, "load")
def _decode_sqlite_inbox_arrays(target: InboxItemRow, _context: Any) -> None:
    if isinstance(target.fact_ids, str):
        target.fact_ids = [UUID(x) for x in json.loads(target.fact_ids)]
    if isinstance(target.candidate_person_ids, str):
        target.candidate_person_ids = [UUID(x) for x in json.loads(target.candidate_person_ids)]


@event.listens_for(ChatMessageRow, "load")
def _decode_sqlite_chat_arrays(target: ChatMessageRow, _context: Any) -> None:
    if isinstance(target.referenced_record_ids, str):
        target.referenced_record_ids = [UUID(x) for x in json.loads(target.referenced_record_ids)]


@event.listens_for(SocialCircleRow, "load")
def _decode_sqlite_circle_arrays(target: SocialCircleRow, _context: Any) -> None:
    if isinstance(target.member_person_ids, str):
        target.member_person_ids = [UUID(x) for x in json.loads(target.member_person_ids)]


@event.listens_for(ProactiveSparkRow, "load")
def _decode_sqlite_spark_arrays(target: ProactiveSparkRow, _context: Any) -> None:
    if isinstance(target.source_record_ids, str):
        target.source_record_ids = [UUID(x) for x in json.loads(target.source_record_ids)]


@event.listens_for(ReminderRow, "load")
def _decode_sqlite_reminder_arrays(target: ReminderRow, _context: Any) -> None:
    if isinstance(target.lead_days, str):
        target.lead_days = json.loads(target.lead_days)


_FORGET_SQLITE_TABLES: tuple[Table, ...] = (
    UserRow.__table__,  # type: ignore[assignment]
    BackgroundJobRow.__table__,
    UserKeyRow.__table__,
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
    SocialCircleRow.__table__,
    ProactiveSparkRow.__table__,
    ExportJobRow.__table__,
    IdempotencyKeyRow.__table__,
)


class _SqliteDb:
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
                    sync_conn, tables=list(_FORGET_SQLITE_TABLES)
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


def _make_container(
    tmp_path: Path,
    db: _SqliteDb,
    *,
    storage: Any | None = None,
) -> AppContainer:
    settings = Settings(
        _env_file=None,
        environment="test",
        kek_hex="cd" * 32,
        jwt_secret="s" * 40,
        blob_storage_dir=tmp_path / "blobs",
        ai_primary_provider="fake",
        ai_fallback_provider="none",
    )
    kek = EnvKekProvider(kek_hex=settings.kek_hex, kek_id=settings.kek_id)
    cipher = EnvelopeCipher(kek)
    clock = ManualClock(datetime(2026, 12, 30, 10, 0, 0, tzinfo=UTC))
    blob_store = storage or LocalEncryptedBlobStore(settings.blob_storage_dir, cipher)
    return AppContainer(
        settings=settings,
        db=db,  # type: ignore[arg-type]
        cipher=cipher,
        storage=blob_store,
        tokens=TokenService(
            secret=settings.jwt_secret,
            issuer=settings.jwt_issuer,
            access_ttl_seconds=settings.access_token_ttl_seconds,
            reauth_ttl_seconds=settings.reauth_token_ttl_seconds,
        ),
        idempotency=IdempotencyService(clock, cipher=cipher),
        rate_limiter=TokenBucketRateLimiter(),
        quotas=QuotaService(clock),
        events=EventBus(),
        clock=clock,
    )


# ============================================================================
# 1. Pure-Domain ForgetScrubMatcher & _extract_json_string_values Tests
# ============================================================================


def test_forget_matcher_module_domain_purity_and_reexports() -> None:
    matcher_path = (
        REPO_ROOT / "src" / "mindweave" / "modules" / "memory" / "domain" / "forget_matcher.py"
    )
    tree = ast.parse(matcher_path.read_text(encoding="utf-8"))
    forbidden_roots = {"fastapi", "sqlalchemy", "httpx", "asyncpg", "google"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".", 1)[0]
                assert root not in forbidden_roots
        elif isinstance(node, ast.ImportFrom) and node.module:
            root = node.module.split(".", 1)[0]
            assert root not in forbidden_roots
            assert not node.module.startswith("mindweave.core.orm")
            assert not node.module.startswith("mindweave.core.db")
            assert not node.module.startswith("mindweave.core.dependencies")

    # Backward-compatible re-exports on forget_provenance
    assert forget_provenance.ForgetScrubMatcher is ForgetScrubMatcher
    assert forget_provenance._extract_json_string_values is _extract_json_string_values


def test_extract_json_string_values_skips_dict_keys_and_prevents_collateral_match() -> None:
    sample_payload: dict[str, Any] = {
        "title": "周六去西湖划船",
        "summary": "和阿泽在湖边喝桂花拿铁",
        "content": "约好了下次带胶片机",
        "status": "pending",
        "personName": "阿泽",
        "factType": "event",
        "pendingReason": "needs_confirmation",
        "count": 3,
        "flag": True,
        "splits": [
            {
                "title": "排练室调音",
                "summary": "贝斯换了新琴弦",
                "content": "周四晚八点集合",
                "status": "confirmed",
            }
        ],
    }
    extracted = _extract_json_string_values(sample_payload)
    assert "周六去西湖划船" in extracted
    assert "贝斯换了新琴弦" in extracted
    for schema_key in (
        "title",
        "summary",
        "content",
        "status",
        "personName",
        "factType",
        "pendingReason",
    ):
        matcher = ForgetScrubMatcher.from_phrases(explicit_phrases=(schema_key,))
        assert not matcher.matches_text(extracted), (
            f"JSON key {schema_key!r} leaked into extracted values: {extracted!r}"
        )


@pytest.mark.asyncio
async def test_forget_provenance_json_key_topics_never_collaterally_wipe_captures_or_inbox(
    tmp_path: Path,
) -> None:
    db = _SqliteDb()
    await db.init_schema()
    try:
        container = _make_container(tmp_path, db)
        now = container.clock.now()
        uid = new_id()
        scope = UserScope(uid)
        wrapped, kek_id = container.cipher.generate_wrapped_dek(uid)
        dek = container.cipher.load_dek(user_id=uid, wrapped_dek=wrapped, kek_id=kek_id)
        pid = new_id()
        cap_id = new_id()
        inbox_id = new_id()
        exp_id = new_id()

        async with db.system_session() as s:
            s.add(UserRow(id=uid, status="active", created_at=now, updated_at=now))
            await s.flush()
            s.add(UserKeyRow(user_id=uid, wrapped_dek=wrapped, kek_id=kek_id, created_at=now))
            s.add(
                PersonRow(
                    id=pid,
                    user_id=uid,
                    tier="gold",
                    rank="i",
                    display_name_enc=container.cipher.encrypt_str(
                        dek,
                        "阿泽",
                        user_id=uid,
                        table="persons",
                        column="display_name_enc",
                        row_id=pid,
                    ),
                    monogram="泽",
                    created_at=now,
                    updated_at=now,
                )
            )
            await s.flush()
            s.add(
                CaptureRow(
                    id=cap_id,
                    user_id=uid,
                    scoped_person_id=pid,
                    source="text",
                    route_mode="current",
                    status="completed",
                    idempotency_key=f"cap-{cap_id}",
                    raw_text_enc=container.cipher.encrypt_str(
                        dek,
                        "阿泽周六约去公园散步",
                        user_id=uid,
                        table="captures",
                        column="raw_text_enc",
                        row_id=cap_id,
                    ),
                    splits_summary_enc=container.cipher.encrypt_json(
                        dek,
                        {
                            "splits": [
                                {
                                    "title": "公园散步",
                                    "summary": "周六下午去公园吹风",
                                    "content": "带两杯热美式",
                                    "status": "archived",
                                }
                            ]
                        },
                        user_id=uid,
                        table="captures",
                        column="splits_summary_enc",
                        row_id=cap_id,
                    ),
                    created_at=now,
                )
            )
            await s.flush()
            s.add(
                InboxItemRow(
                    id=inbox_id,
                    user_id=uid,
                    capture_id=cap_id,
                    person_id=pid,
                    kind="pending_confirmation",
                    status="open",
                    payload_enc=container.cipher.encrypt_json(
                        dek,
                        {
                            "title": "待确认手帐卡片",
                            "summary": "阿泽喜欢深烘豆",
                            "content": "周日手冲",
                            "status": "open",
                            "personName": "阿泽",
                            "factType": "preference",
                            "pendingReason": "ambiguous_person",
                        },
                        user_id=uid,
                        table="inbox_items",
                        column="payload_enc",
                        row_id=inbox_id,
                    ),
                    created_at=now,
                )
            )
            s.add(
                ExportJobRow(
                    id=exp_id,
                    user_id=uid,
                    status="ready",
                    archive_object_key="exports/keep-me.zip",
                    created_at=now,
                )
            )

        # Forgetting JSON schema key names ("title", "summary", "content", "status") MUST match 0 items!
        for key_topic in ("title", "summary", "content", "status"):
            async with db.user_session(scope) as sess:
                stats = await scrub_forgotten_provenance_in_session(
                    sess,
                    cipher=container.cipher,
                    dek=dek,
                    scope=scope,
                    topic_query=key_topic,
                    dry_run=False,
                    hard_scrub_ciphertexts=True,
                    now=now,
                )
                assert stats.total_affected_count == 0, f"Key {key_topic!r} caused collateral wipe!"
                assert stats.deleted_blob_keys == ()

        async with db.user_session(scope) as sess:
            cap_row = await sess.get(CaptureRow, cap_id)
            assert cap_row is not None and cap_row.splits_summary_enc is not None
            assert await sess.get(InboxItemRow, inbox_id) is not None
            exp_row = await sess.get(ExportJobRow, exp_id)
            assert exp_row is not None and exp_row.status == "ready"
            assert exp_row.archive_object_key == "exports/keep-me.zip"

        # Forgetting an actual value inside InboxItemRow ("深烘豆") DOES delete that inbox row
        async with db.user_session(scope) as sess:
            hit_stats = await scrub_forgotten_provenance_in_session(
                sess,
                cipher=container.cipher,
                dek=dek,
                scope=scope,
                topic_query="深烘豆",
                dry_run=False,
                hard_scrub_ciphertexts=True,
                now=now,
            )
            assert hit_stats.scrubbed_inbox_count == 1
            assert hit_stats.total_affected_count >= 1
            assert "exports/keep-me.zip" in hit_stats.deleted_blob_keys

        async with db.user_session(scope) as sess:
            assert await sess.get(InboxItemRow, inbox_id) is None
            exp_after = await sess.get(ExportJobRow, exp_id)
            assert exp_after is not None and exp_after.status == "expired"
    finally:
        await db.dispose()


# ============================================================================
# 2. CompanionForgetService: 0-Match Non-Destructive, Person Scoping & Blob Isolation
# ============================================================================


class _FlakyBlobStorage:
    def __init__(self, fail_keys: set[str]) -> None:
        self._fail_keys = fail_keys
        self.attempted_keys: list[str] = []
        self.deleted_keys: list[str] = []

    async def delete_object(self, *, object_key: str) -> None:
        self.attempted_keys.append(object_key)
        if object_key in self._fail_keys:
            raise RuntimeError(f"Transient storage error deleting {object_key}")
        self.deleted_keys.append(object_key)


@pytest.mark.asyncio
async def test_forget_service_zero_match_non_destructive_person_scoping_and_blob_isolation(
    tmp_path: Path,
) -> None:
    db = _SqliteDb()
    await db.init_schema()
    try:
        flaky_storage = _FlakyBlobStorage(fail_keys={"media/fail-blob-1.bin"})
        container = _make_container(tmp_path, db, storage=flaky_storage)
        now = container.clock.now()
        uid = new_id()
        scope = UserScope(uid)
        wrapped, kek_id = container.cipher.generate_wrapped_dek(uid)
        dek = container.cipher.load_dek(user_id=uid, wrapped_dek=wrapped, kek_id=kek_id)
        pid_a = new_id()
        pid_b = new_id()
        rec_a1 = new_id()
        rec_a2 = new_id()
        exp_id = new_id()
        prior_idem_id = new_id()
        job_person_a = new_id()
        job_person_b = new_id()
        job_export = new_id()
        job_untagged = new_id()

        async with db.system_session() as s:
            s.add(UserRow(id=uid, status="active", created_at=now, updated_at=now))
            await s.flush()
            s.add(UserKeyRow(user_id=uid, wrapped_dek=wrapped, kek_id=kek_id, created_at=now))
            for pid, name, mono in ((pid_a, "林晚", "晚"), (pid_b, "老周", "周")):
                s.add(
                    PersonRow(
                        id=pid,
                        user_id=uid,
                        tier="gold",
                        rank="i",
                        display_name_enc=container.cipher.encrypt_str(
                            dek,
                            name,
                            user_id=uid,
                            table="persons",
                            column="display_name_enc",
                            row_id=pid,
                        ),
                        monogram=mono,
                        created_at=now,
                        updated_at=now,
                    )
                )
            await s.flush()
            for rid, blob_key, body in (
                (rec_a1, "media/fail-blob-1.bin", "星光密约一号备忘"),
                (rec_a2, "media/ok-blob-2.bin", "星光密约二号备忘"),
            ):
                s.add(
                    RecordRow(
                        id=rid,
                        user_id=uid,
                        person_id=pid_a,
                        kind="note",
                        title_enc=container.cipher.encrypt_str(
                            dek,
                            "星光密约",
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
                        media_object_key=blob_key,
                        created_at=now,
                        updated_at=now,
                    )
                )
            s.add(
                ExportJobRow(
                    id=exp_id,
                    user_id=uid,
                    status="ready",
                    archive_object_key="exports/archive-3.zip",
                    created_at=now,
                )
            )
            s.add(
                IdempotencyKeyRow(
                    id=prior_idem_id,
                    user_id=uid,
                    idem_key="prior-unrelated-idem",
                    method="POST",
                    path="/v1/captures",
                    request_hash="h" * 64,
                    status="completed",
                    response_status=200,
                    response_body={"ok": True},
                    expires_at=now + timedelta(hours=24),
                    created_at=now,
                )
            )
            s.add_all(
                [
                    BackgroundJobRow(
                        id=job_person_a,
                        user_id=uid,
                        task_name=TASK_SUMMARIZE_THREAD,
                        payload_json={"user_id": str(uid), "person_id": str(pid_a)},
                        status="queued",
                        run_at=now,
                        created_at=now,
                        updated_at=now,
                    ),
                    BackgroundJobRow(
                        id=job_person_b,
                        user_id=uid,
                        task_name=TASK_WRITEBACK_CHAT_FACTS,
                        payload_json={"user_id": str(uid), "person_id": str(pid_b)},
                        status="queued",
                        run_at=now,
                        created_at=now,
                        updated_at=now,
                    ),
                    BackgroundJobRow(
                        id=job_export,
                        user_id=uid,
                        task_name=TASK_BUILD_EXPORT_ARCHIVE,
                        payload_json={"user_id": str(uid), "export_id": str(exp_id)},
                        status="queued",
                        run_at=now,
                        created_at=now,
                        updated_at=now,
                    ),
                    BackgroundJobRow(
                        id=job_untagged,
                        user_id=uid,
                        task_name=TASK_SUMMARIZE_THREAD,
                        payload_json={"user_id": str(uid)},
                        status="queued",
                        run_at=now,
                        created_at=now,
                        updated_at=now,
                    ),
                ]
            )

        svc = CompanionForgetService(container)

        # Part A: 0-match real forget MUST leave ExportJobRow, prior IdempotencyKeyRow, and ALL queued jobs intact!
        zero_receipt = await svc.forget(
            scope=scope,
            req=CompanionForgetRequest(topic_query="绝对不存在的秘密词999", dry_run=False),
            idem_key="forget-zero-match-1",
            route_path="/v1/companion/forget",
        )
        assert zero_receipt.scrubbed_record_count == 0
        assert flaky_storage.attempted_keys == []

        async with db.system_session() as s:
            exp_after_zero = await s.get(ExportJobRow, exp_id)
            assert exp_after_zero is not None and exp_after_zero.status == "ready"
            assert await s.get(IdempotencyKeyRow, prior_idem_id) is not None
            remaining_jobs_zero = set((await s.scalars(select(BackgroundJobRow.id))).all())
            assert remaining_jobs_zero == {job_person_a, job_person_b, job_export, job_untagged}

        # Part B: Person-scoped real forget matching `pid_a`:
        # - Fails transiently on media/fail-blob-1.bin yet STILL deletes media/ok-blob-2.bin & exports/archive-3.zip!
        # - Cancels pid_a job, export job, and untagged legacy job, while PRESERVING unrelated pid_b job!
        hit_receipt = await svc.forget(
            scope=scope,
            req=CompanionForgetRequest(
                person_id=pid_a,
                topic_query="星光密约",
                dry_run=False,
            ),
            idem_key="forget-hit-person-a-1",
            route_path="/v1/companion/forget",
        )
        assert hit_receipt.scrubbed_record_count == 2
        assert "media/fail-blob-1.bin" in flaky_storage.attempted_keys
        assert "media/ok-blob-2.bin" in flaky_storage.deleted_keys
        assert "exports/archive-3.zip" in flaky_storage.deleted_keys

        async with db.system_session() as s:
            assert await s.get(IdempotencyKeyRow, prior_idem_id) is None
            exp_after_hit = await s.get(ExportJobRow, exp_id)
            assert exp_after_hit is not None and exp_after_hit.status == "expired"
            remaining_jobs_hit = set((await s.scalars(select(BackgroundJobRow.id))).all())
            assert remaining_jobs_hit == {job_person_b}
    finally:
        await db.dispose()


# ============================================================================
# 3. Gateway Ephemeral Payload Sandbox (Sync + Stream + Prefill + Taboo + Global)
# ============================================================================


def test_ephemeral_payload_sandbox_distinguishes_dietary_vs_boundary_taboo_and_global_attribution() -> (
    None
):
    rec_diet = new_id()
    rec_boundary = new_id()
    rec_global_b = new_id()
    person_a_id = new_id()

    payload_single = CompanionChatInput(
        person_id=person_a_id,
        person_name="阿泽",
        tier=Tier.GOLD,
        confirmed_facts=[
            ContextFactItem(
                record_id=rec_diet,
                fact_id=new_id(),
                fact_type=FactType.TABOO,
                content="对花生和海鲜严重过敏，千万别点",
            ),
            ContextFactItem(
                record_id=rec_boundary,
                fact_id=new_id(),
                fact_type=FactType.TABOO,
                content="千万别当众提他前任或者催他换工作",
            ),
        ],
        user_message="今天跟阿泽聊天怎么安慰他？",
    )
    sb_single = _build_ephemeral_payload_sandbox(payload_single, is_global_scope=False)
    slice_by_rec = {str(sl.record_id): sl for sl in sb_single._slices}

    diet_slice = slice_by_rec[str(rec_diet)]
    assert diet_slice.slot_key == "dietary::allergy"
    assert diet_slice.is_taboo_or_allergy is True
    assert _is_pure_practical_slice(diet_slice, sb_single._lookup_record(str(rec_diet))) is True

    boundary_slice = slice_by_rec[str(rec_boundary)]
    assert boundary_slice.slot_key == "boundary::taboo"
    assert boundary_slice.is_taboo_or_allergy is False
    assert (
        _is_pure_practical_slice(boundary_slice, sb_single._lookup_record(str(rec_boundary)))
        is False
    )

    # Emotional/non-dining memory.search MUST return the non-dietary boundary taboo (never hidden!)
    res_emotional = sb_single.execute_round(
        (
            AtemToolCall(
                call_id="c_emo",
                name="memory.search",
                arguments={"query": "前任 换工作", "include_practical_notes": False},
            ),
        )
    )
    res_blob = json.dumps(res_emotional[0][1], ensure_ascii=False)
    assert str(rec_boundary) in res_blob
    assert str(rec_diet) not in res_blob

    # Global scope preserves per-person attribution (explicit person_id or leading 【姓名】 prefix)
    global_anchor = new_id()
    payload_global = CompanionChatInput(
        person_id=global_anchor,
        person_name="全局友圈",
        tier=Tier.GOLD,
        is_global_scope=True,
        confirmed_facts=[
            ContextFactItem(
                record_id=rec_diet,
                fact_id=new_id(),
                fact_type=FactType.TABOO,
                content="【阿宁】对芒果轻度过敏",
            ),
            ContextFactItem(
                record_id=rec_global_b,
                fact_id=new_id(),
                fact_type=FactType.EVENT,
                content="【老周】上周去东北烧烤摊聚餐",
            ),
        ],
        referenced_materials=[
            ContextMaterialItem(
                record_id=rec_global_b,
                kind="note",
                title="烧烤聚餐",
                body="【老周】上周去东北烧烤摊聚餐",
            )
        ],
        user_message="周末组饭局要注意谁？",
    )
    sb_global = _build_ephemeral_payload_sandbox(payload_global, is_global_scope=True)
    rec_aning = sb_global._lookup_record(str(rec_diet))
    rec_laozhou = sb_global._lookup_record(str(rec_global_b))
    assert rec_aning is not None and rec_aning.person_name == "阿宁"
    assert rec_laozhou is not None and rec_laozhou.person_name == "老周"
    assert rec_aning.person_id != str(global_anchor)
    assert rec_laozhou.person_id != str(global_anchor)
    assert rec_aning.person_id != rec_laozhou.person_id


@pytest.mark.asyncio
async def test_gateway_ephemeral_sandbox_sync_and_stream_pass_force_user_channel_prefill_via_chat_template_kwargs() -> (
    None
):
    rec_id = new_id()
    person_id = new_id()
    scope = UserScope(new_id())
    payload = CompanionChatInput(
        person_id=person_id,
        person_name="阿泽",
        tier=Tier.GOLD,
        confirmed_facts=[
            ContextFactItem(
                record_id=rec_id,
                fact_id=new_id(),
                fact_type=FactType.TABOO,
                content="千万别催他换工作",
            )
        ],
        user_message="阿泽最近压力大，聊什么别踩雷？",
    )

    tool_wire = (
        "<|channel|>commentary\n我去翻一下阿泽手帐里的避雷提示。<|end|>\n"
        '<atem:function_calls>[{"id":"c1","name":"memory.search",'
        '"arguments":{"query":"换工作","include_practical_notes":false}}]</atem:function_calls>'
    )
    final_json = json.dumps(
        {
            "safety_flag": "normal",
            "reply_text": f"别催他换工作 [rec_{rec_id}]，今晚就轻松陪他吹吹晚风聊聊排练就好。",
            "cited_record_ids": [str(rec_id)],
            "has_unrecorded_gap": False,
            "alternative_perspectives": [],
            "actionable_suggestions": [],
        },
        ensure_ascii=False,
    )

    captured_http_bodies: list[dict[str, Any]] = []

    def _mock_lora_http(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        captured_http_bodies.append(body)
        msgs = body.get("messages") or []
        has_tool_result = any(m.get("role") == "tool" for m in msgs)
        is_stream = bool(body.get("stream"))
        if not has_tool_result:
            if is_stream:
                sse = (
                    f"data: {json.dumps({'choices': [{'delta': {'content': tool_wire}}]}, ensure_ascii=False)}\n\n"
                    "data: [DONE]\n\n"
                )
                return httpx.Response(
                    200,
                    headers={"content-type": "text/event-stream"},
                    content=sse.encode("utf-8"),
                )
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {
                                "content": "",
                                "tool_calls": [
                                    {
                                        "id": "c1",
                                        "type": "function",
                                        "function": {
                                            "name": "memory.search",
                                            "arguments": json.dumps(
                                                {
                                                    "query": "换工作",
                                                    "include_practical_notes": False,
                                                },
                                                ensure_ascii=False,
                                            ),
                                        },
                                    }
                                ],
                            }
                        }
                    ],
                    "usage": {"prompt_tokens": 50, "completion_tokens": 25},
                },
            )
        if is_stream:
            sse = (
                f"data: {json.dumps({'choices': [{'delta': {'content': final_json}}]}, ensure_ascii=False)}\n\n"
                "data: [DONE]\n\n"
            )
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content=sse.encode("utf-8"),
            )
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": final_json}}],
                "usage": {"prompt_tokens": 80, "completion_tokens": 35},
            },
        )

    lora_adapter = OpenAICompatibleAdapter(
        provider_name="lora",
        api_key="EMPTY",
        base_url="http://mock-vllm-8009/v1",
        default_model="mw-cupid-dpo-lora",
        transport=httpx.MockTransport(_mock_lora_http),
    )

    recorded_reqs: list[AdapterCallRequest] = []

    class _SpyLoraAdapter:
        provider_name = "lora"

        async def complete(self, request: AdapterCallRequest) -> AdapterCallResponse:
            recorded_reqs.append(request)
            return await lora_adapter.complete(request)

        async def stream(self, request: AdapterCallRequest) -> AsyncIterator[str]:
            recorded_reqs.append(request)
            async for ch in lora_adapter.stream(request):
                yield ch

    gw = ModelGateway(
        Settings(
            _env_file=None,
            environment="test",
            ai_primary_provider="lora",
            ai_fallback_provider="none",
            lora_base_url="http://mock-vllm-8009/v1",
            lora_cupid_model="mw-cupid-dpo-lora",
            lora_api_key="EMPTY",
        ),
        adapters={"lora": _SpyLoraAdapter()},
    )

    # 1. Sync run_companion_agent_turn (sandbox=None) via real OpenAICompatibleAdapter
    sync_res = await gw.run_companion_agent_turn(scope=scope, payload=payload, sandbox=None)
    assert "别催他换工作" in sync_res.output.reply_text
    assert sync_res.output.cited_record_ids == [rec_id]
    assert len(recorded_reqs) == 2
    sync_followup_req = recorded_reqs[1]
    assert sync_followup_req.chat_template_kwargs == {"force_user_channel_prefill": True}
    assert "force_user_channel_prefill" not in (sync_followup_req.structured_context or {})
    assert captured_http_bodies[1]["chat_template_kwargs"]["force_user_channel_prefill"] is True
    assert captured_http_bodies[1]["response_format"]["type"] == "json_schema"
    tool_msg_sync = next(m for m in captured_http_bodies[1]["messages"] if m["role"] == "tool")
    assert str(rec_id) in tool_msg_sync["content"]

    # 1b. Sync run_companion_agent_turn (sandbox=None) when adapter returns raw <atem:function_calls> text
    raw_reqs: list[AdapterCallRequest] = []

    class _RawAtemStubLoraAdapter:
        provider_name = "lora"

        async def complete(self, request: AdapterCallRequest) -> AdapterCallResponse:
            raw_reqs.append(request)
            has_tool = any(m.get("role") == "tool" for m in request.messages)
            return AdapterCallResponse(
                text=final_json if has_tool else tool_wire,
                model=request.model,
                input_tokens=40,
                output_tokens=20,
            )

        async def stream(self, request: AdapterCallRequest) -> AsyncIterator[str]:
            del request
            yield final_json

    gw_raw = ModelGateway(
        Settings(
            _env_file=None,
            environment="test",
            ai_primary_provider="lora",
            ai_fallback_provider="none",
            lora_base_url="http://mock-vllm-8009/v1",
            lora_cupid_model="mw-cupid-dpo-lora",
            lora_api_key="EMPTY",
        ),
        adapters={"lora": _RawAtemStubLoraAdapter()},
    )
    raw_res = await gw_raw.run_companion_agent_turn(scope=scope, payload=payload, sandbox=None)
    assert "别催他换工作" in raw_res.output.reply_text
    assert raw_res.output.cited_record_ids == [rec_id]
    assert len(raw_reqs) == 2
    assert raw_reqs[1].chat_template_kwargs == {"force_user_channel_prefill": True}
    assert "force_user_channel_prefill" not in (raw_reqs[1].structured_context or {})

    # 2. Streaming stream_companion_agent_turn (sandbox=None) -> ALSO synthesizes ephemeral sandbox & prefills!
    recorded_reqs.clear()
    captured_http_bodies.clear()
    stream_it = gw.stream_companion_agent_turn(scope=scope, payload=payload, sandbox=None)
    events = [ev async for ev in stream_it]
    streamed_text = "".join(ev.text for ev in events if ev.kind == "user_delta")
    assert "别催他换工作" in streamed_text
    assert stream_it.turn_result is not None
    assert stream_it.turn_result.output.cited_record_ids == [rec_id]
    assert len(recorded_reqs) == 2
    stream_followup_req = recorded_reqs[1]
    assert stream_followup_req.chat_template_kwargs == {"force_user_channel_prefill": True}
    assert "force_user_channel_prefill" not in (stream_followup_req.structured_context or {})
    assert captured_http_bodies[1]["chat_template_kwargs"]["force_user_channel_prefill"] is True
    assert captured_http_bodies[1]["response_format"]["type"] == "json_schema"
    tool_msg_stream = next(m for m in captured_http_bodies[1]["messages"] if m["role"] == "tool")
    assert str(rec_id) in tool_msg_stream["content"]


# ============================================================================
# 4. Output Guard: Case-Insensitive & Stacked Robotic Prefix Stripping
# ============================================================================


def test_output_guard_strips_case_insensitive_stacked_robotic_prefixes_and_preserves_human_clauses() -> (
    None
):
    # Case-insensitive lowercase "ai" + stacked customer-service prefixes
    raw = "好的，收到你的消息啦！作为一个ai助手，当然可以，周六下午一起去喝手冲咖啡吧。"
    rep = sanitize_text(raw, allow_empty=False)
    assert rep.cleaned_text == "周六下午一起去喝手冲咖啡吧。"
    assert rep.triggered is True
    assert len(rep.stripped_robotic_prefixes) == 3

    # Also works through sanitize_companion_output & propagates stripped_robotic_prefixes
    chat_out = CompanionChatOutput(
        reply_text="感谢你的分享！没问题，我帮你把阿泽的排练时间记牢了。",
        whisper_note="作为一个AI伴侣，朋友之间自在最舒服。",
    )
    sanitized_out, combined_rep = sanitize_companion_output(chat_out, tier=Tier.GOLD)
    assert sanitized_out.reply_text == "我帮你把阿泽的排练时间记牢了。"
    assert sanitized_out.whisper_note == "朋友之间自在最舒服。"
    assert combined_rep.triggered is True
    assert len(combined_rep.stripped_robotic_prefixes) >= 3

    # Remainder < 4 chars MUST NOT be stripped
    short_rem = sanitize_text("没问题，好哒", allow_empty=False)
    assert short_rem.cleaned_text == "没问题，好哒"
    assert short_rem.stripped_robotic_prefixes == ()

    # Natural human clauses MUST NEVER be mangled into broken fragments!
    human_trust = "感谢你的信任，愿意把这么私密的事告诉我。"
    rep_trust = sanitize_text(human_trust, allow_empty=False)
    assert rep_trust.cleaned_text == human_trust
    assert rep_trust.stripped_robotic_prefixes == ()
    assert rep_trust.triggered is False

    human_cond = "没问题的话我们周六下午三点见。"
    rep_cond = sanitize_text(human_cond, allow_empty=False)
    assert rep_cond.cleaned_text == human_cond
    assert rep_cond.stripped_robotic_prefixes == ()


# ============================================================================
# 5. W4A16 ATEM First-Turn Stopping Criteria & Deterministic Truncation
# ============================================================================


def test_w4a16_atem_stopping_criteria_and_first_turn_truncation() -> None:
    # 1. Truncate right after first closed </atem:function_calls> (drops hallucinated continuation)
    hallucinated_tool = (
        "<|channel|>self\n先查一下。<|end|>\n"
        '<atem:function_calls>[{"id":"c1","name":"memory.search","arguments":{"query":"排练"}}]</atem:function_calls>'
        '\n<atem:function_calls>[{"id":"c2","name":"memory.search"'
    )
    clipped_tool = truncate_atem_first_turn_output(hallucinated_tool)
    assert clipped_tool.endswith("</atem:function_calls>")
    assert '"id":"c2"' not in clipped_tool

    # 2. Truncate cleanly at <|end|> closing <|channel|>user block
    user_reply_raw = (
        "<|channel|>self\n直接回复。<|end|>\n"
        '<|channel|>user\n{"reply_text":"周末见！"}<|end|>\n<|im_start|>user\n多余续写'
    )
    clipped_user = truncate_atem_first_turn_output(user_reply_raw)
    assert clipped_user.endswith('{"reply_text":"周末见！"}')
    assert "<|im_start|>" not in clipped_user

    # 3. Earliest EOS stop marker wins (including <|im_end|>, <|im_start|>, <|eot|>, <|end_of_text|>)
    for marker in ("<|im_end|>", "<|im_start|>", "<|eot|>", "<|end_of_text|>", "<|endoftext|>"):
        res = truncate_atem_first_turn_output(f"<|channel|>user\nhello{marker}TRAILING")
        assert res == "<|channel|>user\nhello"

    # 4. _build_atem_stopping_criteria_list halts on decoded suffix without byte-fragment issues
    vocab = {
        1: "<|channel|>self\n思考<|end|>\n",
        2: '<atem:function_calls>[{"id":"c1","name":"memory.search","arguments":{}}]',
        3: "</atem:function_calls>",
        4: '<|channel|>user\n{"reply_text":"ok"}',
        5: "<|end|>",
        6: "<|im_end|>",
    }

    class _FakeTokenizer:
        def decode(self, ids: list[int], skip_special_tokens: bool = False) -> str:
            assert skip_special_tokens is False
            return "".join(vocab[int(tok)] for tok in ids)

    fake_tf = SimpleNamespace(StoppingCriteria=object, StoppingCriteriaList=list)
    criteria_list = _build_atem_stopping_criteria_list(fake_tf, _FakeTokenizer(), prompt_len=2)
    assert len(criteria_list) == 1
    stopper = criteria_list[0]

    # Empty generation / incomplete tool call -> keep generating
    assert stopper([[99, 99]], None) is False
    assert stopper([[99, 99, 1, 2]], None) is False
    # Closed tool call -> STOP!
    assert stopper([[99, 99, 1, 2, 3]], None) is True
    # Incomplete user channel -> keep generating; closed with <|end|> -> STOP!
    assert stopper([[99, 99, 1, 4]], None) is False
    assert stopper([[99, 99, 1, 4, 5]], None) is True
    # EOS marker -> STOP!
    assert stopper([[99, 99, 4, 6]], None) is True


# ============================================================================
# 6. Canonical 银箭 Terminology in Active Eval Cases & Fixtures
# ============================================================================


def test_active_eval_cases_and_fixtures_use_canonical_silver_arrow_terminology() -> None:
    eval_cases_path = REPO_ROOT / "evals" / "cases" / "youth_friendship_tombench_60cases.json"
    eval_fixture_path = REPO_ROOT / "tests" / "fixtures" / "eval_youth_friendship_v2.jsonl"

    cases_text = eval_cases_path.read_text(encoding="utf-8")
    fixture_text = eval_fixture_path.read_text(encoding="utf-8")

    assert "银盾" not in cases_text
    assert "银箭" in cases_text
    assert "银盾" not in fixture_text
    assert "银箭" in fixture_text
