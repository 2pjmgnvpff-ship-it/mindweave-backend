"""Wave 3A unit tests covering Backend P2/P3 Performance, DST, Path Safety,
Skin-Tone-Agnostic Composition, Rate Limiting, Purge Hygiene, GZip/Cache/CSP,
OpenAPI requestBody, PIPL ZIP manifest.json, and RFC 7807 error consistency.

Covers: MW-086, MW-087, MW-088, MW-090, MW-091, MW-094, MW-112, MW-116,
MW-124, MW-125, MW-131.
"""

from __future__ import annotations

import hashlib
import io
import json
import sqlite3
import zipfile
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

import httpx
import pytest
import schemathesis
from fastapi.responses import StreamingResponse
from httpx import ASGITransport
from PIL import Image, ImageDraw
from pydantic import ValidationError
from sqlalchemy import ARRAY as SQLA_ARRAY
from sqlalchemy import Table, event, select
from sqlalchemy.dialects.postgresql import ARRAY as PG_ARRAY
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.ext.compiler import compiles

from mindweave.core.clock import ManualClock
from mindweave.core.config import DEFAULT_DEV_JWT_SECRET, DEFAULT_DEV_KEK_HEX, Settings
from mindweave.core.crypto import EnvelopeCipher, EnvKekProvider
from mindweave.core.db import Base
from mindweave.core.dependencies import AppContainer
from mindweave.core.errors import ValidationFailedError, problem_response
from mindweave.core.idempotency import IdempotencyService
from mindweave.core.ids import new_id
from mindweave.core.orm import (
    BackgroundJobRow,
    ConsumedReauthJtiRow,
    DeviceRow,
    EmailOtpChallengeRow,
    FactRow,
    InboxItemRow,
    PersonRow,
    RecordRow,
    RefreshTokenRow,
    ReminderDeliveryRow,
    ReminderRow,
    UserKeyRow,
    UserPreferenceRow,
    UserRow,
)
from mindweave.core.photo_chroma import extract_photo_chroma_and_framing
from mindweave.core.ratelimit import QuotaService, TokenBucketRateLimiter
from mindweave.core.security import TokenService
from mindweave.core.storage import LocalEncryptedBlobStore
from mindweave.main import create_app
from mindweave.modules.bootstrap.infra.query_repo import (
    MAX_BOOTSTRAP_PERSONS,
    BootstrapQueryRepository,
)
from mindweave.modules.data_rights.application.service import DataRightsService
from mindweave.modules.data_rights.domain import ARCHIVE_STANDARD_GBT45438
from mindweave.modules.memory.application.service import MemoryService
from mindweave.modules.people.api.schemas import SetBackgroundFromMaterialRequest
from mindweave.modules.people.application.service import PeopleService
from mindweave.modules.people.domain import (
    CopyPolicyViolationError,
    validate_css_object_position,
    validate_visual_tokens,
)
from mindweave.modules.reminders.application.service import ReminderService
from mindweave.modules.reminders.domain import compute_next_fire_slot
from mindweave.modules.reminders.infra.push import PushDeliveryReceipt, PushMessage
from mindweave.shared.enums import (
    FactStatus,
    FactType,
    InboxItemKind,
    InboxItemStatus,
    JobStatus,
    PersonState,
    Polarity,
    PushPlatform,
    RecordKind,
    RecordReviewState,
    ReminderRule,
    ReminderStatus,
    Tier,
)
from mindweave.shared.events import EventBus
from mindweave.shared.scopes import UserScope
from mindweave.tools.export_openapi import generate_openapi_dict
from mindweave.workers.__main__ import _default_purge_soft_deleted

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
def _decode_sqlite_reminder_fields(target: ReminderRow, _context: Any) -> None:
    if isinstance(target.lead_days, str):
        target.lead_days = json.loads(target.lead_days)
    if target.next_fire_at is not None and target.next_fire_at.tzinfo is None:
        target.next_fire_at = target.next_fire_at.replace(tzinfo=UTC)


@event.listens_for(InboxItemRow, "load")
def _decode_sqlite_inbox_arrays(target: InboxItemRow, _context: Any) -> None:
    if isinstance(target.fact_ids, str):
        target.fact_ids = [UUID(x) for x in json.loads(target.fact_ids)]
    if isinstance(target.candidate_person_ids, str):
        target.candidate_person_ids = [UUID(x) for x in json.loads(target.candidate_person_ids)]


class _SqliteDatabaseManager:
    def __init__(self) -> None:
        self._engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        self.active_user_sessions = 0

        @event.listens_for(self._engine.sync_engine, "connect")
        def _enable_fk(dbapi_conn: Any, _conn_record: Any) -> None:
            cursor = dbapi_conn.cursor()
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.close()

        self._factory = async_sessionmaker(self._engine, expire_on_commit=False, autoflush=False)

    async def init_schema(self) -> None:
        all_tables: list[Table] = list(Base.metadata.sorted_tables)
        async with self._engine.begin() as conn:
            await conn.run_sync(
                lambda sync_conn: Base.metadata.create_all(sync_conn, tables=all_tables)
            )

    @asynccontextmanager
    async def system_session(self) -> AsyncIterator[AsyncSession]:
        async with self._factory() as session:
            async with session.begin():
                yield session

    @asynccontextmanager
    async def user_session(self, scope: UserScope) -> AsyncIterator[AsyncSession]:
        del scope
        self.active_user_sessions += 1
        try:
            async with self._factory() as session:
                async with session.begin():
                    yield session
        finally:
            self.active_user_sessions -= 1

    async def dispose(self) -> None:
        await self._engine.dispose()


async def _build_sqlite_container(
    tmp_path: Path,
    *,
    now: datetime | None = None,
    settings: Settings | None = None,
) -> tuple[AppContainer, _SqliteDatabaseManager]:
    clk = ManualClock(now or datetime(2026, 11, 15, 9, 0, 0, tzinfo=UTC))
    resolved = settings or Settings(
        _env_file=None,
        environment="test",
        blob_storage_dir=tmp_path / "blobs",
        expose_dev_otp_in_response=True,
    )
    db = _SqliteDatabaseManager()
    await db.init_schema()
    kek = EnvKekProvider(kek_hex=resolved.kek_hex, kek_id=resolved.kek_id)
    cipher = EnvelopeCipher(kek)
    tokens = TokenService(
        secret=resolved.jwt_secret,
        issuer=resolved.jwt_issuer,
        access_ttl_seconds=resolved.access_token_ttl_seconds,
        reauth_ttl_seconds=resolved.reauth_token_ttl_seconds,
    )
    storage = LocalEncryptedBlobStore(resolved.blob_storage_dir, cipher)
    container = AppContainer(
        settings=resolved,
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


async def _provision_user(
    container: AppContainer,
) -> tuple[UUID, UserScope, bytes, str]:
    user_id = new_id()
    scope = UserScope(user_id=user_id)
    wrapped, kek_id = container.cipher.generate_wrapped_dek(user_id)
    dek = container.cipher.load_dek(
        user_id=user_id,
        wrapped_dek=wrapped,
        kek_id=kek_id,
        destroyed_at=None,
    )
    now = container.clock.now()
    async with container.db.system_session() as sys_sess:
        sys_sess.add(UserRow(id=user_id, status="active", created_at=now, updated_at=now))
        await sys_sess.flush()
        sys_sess.add(
            UserKeyRow(
                user_id=user_id,
                wrapped_dek=wrapped,
                kek_id=kek_id,
                created_at=now,
            )
        )
        sys_sess.add(
            UserPreferenceRow(
                user_id=user_id,
                timezone="Asia/Shanghai",
                updated_at=now,
            )
        )
    token, _ = container.tokens.create_access_token(user_id=user_id, now=now)
    return user_id, scope, dek, token


def _list_relative_files(root: Path) -> list[Path]:
    return sorted(p.relative_to(root) for p in root.rglob("*") if p.is_file())


def _find_sample_webapp_asset_relpath() -> str:
    webapp_assets = Path(__file__).resolve().parents[2] / "src" / "mindweave" / "webapp" / "assets"
    sample_asset = next(p for p in sorted(webapp_assets.rglob("*")) if p.is_file())
    return sample_asset.relative_to(webapp_assets).as_posix()


def _make_png_bytes(
    width: int = 120,
    height: int = 120,
    *,
    bg: tuple[int, int, int] = (40, 70, 120),
    patch: tuple[int, int, int, int, tuple[int, int, int]] | None = None,
) -> bytes:
    img = Image.new("RGB", (width, height), color=bg)
    if patch is not None:
        draw = ImageDraw.Draw(img)
        draw.rectangle(patch[:4], fill=patch[4])
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


# ============================================================================
# MW-086: Reminders DST Safety + Push I/O Outside FOR UPDATE + Per-Item Isolation
# ============================================================================


def test_mw086_dst_spring_forward_gap_and_fall_back_fold() -> None:
    ny = ZoneInfo("America/New_York")

    # 1. Spring-forward gap: 2026-03-08 02:30 does not exist in America/New_York (02:00 -> 03:00 EDT).
    # Must advance to the next valid local wall-clock instant (03:00 EDT == 07:00 UTC).
    spring_slot = compute_next_fire_slot(
        rule=ReminderRule.ONCE,
        once_date=date(2026, 3, 8),
        lead_days=[0],
        fire_hour=2,
        fire_minute=30,
        timezone="America/New_York",
        reference_utc=datetime(2026, 3, 1, 0, 0, 0, tzinfo=UTC),
    )
    assert spring_slot is not None
    assert spring_slot.scheduled_for_utc == datetime(2026, 3, 8, 7, 0, 0, tzinfo=UTC)
    spring_local = spring_slot.scheduled_for_utc.astimezone(ny)
    assert (spring_local.year, spring_local.month, spring_local.day) == (2026, 3, 8)
    assert (spring_local.hour, spring_local.minute) == (3, 0)
    assert spring_local.utcoffset() == timedelta(hours=-4)

    # 2. Half-hour DST spring-forward gap: Australia/Lord_Howe 2026-10-04 02:15 (02:00 -> 02:30 +11:00).
    lh = ZoneInfo("Australia/Lord_Howe")
    lh_slot = compute_next_fire_slot(
        rule=ReminderRule.ONCE,
        once_date=date(2026, 10, 4),
        lead_days=[0],
        fire_hour=2,
        fire_minute=15,
        timezone="Australia/Lord_Howe",
        reference_utc=datetime(2026, 10, 1, 0, 0, 0, tzinfo=UTC),
    )
    assert lh_slot is not None
    lh_local = lh_slot.scheduled_for_utc.astimezone(lh)
    assert (lh_local.hour, lh_local.minute) == (2, 30)

    # 3. Fall-back ambiguous time: 2026-11-01 01:30 occurs twice in America/New_York.
    # Must deterministically select first occurrence (fold=0, EDT -04:00 == 05:30 UTC).
    fall_slot = compute_next_fire_slot(
        rule=ReminderRule.YEARLY,
        is_lunar=False,
        target_month=11,
        target_day=1,
        lead_days=[0],
        fire_hour=1,
        fire_minute=30,
        timezone="America/New_York",
        reference_utc=datetime(2026, 10, 1, 0, 0, 0, tzinfo=UTC),
    )
    assert fall_slot is not None
    assert fall_slot.scheduled_for_utc == datetime(2026, 11, 1, 5, 30, 0, tzinfo=UTC)
    fall_local = fall_slot.scheduled_for_utc.astimezone(ny)
    assert fall_local.fold == 0
    assert (fall_local.hour, fall_local.minute) == (1, 30)

    # Advancing after the first occurrence must move to 2027, NEVER double-fire at fold=1 (06:30 UTC)
    next_year = compute_next_fire_slot(
        rule=ReminderRule.YEARLY,
        is_lunar=False,
        target_month=11,
        target_day=1,
        lead_days=[0],
        fire_hour=1,
        fire_minute=30,
        timezone="America/New_York",
        after_utc=fall_slot.scheduled_for_utc,
    )
    assert next_year is not None
    assert next_year.occurrence_date == date(2027, 11, 1)


@pytest.mark.asyncio
async def test_mw086_push_io_runs_outside_for_update_txn_with_per_item_isolation(
    tmp_path: Path,
) -> None:
    now = datetime(2026, 11, 15, 9, 0, 0, tzinfo=UTC)
    container, db = await _build_sqlite_container(tmp_path, now=now)
    try:
        user_id, scope, dek, _ = await _provision_user(container)
        person_id = new_id()
        rem_partial_id = new_id()
        rem_broken_tz_id = new_id()
        rem_healthy_id = new_id()
        dev_ok_id = new_id()
        dev_fail_id = new_id()

        async with container.db.user_session(scope) as sess:
            sess.add(
                PersonRow(
                    id=person_id,
                    user_id=user_id,
                    tier=Tier.GOLD.value,
                    rank="i",
                    state=PersonState.ACTIVE.value,
                    display_name_enc=container.cipher.encrypt_str(
                        dek,
                        "沈清秋",
                        user_id=user_id,
                        table="persons",
                        column="display_name_enc",
                        row_id=person_id,
                    ),
                    monogram="沈",
                    created_at=now,
                    updated_at=now,
                )
            )
            for dev_id, tok in ((dev_ok_id, "tok-device-1"), (dev_fail_id, "tok-device-2-fail")):
                sess.add(
                    DeviceRow(
                        id=dev_id,
                        user_id=user_id,
                        platform=PushPlatform.IOS_APNS.value,
                        push_token_enc=container.cipher.encrypt_str(
                            dek,
                            tok,
                            user_id=user_id,
                            table="devices",
                            column="push_token_enc",
                            row_id=dev_id,
                        ),
                        token_hmac=container.cipher.compute_blind_index(
                            dek,
                            user_id=user_id,
                            domain="device_push_token",
                            normalized_value=tok,
                        ),
                        enabled=True,
                        created_at=now,
                        updated_at=now,
                    )
                )

            def _add_rem(rem_id: UUID, *, tz_name: str, fire_at: datetime, title: str) -> None:
                sess.add(
                    ReminderRow(
                        id=rem_id,
                        user_id=user_id,
                        person_id=person_id,
                        title_enc=container.cipher.encrypt_str(
                            dek,
                            title,
                            user_id=user_id,
                            table="reminders",
                            column="title_enc",
                            row_id=rem_id,
                        ),
                        rule=ReminderRule.ONCE.value,
                        once_date=date(2026, 11, 15),
                        fire_hour=9,
                        fire_minute=0,
                        lead_days=[0],
                        timezone=tz_name,
                        next_fire_at=fire_at,
                        next_lead_day=0,
                        status=ReminderStatus.ACTIVE.value,
                        created_at=now,
                        updated_at=now,
                    )
                )

            # Ordered by next_fire_at ASC: partial-failure reminder -> invalid-tz reminder -> healthy reminder
            _add_rem(
                rem_partial_id,
                tz_name="Asia/Shanghai",
                fire_at=now - timedelta(minutes=3),
                title="第一条提醒",
            )
            _add_rem(
                rem_broken_tz_id,
                tz_name="Invalid/Not_A_Real_Zone",
                fire_at=now - timedelta(minutes=2),
                title="坏时区提醒",
            )
            _add_rem(
                rem_healthy_id,
                tz_name="Asia/Shanghai",
                fire_at=now - timedelta(minutes=1),
                title="第三条提醒",
            )

        observed_sessions_during_push: list[int] = []
        sent_pairs: list[tuple[UUID, UUID]] = []

        class _FlakySpyPushProvider:
            async def send(self, message: PushMessage) -> PushDeliveryReceipt:
                observed_sessions_during_push.append(db.active_user_sessions)
                if message.reminder_id == rem_partial_id and message.device_id == dev_fail_id:
                    raise RuntimeError("Simulated APNs connection timeout")
                sent_pairs.append((message.reminder_id, message.device_id))
                return PushDeliveryReceipt(
                    delivered=True,
                    channel=message.platform.value,
                    provider_message_id=f"msg-{message.device_id}",
                )

        svc = ReminderService(container, push_provider=_FlakySpyPushProvider())
        res = await svc.scan_and_deliver_due_reminders(batch_limit=20)

        # Every single external push call happened with ZERO open user_session / FOR UPDATE lock!
        assert observed_sessions_during_push, "Expected push sends to execute"
        assert all(cnt == 0 for cnt in observed_sessions_during_push)

        # Broken-TZ reminder in the middle did NOT abort the batch: healthy reminder after it delivered!
        assert res.scanned_count == 3
        assert res.delivered_slots == 2
        assert res.pushed_messages == 3  # 1 ok on rem_partial + 2 ok on rem_healthy
        assert (rem_partial_id, dev_ok_id) in sent_pairs
        assert (rem_healthy_id, dev_ok_id) in sent_pairs
        assert (rem_healthy_id, dev_fail_id) in sent_pairs

        # Verify delivery statuses persisted cleanly in isolated post-I/O transactions
        async with container.db.user_session(scope) as sess:
            deliveries = {
                d.reminder_id: d for d in (await sess.scalars(select(ReminderDeliveryRow))).all()
            }
            assert deliveries[rem_partial_id].status == "partial_failure"
            assert deliveries[rem_healthy_id].status == "delivered"

            rem_partial = await sess.get(ReminderRow, rem_partial_id)
            assert rem_partial is not None
            assert rem_partial.status == ReminderStatus.COMPLETED.value

        # Re-scanning immediately MUST NOT re-spam dev_ok_id for rem_partial_id!
        sent_before_rescan = len(sent_pairs)
        await svc.scan_and_deliver_due_reminders(batch_limit=20)
        assert len(sent_pairs) == sent_before_rescan
    finally:
        await db.dispose()


# ============================================================================
# MW-087: Batched GET /v1/inbox (Zero 3N+1) + Bounded Bootstrap Queries
# ============================================================================


@pytest.mark.asyncio
async def test_mw087_list_inbox_executes_constant_batched_sql_queries(tmp_path: Path) -> None:
    now = datetime(2026, 11, 15, 9, 0, 0, tzinfo=UTC)
    container, db = await _build_sqlite_container(tmp_path, now=now)
    try:
        user_id, scope, dek, _ = await _provision_user(container)

        person_ids: list[UUID] = []
        deleted_cand_id = new_id()
        async with container.db.user_session(scope) as sess:
            for idx in range(6):
                pid = new_id()
                person_ids.append(pid)
                sess.add(
                    PersonRow(
                        id=pid,
                        user_id=user_id,
                        tier=Tier.GOLD.value,
                        rank=f"a{idx}",
                        state=PersonState.ACTIVE.value,
                        display_name_enc=container.cipher.encrypt_str(
                            dek,
                            f"好友{idx}",
                            user_id=user_id,
                            table="persons",
                            column="display_name_enc",
                            row_id=pid,
                        ),
                        role_tag_enc=container.cipher.encrypt_str(
                            dek,
                            f"标签{idx}",
                            user_id=user_id,
                            table="persons",
                            column="role_tag_enc",
                            row_id=pid,
                        ),
                        monogram="友",
                        created_at=now,
                        updated_at=now,
                    )
                )
            sess.add(
                PersonRow(
                    id=deleted_cand_id,
                    user_id=user_id,
                    tier=Tier.CRYSTAL.value,
                    rank="z",
                    state=PersonState.ACTIVE.value,
                    display_name_enc=container.cipher.encrypt_str(
                        dek,
                        "已删除候选",
                        user_id=user_id,
                        table="persons",
                        column="display_name_enc",
                        row_id=deleted_cand_id,
                    ),
                    monogram="删",
                    deleted_at=now,
                    created_at=now,
                    updated_at=now,
                )
            )
            await sess.flush()

            for idx in range(30):
                pid = person_ids[idx % len(person_ids)]
                cand_pid = person_ids[(idx + 1) % len(person_ids)]
                fid = new_id()
                iid = new_id()
                sess.add(
                    FactRow(
                        id=fid,
                        user_id=user_id,
                        person_id=pid,
                        type=FactType.PREFERENCE.value,
                        polarity=Polarity.POSITIVE.value,
                        content_enc=container.cipher.encrypt_str(
                            dek,
                            f"喜好事项 {idx}",
                            user_id=user_id,
                            table="facts",
                            column="content_enc",
                            row_id=fid,
                        ),
                        status=FactStatus.PENDING.value,
                        created_at=now + timedelta(seconds=idx),
                        updated_at=now + timedelta(seconds=idx),
                    )
                )
                sess.add(
                    InboxItemRow(
                        id=iid,
                        user_id=user_id,
                        person_id=pid,
                        kind=InboxItemKind.PERSON_DISAMBIGUATION.value,
                        status=InboxItemStatus.OPEN.value,
                        fact_ids=[fid],
                        candidate_person_ids=[cand_pid, deleted_cand_id],
                        payload_enc=container.cipher.encrypt_json(
                            dek,
                            {"summary": f"待确认项 {idx}", "mention": "小友"},
                            user_id=user_id,
                            table="inbox_items",
                            column="payload_enc",
                            row_id=iid,
                        ),
                        created_at=now + timedelta(seconds=idx),
                    )
                )

        executed_sql: list[str] = []

        def _count_sql(
            _conn: Any,
            _cursor: Any,
            statement: str,
            _params: Any,
            _context: Any,
            _executemany: Any,
        ) -> None:
            if statement.lstrip().upper().startswith("SELECT"):
                executed_sql.append(statement)

        event.listen(db._engine.sync_engine, "before_cursor_execute", _count_sql)
        try:
            svc = MemoryService(container)
            page = await svc.list_inbox(scope=scope, status=InboxItemStatus.OPEN, limit=30)
        finally:
            event.remove(db._engine.sync_engine, "before_cursor_execute", _count_sql)

        assert len(page.items) == 30
        # 30 inbox items must hydrate in constant <= 5 SELECT queries (down from 91!)
        assert len(executed_sql) <= 5, f"Expected <=5 SELECTs, got {len(executed_sql)}"
        for item in page.items:
            assert item.person_name is not None and item.person_name.startswith("好友")
            assert len(item.facts) == 1
            # Soft-deleted candidate person must remain excluded
            assert len(item.candidate_persons) == 1
            assert item.candidate_persons[0].person_id != deleted_cand_id
    finally:
        await db.dispose()


@pytest.mark.asyncio
async def test_mw087_bootstrap_query_repo_enforces_sql_limits_and_window_bounds(
    tmp_path: Path,
) -> None:
    now = datetime(2026, 11, 15, 9, 0, 0, tzinfo=UTC)
    container, db = await _build_sqlite_container(tmp_path, now=now)
    try:
        user_id, scope, dek, _ = await _provision_user(container)
        repo = BootstrapQueryRepository(container.cipher)

        seeded_person_ids: list[UUID] = []
        async with container.db.user_session(scope) as sess:
            for idx in range(MAX_BOOTSTRAP_PERSONS + 10):
                pid = new_id()
                seeded_person_ids.append(pid)
                sess.add(
                    PersonRow(
                        id=pid,
                        user_id=user_id,
                        tier=Tier.CRYSTAL.value,
                        rank=f"r{idx:04d}",
                        state=PersonState.ACTIVE.value,
                        display_name_enc=container.cipher.encrypt_str(
                            dek,
                            f"人物{idx}",
                            user_id=user_id,
                            table="persons",
                            column="display_name_enc",
                            row_id=pid,
                        ),
                        monogram="人",
                        created_at=now,
                        updated_at=now,
                    )
                )
            await sess.flush()

            p1, p2 = seeded_person_ids[0], seeded_person_ids[1]
            for pid in (p1, p2):
                for idx in range(15):
                    rid = new_id()
                    sess.add(
                        RecordRow(
                            id=rid,
                            user_id=user_id,
                            person_id=pid,
                            kind=RecordKind.NOTE.value,
                            title_enc=container.cipher.encrypt_str(
                                dek,
                                f"手札{idx}",
                                user_id=user_id,
                                table="records",
                                column="title_enc",
                                row_id=rid,
                            ),
                            body_enc=container.cipher.encrypt_str(
                                dek,
                                f"正文{idx}",
                                user_id=user_id,
                                table="records",
                                column="body_enc",
                                row_id=rid,
                            ),
                            review_state=RecordReviewState.NORMAL.value,
                            created_at=now + timedelta(seconds=idx),
                            updated_at=now + timedelta(seconds=idx),
                        )
                    )
                # 10 confirmed facts + 8 newest pending preference facts (must NOT crowd out confirmed!)
                for idx in range(10):
                    fid = new_id()
                    sess.add(
                        FactRow(
                            id=fid,
                            user_id=user_id,
                            person_id=pid,
                            type=FactType.PREFERENCE.value,
                            polarity=Polarity.POSITIVE.value,
                            content_enc=container.cipher.encrypt_str(
                                dek,
                                f"已确认喜好{idx}",
                                user_id=user_id,
                                table="facts",
                                column="content_enc",
                                row_id=fid,
                            ),
                            status=FactStatus.CONFIRMED.value,
                            created_at=now + timedelta(seconds=idx),
                            updated_at=now + timedelta(seconds=idx),
                        )
                    )
                for idx in range(8):
                    fid = new_id()
                    sess.add(
                        FactRow(
                            id=fid,
                            user_id=user_id,
                            person_id=pid,
                            type=FactType.PREFERENCE.value,
                            polarity=Polarity.NEUTRAL.value,
                            content_enc=container.cipher.encrypt_str(
                                dek,
                                f"待定喜好{idx}",
                                user_id=user_id,
                                table="facts",
                                column="content_enc",
                                row_id=fid,
                            ),
                            status=FactStatus.PENDING.value,
                            created_at=now + timedelta(minutes=10, seconds=idx),
                            updated_at=now + timedelta(minutes=10, seconds=idx),
                        )
                    )
                for idx in range(12):
                    rem_id = new_id()
                    sess.add(
                        ReminderRow(
                            id=rem_id,
                            user_id=user_id,
                            person_id=pid,
                            title_enc=container.cipher.encrypt_str(
                                dek,
                                f"提醒{idx}",
                                user_id=user_id,
                                table="reminders",
                                column="title_enc",
                                row_id=rem_id,
                            ),
                            rule=ReminderRule.ONCE.value,
                            once_date=date(2026, 12, 1),
                            lead_days=[0],
                            next_fire_at=now + timedelta(days=idx + 1),
                            status=ReminderStatus.ACTIVE.value,
                            created_at=now + timedelta(seconds=idx),
                            updated_at=now + timedelta(seconds=idx),
                        )
                    )

        executed_sql: list[str] = []

        def _capture_sql(
            _conn: Any,
            _cursor: Any,
            statement: str,
            _params: Any,
            _context: Any,
            _executemany: Any,
        ) -> None:
            if statement.lstrip().upper().startswith("SELECT"):
                executed_sql.append(statement)

        event.listen(db._engine.sync_engine, "before_cursor_execute", _capture_sql)
        try:
            async with container.db.user_session(scope) as sess:
                persons = await repo.list_workspace_person_rows(sess, scope)
                mats = await repo.load_top_materials_by_person(
                    sess, scope, dek, [p1, p2], per_person_limit=4
                )
                facts = await repo.load_facts_by_person(
                    sess, scope, dek, [p1, p2], per_person_limit=5
                )
                rems = await repo.load_upcoming_reminders_by_person(
                    sess, scope, dek, [p1, p2], per_person_limit=3
                )
        finally:
            event.remove(db._engine.sync_engine, "before_cursor_execute", _capture_sql)

        assert len(persons) == MAX_BOOTSTRAP_PERSONS
        assert len(mats[p1]) == 4 and len(mats[p2]) == 4
        assert len(facts[p1]) == 5 and len(facts[p2]) == 5
        assert all(f.status is FactStatus.CONFIRMED for f in facts[p1])
        assert len(rems[p1]) == 3 and len(rems[p2]) == 3

        # Every single bootstrap list query enforces explicit SQL LIMIT (and ROW_NUMBER on child tables)
        assert len(executed_sql) == 4
        for sql in executed_sql:
            assert "LIMIT" in sql.upper(), f"Unbounded query missing LIMIT: {sql}"
        for child_sql in executed_sql[1:]:
            assert "ROW_NUMBER()" in child_sql.upper(), f"Missing ROW_NUMBER(): {child_sql}"
    finally:
        await db.dispose()


# ============================================================================
# MW-088: Skin-Tone-Agnostic Composition + CSS Focus Validation Before Blob Write
# ============================================================================


def test_mw088_skin_tone_agnostic_focal_composition_detector() -> None:
    def _profile(
        bg: tuple[int, int, int],
        patch: tuple[int, int, int, int, tuple[int, int, int]] | None = None,
    ) -> Any:
        img = Image.new("RGB", (120, 120), color=bg)
        if patch is not None:
            draw = ImageDraw.Draw(img)
            draw.rectangle(patch[:4], fill=patch[4])
        return extract_photo_chroma_and_framing(img)

    # Identical left coordinates across light, medium-dark, and deep-dark skin tones: ZERO bias!
    light_left = _profile((40, 70, 120), (8, 12, 42, 60, (220, 170, 140)))
    dark_left = _profile((40, 70, 120), (8, 12, 42, 60, (75, 50, 38)))
    deep_dark_left = _profile((220, 220, 220), (8, 12, 42, 60, (45, 30, 22)))
    assert light_left.face_zone == "left" and light_left.desk_focus == "38% 20%"
    assert dark_left.face_zone == "left" and dark_left.desk_focus == "38% 20%"
    assert deep_dark_left.face_zone == "left" and deep_dark_left.desk_focus == "38% 20%"

    # Right-framed dark-skin subject
    dark_right = _profile((40, 70, 120), (78, 12, 112, 60, (75, 50, 38)))
    assert dark_right.face_zone == "right" and dark_right.desk_focus == "62% 20%"

    # Uniform warm wood & gentle warm gradient default cleanly to center (no false positive)
    warm_wood = _profile((195, 130, 90))
    assert warm_wood.face_zone == "center" and warm_wood.desk_focus == "50% 22%"

    # Centered subject stays center
    centered = _profile((40, 70, 120), (42, 12, 78, 60, (75, 50, 38)))
    assert centered.face_zone == "center"


@pytest.mark.asyncio
async def test_mw088_focus_css_validation_rejects_bad_values_before_disk_write(
    tmp_path: Path,
) -> None:
    # 1. Domain & Pydantic schema checks
    for valid_val in ("50% 22%", "0% 100%", "center top", "left 20%", "right bottom"):
        assert validate_css_object_position(valid_val, field_name="deskFocus") == valid_val
        req = SetBackgroundFromMaterialRequest(
            material_id=new_id(),
            desk_focus=valid_val,
            phone_focus=valid_val,
        )
        assert req.desk_focus == valid_val

    for bad_val in (
        "V10_dev_mode",
        "150% 20%",
        "50% 20%; background: url(https://evil.example)",
        "50%\x0020%",
        "invalid",
    ):
        with pytest.raises(CopyPolicyViolationError):
            validate_css_object_position(bad_val, field_name="deskFocus")
        with pytest.raises(ValidationError):
            SetBackgroundFromMaterialRequest(material_id=new_id(), desk_focus=bad_val)
        with pytest.raises(CopyPolicyViolationError):
            validate_visual_tokens({"deskFocus": bad_val})

    # 2. Direct service call with invalid deskFocus MUST fail BEFORE writing ANY blob to disk!
    container, db = await _build_sqlite_container(tmp_path)
    try:
        user_id, scope, dek, _ = await _provision_user(container)
        now = container.clock.now()
        person_id = new_id()
        mat_id = new_id()
        mat_key = f"{user_id}/records/{mat_id}/photo.png"
        png = _make_png_bytes()
        await container.storage.put_encrypted(
            user_id=user_id,
            dek=dek,
            object_key=mat_key,
            plaintext=png,
            content_type="image/png",
        )
        async with container.db.user_session(scope) as sess:
            sess.add(
                PersonRow(
                    id=person_id,
                    user_id=user_id,
                    tier=Tier.GOLD.value,
                    rank="i",
                    state=PersonState.ACTIVE.value,
                    display_name_enc=container.cipher.encrypt_str(
                        dek,
                        "沈清秋",
                        user_id=user_id,
                        table="persons",
                        column="display_name_enc",
                        row_id=person_id,
                    ),
                    monogram="沈",
                    created_at=now,
                    updated_at=now,
                )
            )
            sess.add(
                RecordRow(
                    id=mat_id,
                    user_id=user_id,
                    person_id=person_id,
                    kind=RecordKind.PHOTO.value,
                    title_enc=container.cipher.encrypt_str(
                        dek,
                        "海边合影",
                        user_id=user_id,
                        table="records",
                        column="title_enc",
                        row_id=mat_id,
                    ),
                    body_enc=container.cipher.encrypt_str(
                        dek,
                        "日落时分",
                        user_id=user_id,
                        table="records",
                        column="body_enc",
                        row_id=mat_id,
                    ),
                    media_object_key=mat_key,
                    created_at=now,
                    updated_at=now,
                )
            )

        blobs_before = _list_relative_files(tmp_path)
        svc = PeopleService(container)
        with pytest.raises(ValidationFailedError):
            await svc.set_background_from_material(
                scope,
                person_id,
                material_id=mat_id,
                face_zone="center",
                desk_focus="V10_dev_mode",
                phone_focus=None,
                idem_key="bad-focus-1",
                serialize_profile=lambda p: {"id": str(p.id)},
            )
        blobs_after = _list_relative_files(tmp_path)
        assert blobs_after == blobs_before, "Orphan blob written before focus validation!"
    finally:
        await db.dispose()


# ============================================================================
# MW-090: Staging Rejects Default Dev KEK/JWT and `fake` AI Provider
# ============================================================================


def test_mw090_staging_rejects_fake_ai_provider_and_default_secrets() -> None:
    strong_kek = "ab" * 32
    strong_jwt = "staging-super-secret-jwt-key-32-bytes-minimum!"

    with pytest.raises(ValidationError, match="fake AI provider"):
        Settings(
            _env_file=None,
            environment="staging",
            kek_hex=strong_kek,
            jwt_secret=strong_jwt,
            ai_primary_provider="fake",
        )
    with pytest.raises(ValidationError, match="fake AI provider"):
        Settings(
            _env_file=None,
            environment="staging",
            kek_hex=strong_kek,
            jwt_secret=strong_jwt,
            ai_primary_provider="dashscope",
            ai_fallback_provider="fake",
        )
    with pytest.raises(ValidationError, match="DEFAULT_DEV_KEK_HEX"):
        Settings(
            _env_file=None,
            environment="staging",
            kek_hex=DEFAULT_DEV_KEK_HEX,
            jwt_secret=strong_jwt,
            ai_primary_provider="dashscope",
        )
    with pytest.raises(ValidationError, match="DEFAULT_DEV_JWT_SECRET"):
        Settings(
            _env_file=None,
            environment="staging",
            kek_hex=strong_kek,
            jwt_secret=DEFAULT_DEV_JWT_SECRET,
            ai_primary_provider="dashscope",
        )

    valid_staging = Settings(
        _env_file=None,
        environment="staging",
        kek_hex=strong_kek,
        jwt_secret=strong_jwt,
        ai_primary_provider="dashscope",
    )
    assert valid_staging.environment == "staging"

    # Dev and test remain ergonomic with default dev values & fake AI
    assert Settings(_env_file=None, environment="dev").ai_primary_provider == "fake"
    assert Settings(_env_file=None, environment="test").ai_primary_provider == "fake"


# ============================================================================
# MW-091: Path.is_relative_to() Containment (Blocks Sibling-Prefix Bypass)
# ============================================================================


@pytest.mark.asyncio
async def test_mw091_path_is_relative_to_blocks_sibling_prefix_escape(tmp_path: Path) -> None:
    blob_root = tmp_path / "blobs"
    evil_sibling = tmp_path / "blobs-evil"
    blob_root.mkdir()
    evil_sibling.mkdir()
    evil_file = evil_sibling / "secret.bin"
    evil_file.write_bytes(b"TOP-SECRET-OUTSIDE-ROOT")

    kek = EnvKekProvider(kek_hex=DEFAULT_DEV_KEK_HEX, kek_id="kek-test")
    cipher = EnvelopeCipher(kek)
    store = LocalEncryptedBlobStore(blob_root, cipher)

    # Classic str.startswith() bypass: symlink inside `blobs/` resolving into `blobs-evil/`
    escape_link = blob_root / "escape"
    escape_link.symlink_to(evil_sibling, target_is_directory=True)

    with pytest.raises(ValueError, match="Path traversal blocked"):
        store._paths("escape/secret.bin")

    # Root directory itself (".") must also be rejected
    with pytest.raises(ValueError, match="Path traversal blocked"):
        store._paths(".")

    # DataRightsService._discover_unreferenced_local_blobs must ignore symlinked sibling dirs
    settings = Settings(_env_file=None, environment="test", blob_storage_dir=blob_root)
    container, db = await _build_sqlite_container(tmp_path, settings=settings)
    try:
        uid = new_id()
        (blob_root / str(uid)).symlink_to(evil_sibling, target_is_directory=True)
        svc = DataRightsService(container)
        discovered = svc._discover_unreferenced_local_blobs(user_id=uid, known_keys=[])
        assert discovered == []
    finally:
        await db.dispose()


# ============================================================================
# MW-094: OpenAPI 3.1 requestBody on POST /v1/persons/{person_id}/materials
# ============================================================================


def test_mw094_materials_post_has_openapi_request_body_for_json_and_multipart() -> None:
    spec = generate_openapi_dict()
    post_op = spec["paths"]["/v1/persons/{person_id}/materials"]["post"]
    req_body = post_op.get("requestBody")
    assert isinstance(req_body, dict)
    assert req_body["required"] is True

    content = req_body["content"]
    assert "application/json" in content
    assert "multipart/form-data" in content

    json_props = content["application/json"]["schema"]["properties"]
    for field_name in ("kind", "title", "body", "isFavorite", "cardMeta", "photoBase64"):
        assert field_name in json_props

    mp_props = content["multipart/form-data"]["schema"]["properties"]
    for field_name in ("kind", "title", "body", "isFavorite", "cardMeta", "photo", "file"):
        assert field_name in mp_props
    assert mp_props["photo"]["format"] == "binary"

    # Schemathesis must parse the updated OpenAPI 3.1 document with zero spec errors
    st_schema = schemathesis.openapi.from_dict(spec)
    assert len(list(st_schema.get_all_operations())) >= 50


# ============================================================================
# MW-112 & MW-131: GZip Compression, SSE Bypass, Static Cache-Control & CSP
# ============================================================================


@pytest.mark.asyncio
async def test_mw112_mw131_gzip_cache_control_sse_bypass_and_csp(tmp_path: Path) -> None:
    container, db = await _build_sqlite_container(tmp_path)
    try:
        app = create_app(container=container)

        @app.get("/_test_sse")
        async def _test_sse() -> StreamingResponse:
            async def _gen() -> AsyncIterator[bytes]:
                yield ("data: " + ("x" * 800) + "\n\n").encode("utf-8")

            return StreamingResponse(_gen(), media_type="text/event-stream")

        async with httpx.AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            # 1. Root HTML: no-cache + strict CSP (script-src 'self', script-src-attr 'none', data:/blob: media/img)
            root_resp = await client.get("/", headers={"Accept-Encoding": "gzip"})
            assert root_resp.status_code == 200
            assert root_resp.headers.get("cache-control") == "no-cache"
            assert root_resp.headers.get("content-encoding") == "gzip"
            csp = root_resp.headers["content-security-policy"]
            assert "script-src 'self'" in csp
            assert "script-src-attr 'none'" in csp
            assert "img-src 'self' blob: data:" in csp
            assert "media-src 'self' blob: data:" in csp
            assert "http://" not in csp and "https://" not in csp

            # 2. /styles/* & /scripts/*: gzip compressed + max-age=300, must-revalidate
            css_resp = await client.get("/styles/app.css", headers={"Accept-Encoding": "gzip"})
            assert css_resp.status_code == 200
            assert css_resp.headers.get("content-encoding") == "gzip"
            assert css_resp.headers.get("cache-control") == "public, max-age=300, must-revalidate"

            js_resp = await client.get("/scripts/app.mjs", headers={"Accept-Encoding": "gzip"})
            assert js_resp.status_code == 200
            assert js_resp.headers.get("content-encoding") == "gzip"
            assert js_resp.headers.get("cache-control") == "public, max-age=300, must-revalidate"

            # 3. /assets/*: max-age=86400
            rel_asset = _find_sample_webapp_asset_relpath()
            asset_resp = await client.get(
                f"/assets/{rel_asset}", headers={"Accept-Encoding": "gzip"}
            )
            assert asset_resp.status_code == 200
            assert asset_resp.headers.get("cache-control") == "public, max-age=86400"

            # 4. SSE text/event-stream MUST bypass GZip so events stream unbuffered
            sse_resp = await client.get(
                "/_test_sse",
                headers={"Accept-Encoding": "gzip", "Accept": "text/event-stream"},
            )
            assert sse_resp.status_code == 200
            assert sse_resp.headers.get("content-encoding") is None
            assert "data: " in sse_resp.text
    finally:
        await db.dispose()


# ============================================================================
# MW-116: Standalone Top-Level manifest.json Inside Exported PIPL ZIP
# ============================================================================


@pytest.mark.asyncio
async def test_mw116_pipl_export_zip_includes_standalone_manifest_json(tmp_path: Path) -> None:
    now = datetime(2026, 11, 15, 9, 0, 0, tzinfo=UTC)
    container, db = await _build_sqlite_container(tmp_path, now=now)
    try:
        user_id, scope, dek, _ = await _provision_user(container)
        person_id = new_id()
        mat_id = new_id()
        media_key = f"{user_id}/records/{mat_id}/sunset.png"
        media_bytes = _make_png_bytes()
        await container.storage.put_encrypted(
            user_id=user_id,
            dek=dek,
            object_key=media_key,
            plaintext=media_bytes,
            content_type="image/png",
        )
        async with container.db.user_session(scope) as sess:
            sess.add(
                PersonRow(
                    id=person_id,
                    user_id=user_id,
                    tier=Tier.GOLD.value,
                    rank="i",
                    state=PersonState.ACTIVE.value,
                    display_name_enc=container.cipher.encrypt_str(
                        dek,
                        "沈清秋",
                        user_id=user_id,
                        table="persons",
                        column="display_name_enc",
                        row_id=person_id,
                    ),
                    monogram="沈",
                    created_at=now,
                    updated_at=now,
                )
            )
            sess.add(
                RecordRow(
                    id=mat_id,
                    user_id=user_id,
                    person_id=person_id,
                    kind=RecordKind.PHOTO.value,
                    title_enc=container.cipher.encrypt_str(
                        dek,
                        "海边夕阳",
                        user_id=user_id,
                        table="records",
                        column="title_enc",
                        row_id=mat_id,
                    ),
                    body_enc=container.cipher.encrypt_str(
                        dek,
                        "金色云霞",
                        user_id=user_id,
                        table="records",
                        column="body_enc",
                        row_id=mat_id,
                    ),
                    media_object_key=media_key,
                    created_at=now,
                    updated_at=now,
                )
            )

        svc = DataRightsService(container)
        built = await svc.build_export_archive(scope=scope)
        assert built.download_token is not None
        zip_bytes, _ = await svc.download_export(
            scope=scope,
            export_id=built.export_id,
            token=built.download_token,
        )
        assert hashlib.sha256(zip_bytes).hexdigest() == built.sha256_hex

        with zipfile.ZipFile(io.BytesIO(zip_bytes), mode="r") as zf:
            names = set(zf.namelist())
            assert {"data.json", "journal.md", "manifest.json", "media/sunset.png"}.issubset(names)

            manifest = json.loads(zf.read("manifest.json").decode("utf-8"))
            assert manifest["schemaVersion"] == "1.0"
            assert manifest["exportedAt"] == now.isoformat()
            assert manifest["archiveStandard"] == ARCHIVE_STANDARD_GBT45438
            assert manifest["archiveStandard"] == "GB/T 45438-2025"

            files_by_path = {entry["path"]: entry for entry in manifest["files"]}
            assert set(files_by_path.keys()) == {"data.json", "journal.md", "media/sunset.png"}
            for path_key, entry in files_by_path.items():
                raw_entry = zf.read(path_key)
                assert entry["bytes"] == len(raw_entry)
                assert entry["sha256"] == hashlib.sha256(raw_entry).hexdigest()
    finally:
        await db.dispose()


# ============================================================================
# MW-124: TokenBucketRateLimiter Wired Onto Sync Export, Photo & Material Routes
# ============================================================================


@pytest.mark.asyncio
async def test_mw124_rate_limiter_enforced_on_export_photo_and_material_routes(
    tmp_path: Path,
) -> None:
    now = datetime.now(UTC).replace(microsecond=0)
    container, db = await _build_sqlite_container(tmp_path, now=now)
    try:
        user_id, scope, dek, access_token = await _provision_user(container)
        person_id = new_id()
        async with container.db.user_session(scope) as sess:
            sess.add(
                PersonRow(
                    id=person_id,
                    user_id=user_id,
                    tier=Tier.GOLD.value,
                    rank="i",
                    state=PersonState.ACTIVE.value,
                    display_name_enc=container.cipher.encrypt_str(
                        dek,
                        "沈清秋",
                        user_id=user_id,
                        table="persons",
                        column="display_name_enc",
                        row_id=person_id,
                    ),
                    monogram="沈",
                    created_at=now,
                    updated_at=now,
                )
            )

        # Configure tight overrides to deterministically verify 429 on 2nd call
        container.extras["export_sync_rate_limit_capacity"] = 1
        container.extras["photo_upload_rate_limit_capacity"] = 1
        container.extras["material_create_rate_limit_capacity"] = 1

        app = create_app(container=container)
        auth = {"Authorization": f"Bearer {access_token}"}
        png_bytes = _make_png_bytes()

        async with httpx.AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            # 1. POST /v1/me/exports (sync export)
            reauth_1, _ = container.tokens.create_reauth_token(user_id=user_id, now=now)
            exp_1 = await client.post(
                "/v1/me/exports",
                headers={**auth, "Idempotency-Key": f"exp-{uuid4()}", "X-Reauth-Token": reauth_1},
                json={"asyncMode": False},
            )
            assert exp_1.status_code == 201, exp_1.text

            reauth_2, _ = container.tokens.create_reauth_token(user_id=user_id, now=now)
            exp_2 = await client.post(
                "/v1/me/exports",
                headers={**auth, "Idempotency-Key": f"exp-{uuid4()}", "X-Reauth-Token": reauth_2},
                json={"asyncMode": False},
            )
            assert exp_2.status_code == 429
            assert exp_2.json()["code"] == "rate_limited"
            assert exp_2.json()["errorCode"] == "rate_limited"

            # 2. POST /v1/persons/{id}/photos/{slot}
            photo_1 = await client.post(
                f"/v1/persons/{person_id}/photos/main",
                headers={**auth, "Idempotency-Key": f"ph-{uuid4()}"},
                files={"file": ("p1.png", png_bytes, "image/png")},
            )
            assert photo_1.status_code == 200, photo_1.text

            photo_2 = await client.post(
                f"/v1/persons/{person_id}/photos/main",
                headers={**auth, "Idempotency-Key": f"ph-{uuid4()}"},
                files={"file": ("p2.png", png_bytes, "image/png")},
            )
            assert photo_2.status_code == 429
            assert photo_2.json()["code"] == "rate_limited"

            # 3. POST /v1/persons/{id}/materials
            mat_1 = await client.post(
                f"/v1/persons/{person_id}/materials",
                headers={**auth, "Idempotency-Key": f"mat-{uuid4()}"},
                json={"kind": "note", "title": "第一条", "body": "内容"},
            )
            assert mat_1.status_code == 201, mat_1.text

            mat_2 = await client.post(
                f"/v1/persons/{person_id}/materials",
                headers={**auth, "Idempotency-Key": f"mat-{uuid4()}"},
                json={"kind": "note", "title": "第二条", "body": "内容"},
            )
            assert mat_2.status_code == 429
            assert mat_2.json()["code"] == "rate_limited"
    finally:
        await db.dispose()


# ============================================================================
# MW-125: Purge Auth Tables & Completed Jobs (>7d) + RFC 7807 code/errorCode
# ============================================================================


@pytest.mark.asyncio
async def test_mw125_purge_soft_deleted_cleans_auth_tables_and_old_completed_jobs(
    tmp_path: Path,
) -> None:
    now = datetime(2026, 11, 15, 9, 0, 0, tzinfo=UTC)
    container, db = await _build_sqlite_container(tmp_path, now=now)
    try:
        user_id, _scope, _dek, _ = await _provision_user(container)

        expired_otp_id = new_id()
        active_otp_id = new_id()
        expired_rt_id = new_id()
        revoked_rt_id = new_id()
        active_rt_id = new_id()
        expired_jti = new_id()
        active_jti = new_id()
        old_done_job_id = new_id()
        old_cancelled_job_id = new_id()
        recent_done_job_id = new_id()
        old_queued_job_id = new_id()

        async with container.db.system_session() as sys_sess:
            sys_sess.add_all(
                [
                    EmailOtpChallengeRow(
                        id=expired_otp_id,
                        email_hmac=b"hmac-exp",
                        otp_hash=b"hash-exp",
                        purpose="login",
                        expires_at=now - timedelta(minutes=1),
                        created_at=now - timedelta(minutes=11),
                    ),
                    EmailOtpChallengeRow(
                        id=active_otp_id,
                        email_hmac=b"hmac-act",
                        otp_hash=b"hash-act",
                        purpose="login",
                        expires_at=now + timedelta(minutes=9),
                        created_at=now,
                    ),
                    RefreshTokenRow(
                        id=expired_rt_id,
                        user_id=user_id,
                        family_id=new_id(),
                        token_hash=b"rt-exp",
                        expires_at=now - timedelta(hours=1),
                        created_at=now - timedelta(days=31),
                    ),
                    RefreshTokenRow(
                        id=revoked_rt_id,
                        user_id=user_id,
                        family_id=new_id(),
                        token_hash=b"rt-rev",
                        revoked_at=now - timedelta(minutes=5),
                        expires_at=now + timedelta(days=20),
                        created_at=now - timedelta(days=1),
                    ),
                    RefreshTokenRow(
                        id=active_rt_id,
                        user_id=user_id,
                        family_id=new_id(),
                        token_hash=b"rt-act",
                        revoked_at=None,
                        expires_at=now + timedelta(days=20),
                        created_at=now,
                    ),
                    ConsumedReauthJtiRow(
                        jti=expired_jti,
                        user_id=user_id,
                        consumed_at=now - timedelta(minutes=10),
                        expires_at=now - timedelta(minutes=5),
                    ),
                    ConsumedReauthJtiRow(
                        jti=active_jti,
                        user_id=user_id,
                        consumed_at=now - timedelta(minutes=1),
                        expires_at=now + timedelta(minutes=4),
                    ),
                    BackgroundJobRow(
                        id=old_done_job_id,
                        user_id=user_id,
                        task_name="capture.process",
                        payload_json={},
                        status=JobStatus.SUCCEEDED.value,
                        run_at=now - timedelta(days=8),
                        created_at=now - timedelta(days=8),
                        updated_at=now - timedelta(days=8),
                    ),
                    BackgroundJobRow(
                        id=old_cancelled_job_id,
                        user_id=user_id,
                        task_name="capture.process",
                        payload_json={},
                        status="cancelled",
                        run_at=now - timedelta(days=10),
                        created_at=now - timedelta(days=10),
                        updated_at=now - timedelta(days=10),
                    ),
                    BackgroundJobRow(
                        id=recent_done_job_id,
                        user_id=user_id,
                        task_name="capture.process",
                        payload_json={},
                        status=JobStatus.SUCCEEDED.value,
                        run_at=now - timedelta(days=2),
                        created_at=now - timedelta(days=2),
                        updated_at=now - timedelta(days=2),
                    ),
                    BackgroundJobRow(
                        id=old_queued_job_id,
                        user_id=user_id,
                        task_name="capture.process",
                        payload_json={},
                        status=JobStatus.QUEUED.value,
                        run_at=now - timedelta(days=10),
                        created_at=now - timedelta(days=10),
                        updated_at=now - timedelta(days=10),
                    ),
                ]
            )

        await _default_purge_soft_deleted(container)

        async with container.db.system_session() as sys_sess:
            otp_ids = set((await sys_sess.scalars(select(EmailOtpChallengeRow.id))).all())
            assert otp_ids == {active_otp_id}

            rt_ids = set((await sys_sess.scalars(select(RefreshTokenRow.id))).all())
            assert rt_ids == {active_rt_id}

            jti_ids = set((await sys_sess.scalars(select(ConsumedReauthJtiRow.jti))).all())
            assert jti_ids == {active_jti}

            job_ids = set((await sys_sess.scalars(select(BackgroundJobRow.id))).all())
            assert job_ids == {recent_done_job_id, old_queued_job_id}
    finally:
        await db.dispose()


def test_mw125_rfc7807_problem_response_consistent_code_and_error_code() -> None:
    resp = problem_response(
        status_code=403,
        error_code="otp_already_consumed",
        title="Forbidden",
        detail="OTP has already been consumed.",
        instance="/v1/auth/email/otp:verify",
        request_id="req-125",
        extensions={"retryAfterSeconds": 60, "code": "tampered", "errorCode": "tampered"},
    )
    assert resp.media_type == "application/problem+json"
    body = json.loads(bytes(resp.body).decode("utf-8"))
    assert body["code"] == "otp_already_consumed"
    assert body["errorCode"] == "otp_already_consumed"
    assert body["requestId"] == "req-125"
    assert body["retryAfterSeconds"] == 60
