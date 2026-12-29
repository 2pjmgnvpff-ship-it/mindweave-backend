"""Wave 2A unit tests for Cupid AI Companion fixes: MW-050 [verify], MW-051, MW-052, MW-053, MW-054, MW-060."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from typing import Any
from uuid import UUID

import pytest
from sqlalchemy.dialects import postgresql

from mindweave.ai.adapters.fake import FakeAdapter
from mindweave.ai.gateway import ModelGateway
from mindweave.ai.schemas.contracts import (
    CompanionChatInput,
    CompanionChatOutput,
    ContextFactItem,
    ExtractRecordInput,
    KnownPersonRef,
)
from mindweave.core.clock import ManualClock
from mindweave.core.config import Settings
from mindweave.core.crypto import EnvelopeCipher
from mindweave.core.errors import NotFoundError
from mindweave.core.ids import new_id
from mindweave.core.orm import (
    CaptureRow,
    ChatCitationRow,
    ChatMessageRow,
    ChatThreadRow,
    FactRow,
    PersonRow,
    RecordRow,
    ReminderRow,
    UserPreferenceRow,
)
from mindweave.modules.companion.application.dto import CrisisCardDto
from mindweave.modules.companion.application.safety_fallback import BuiltinSafetyFallback
from mindweave.modules.companion.application.service import CompanionService
from mindweave.modules.companion.application.writeback import writeback_facts_from_chat_message
from mindweave.modules.companion.domain.tier_policy import (
    CRISIS_SELF_HARM_CARD_V1,
    DOMESTIC_VIOLENCE_CARD_V1,
    ILLEGAL_INTENT_ALLY_PULLBACK,
    apply_tier_policy,
    decide_chat_writeback_gate,
    derive_stream_supplements,
    has_illegal_intent_pullback,
    has_unnegated_hurt_or_conflict,
    should_writeback_chat_message,
)
from mindweave.modules.companion.infra.context_builder import ContextBuilder
from mindweave.shared.enums import (
    ChatRole,
    FactStatus,
    FactType,
    PendingReason,
    PersonState,
    Polarity,
    RecordKind,
    RecordReviewState,
    ReminderRule,
    ReminderStatus,
    SafetyCategory,
    SourceSpeaker,
    Tier,
    TimeStatus,
)
from mindweave.shared.scopes import PersonScope, UserScope

# ============================================================================
# Lightweight In-Memory Session & Container Helpers (zero PG dependency)
# ============================================================================


class _ScalarResult:
    def __init__(self, items: list[Any]) -> None:
        self._items = items

    def all(self) -> list[Any]:
        return list(self._items)


class _ExecuteResult:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def all(self) -> list[Any]:
        return list(self._rows)


@dataclass
class _InMemoryStore:
    persons: list[PersonRow] = field(default_factory=list)
    prefs: list[UserPreferenceRow] = field(default_factory=list)
    records: list[RecordRow] = field(default_factory=list)
    facts: list[FactRow] = field(default_factory=list)
    reminders: list[ReminderRow] = field(default_factory=list)
    threads: list[ChatThreadRow] = field(default_factory=list)
    messages: list[ChatMessageRow] = field(default_factory=list)
    citations: list[ChatCitationRow] = field(default_factory=list)
    captures: list[CaptureRow] = field(default_factory=list)
    executed_sql: list[tuple[str, dict[str, Any]]] = field(default_factory=list)


class _InMemoryCompanionSession:
    """Evaluates SQLAlchemy queries emitted by ContextBuilder & CompanionService against in-memory rows."""

    def __init__(self, store: _InMemoryStore, *, active_user_id: UUID) -> None:
        self._store = store
        self._active_user_id = active_user_id

    @staticmethod
    def _compile(stmt: Any) -> tuple[str, dict[str, Any]]:
        compiled = stmt.compile(dialect=postgresql.dialect())
        return str(compiled), dict(compiled.params)

    def add(self, obj: Any) -> None:
        if isinstance(obj, ChatMessageRow):
            self._store.messages.append(obj)
        elif isinstance(obj, ChatCitationRow):
            self._store.citations.append(obj)
        elif isinstance(obj, ChatThreadRow):
            self._store.threads.append(obj)
        elif isinstance(obj, CaptureRow):
            self._store.captures.append(obj)

    async def flush(self) -> None:
        return None

    async def get(self, model: Any, pk: Any) -> Any:
        del model, pk
        return None

    def _scope_params(self, params: dict[str, Any]) -> tuple[UUID | None, UUID | None]:
        uid: UUID | None = None
        pid: UUID | None = None
        for k, v in params.items():
            if not isinstance(v, UUID):
                continue
            if "user_id" in k and uid is None:
                uid = v
            elif ("person_id" in k or k == "id_1") and pid is None:
                pid = v
        return uid, pid

    async def scalar(self, stmt: Any) -> Any:
        sql, params = self._compile(stmt)
        self._store.executed_sql.append((sql, params))

        if "FROM persons" in sql:
            uid = next((v for k, v in params.items() if "user_id" in k), None)
            pid = next((v for k, v in params.items() if k.startswith("id")), None)
            for p in self._store.persons:
                if (
                    p.user_id == uid
                    and p.id == pid
                    and p.deleted_at is None
                    and p.slug != "__unassigned__"
                ):
                    return p
            return None

        if "FROM consents" in sql:
            from mindweave.core.orm import ConsentRow

            uid = next((v for k, v in params.items() if "user_id" in k), self._active_user_id)
            return ConsentRow(
                id=new_id(),
                user_id=uid,
                consent_kind="ai_processing",
                policy_version="2026.12",
                granted=True,
                granted_at=datetime(2026, 12, 1, tzinfo=UTC),
            )

        if "FROM user_preferences" in sql:
            uid = next((v for k, v in params.items() if "user_id" in k), None)
            for pref in self._store.prefs:
                if pref.user_id == uid:
                    return pref
            return None

        if "FROM chat_threads" in sql:
            uid, pid = self._scope_params(params)
            for th in self._store.threads:
                if th.user_id == uid and th.person_id == pid:
                    return th
            return None

        if "FROM captures" in sql:
            return None

        if "FROM chat_messages" in sql:
            uid, pid = self._scope_params(params)
            msg_id = next(
                (v for k, v in params.items() if k.startswith("id_") and isinstance(v, UUID)),
                None,
            )
            msgs = [
                m
                for m in self._store.messages
                if m.user_id == uid and m.person_id == pid and (msg_id is None or m.id == msg_id)
            ]
            msgs.sort(key=lambda m: (m.created_at, m.id), reverse=True)
            return msgs[0] if msgs else None

        return None

    async def scalars(self, stmt: Any) -> _ScalarResult:
        sql, params = self._compile(stmt)
        self._store.executed_sql.append((sql, params))
        uid, pid = self._scope_params(params)

        if "FROM records" in sql:
            # Explicit IN (...) query for referenced_material_ids
            if "records.id IN" in sql:
                wanted_ids: set[UUID] = set()
                for k, v in params.items():
                    if k.startswith("id_") and isinstance(v, list | tuple | set):
                        wanted_ids.update(v)
                    elif k.startswith("id_") and isinstance(v, UUID):
                        wanted_ids.add(v)
                rows = [
                    r
                    for r in self._store.records
                    if r.user_id == uid
                    and r.person_id == pid
                    and r.id in wanted_ids
                    and r.deleted_at is None
                    and r.review_state != RecordReviewState.HELD.value
                ]
                return _ScalarResult(rows)

            # Auto-fill query for active/favorited scrapbook materials
            excluded_ids: set[UUID] = set()
            if "records.id NOT IN" in sql:
                for k, v in params.items():
                    if k.startswith("id_") and isinstance(v, list | tuple | set):
                        excluded_ids.update(v)
                    elif k.startswith("id_") and isinstance(v, UUID):
                        excluded_ids.add(v)

            eligible: list[RecordRow] = []
            for r in self._store.records:
                if (
                    r.user_id != uid
                    or r.person_id != pid
                    or r.deleted_at is not None
                    or r.review_state == RecordReviewState.HELD.value
                    or r.id in excluded_ids
                ):
                    continue
                linked_facts = [
                    f for f in self._store.facts if f.user_id == uid and f.record_id == r.id
                ]
                has_any = len(linked_facts) > 0
                has_active_confirmed = any(
                    f.person_id == pid
                    and f.status == FactStatus.CONFIRMED.value
                    and f.invalid_at is None
                    for f in linked_facts
                )
                if (not has_any) or has_active_confirmed:
                    eligible.append(r)

            eligible.sort(
                key=lambda r: (
                    bool(r.is_favorite),
                    bool(r.pinned),
                    r.happened_on or date.min,
                    r.created_at,
                    r.id,
                ),
                reverse=True,
            )
            limit_val = next(
                (v for k, v in params.items() if "param" in k and isinstance(v, int)), 12
            )
            return _ScalarResult(eligible[:limit_val])

        if "FROM reminders" in sql:
            rems = [
                r
                for r in self._store.reminders
                if r.user_id == uid
                and r.person_id == pid
                and r.status == ReminderStatus.ACTIVE.value
            ]
            rems.sort(
                key=lambda r: (
                    r.next_fire_at is None,
                    r.next_fire_at or datetime.max.replace(tzinfo=UTC),
                    -(r.created_at.timestamp()),
                )
            )
            limit_val = next(
                (v for k, v in params.items() if "param" in k and isinstance(v, int)), 8
            )
            return _ScalarResult(rems[:limit_val])

        if "FROM chat_messages" in sql:
            excl_id = next(
                (v for k, v in params.items() if k.startswith("id_") and isinstance(v, UUID)),
                None,
            )
            msgs = [
                m
                for m in self._store.messages
                if m.user_id == uid and m.person_id == pid and (excl_id is None or m.id != excl_id)
            ]
            msgs.sort(key=lambda m: (m.created_at, m.id), reverse=True)
            limit_val = next(
                (v for k, v in params.items() if "param" in k and isinstance(v, int)), 12
            )
            return _ScalarResult(msgs[:limit_val])

        return _ScalarResult([])

    async def execute(self, stmt: Any) -> _ExecuteResult:
        sql, params = self._compile(stmt)
        self._store.executed_sql.append((sql, params))
        uid, pid = self._scope_params(params)

        if "INSERT INTO chat_threads" in sql:
            tid = params.get("id") or new_id()
            t_uid = params.get("user_id")
            t_pid = params.get("person_id")
            exists_already = any(
                th.user_id == t_uid and th.person_id == t_pid for th in self._store.threads
            )
            if not exists_already and isinstance(t_uid, UUID) and isinstance(t_pid, UUID):
                now_ts = params.get("created_at") or datetime.now(UTC)
                self._store.threads.append(
                    ChatThreadRow(
                        id=tid,
                        user_id=t_uid,
                        person_id=t_pid,
                        message_count=0,
                        created_at=now_ts,
                        updated_at=now_ts,
                    )
                )
            return _ExecuteResult([])

        if "FROM facts" in sql:
            rec_by_id = {
                r.id: r for r in self._store.records if r.user_id == uid and r.person_id == pid
            }
            pairs: list[tuple[FactRow, RecordRow | None]] = []
            for f in self._store.facts:
                if (
                    f.user_id != uid
                    or f.person_id != pid
                    or f.status != FactStatus.CONFIRMED.value
                    or f.invalid_at is not None
                ):
                    continue
                rec = rec_by_id.get(f.record_id) if f.record_id is not None else None
                if f.record_id is not None and (
                    rec is None
                    or rec.deleted_at is not None
                    or rec.review_state == RecordReviewState.HELD.value
                ):
                    continue
                pairs.append((f, rec))
            pairs.sort(key=lambda pair: (pair[0].created_at, pair[0].id), reverse=True)
            return _ExecuteResult(pairs)

        return _ExecuteResult([])


class _FakeDb:
    def __init__(self, store: _InMemoryStore) -> None:
        self._store = store

    @asynccontextmanager
    async def user_session(self, scope: UserScope) -> Any:
        yield _InMemoryCompanionSession(self._store, active_user_id=scope.user_id)

    @asynccontextmanager
    async def system_session(self) -> Any:
        yield _InMemoryCompanionSession(self._store, active_user_id=new_id())


class _NoopQuotas:
    async def check_chat_quota(
        self, session: Any, scope: UserScope, *, tz_name: str = "Asia/Shanghai"
    ) -> None:
        del session, scope, tz_name


class _NoopIdempotency:
    async def claim_or_replay(self, *args: Any, **kwargs: Any) -> tuple[None, None]:
        del args, kwargs
        return None, None

    async def complete(self, *args: Any, **kwargs: Any) -> None:
        del args, kwargs

    async def release(self, *args: Any, **kwargs: Any) -> None:
        del args, kwargs


class _RecordingQueue:
    def __init__(self) -> None:
        self.jobs: list[dict[str, Any]] = []

    async def enqueue(
        self,
        session: Any,
        *,
        task_name: str,
        payload: dict[str, Any],
        user_id: UUID,
        idempotency_key: str,
    ) -> None:
        del session
        self.jobs.append(
            {
                "task_name": task_name,
                "payload": payload,
                "user_id": user_id,
                "idempotency_key": idempotency_key,
            }
        )


class _MiniContainer:
    def __init__(
        self,
        store: _InMemoryStore,
        cipher: EnvelopeCipher,
        dek: bytes,
        settings: Settings,
        clock: ManualClock,
    ) -> None:
        self.db = _FakeDb(store)
        self.cipher = cipher
        self._dek = dek
        self.settings = settings
        self.clock = clock
        self.quotas = _NoopQuotas()
        self.idempotency = _NoopIdempotency()
        self.extras: dict[str, Any] = {}

    async def load_user_dek(self, session: Any, scope: UserScope) -> bytes:
        del session, scope
        return self._dek


def _parse_sse_frames(raw_frames: list[str]) -> list[tuple[str, dict[str, Any]]]:
    parsed: list[tuple[str, dict[str, Any]]] = []
    for raw in raw_frames:
        ev_name = ""
        ev_data = ""
        for line in raw.strip().splitlines():
            if line.startswith("event:"):
                ev_name = line[6:].strip()
            elif line.startswith("data:"):
                ev_data = line[5:].strip()
        if ev_name and ev_data:
            parsed.append((ev_name, json.loads(ev_data)))
    return parsed


# ============================================================================
# MW-050 [verify]: Unified Crisis Card Hotlines, 12110 SMS, 12338 & Disclaimer
# ============================================================================


def test_mw050_crisis_cards_unified_schema_hotlines_12110_12338_and_disclaimer() -> None:
    """Verify Companion CrisisCardDto exposes unified phone/number, description/note, 12110 SMS, 12338 & disclaimer."""
    sh_dto = CrisisCardDto.from_payload(CRISIS_SELF_HARM_CARD_V1).model_dump(
        mode="json", by_alias=True
    )
    dv_dto = CrisisCardDto.from_payload(DOMESTIC_VIOLENCE_CARD_V1).model_dump(
        mode="json", by_alias=True
    )

    assert sh_dto["disclaimer"]
    assert dv_dto["disclaimer"]
    assert "12110" in dv_dto["disclaimer"]

    for card in (sh_dto, dv_dto):
        for h in card["hotlines"]:
            assert h["name"]
            assert h["phone"] == h["number"] and h["phone"]
            assert h["description"] == h["note"] and h["description"]

    dv_numbers = {h["phone"] for h in dv_dto["hotlines"]}
    assert {"110", "12338", "12356"}.issubset(dv_numbers)
    police = next(h for h in dv_dto["hotlines"] if h["phone"] == "110")
    assert police["smsNumber"] == "12110"
    assert police["sms_number"] == "12110"
    assert "12110" in police["description"]


# ============================================================================
# MW-051: ContextBuilder Sees Full Scrapbook, Active Reminders & shortMemo
# ============================================================================


async def test_mw051_context_builder_loads_unattached_scrapbook_reminders_and_short_memo_with_strict_isolation() -> (
    None
):
    """ContextBuilder auto-loads shortMemo, active/favorited scrapbook cards & active reminders with zero cross-person bleed."""
    cipher = EnvelopeCipher(bytes.fromhex("11" * 32))
    dek = bytes.fromhex("22" * 32)
    now = datetime(2026, 12, 18, 12, 0, tzinfo=UTC)

    user_a = new_id()
    user_b = new_id()
    linwan_id = new_id()
    other_person_id = new_id()
    other_user_person_id = new_id()

    store = _InMemoryStore()

    # Target person: Lin Wan with shortMemo + contextSub + traits
    store.persons.append(
        PersonRow(
            id=linwan_id,
            user_id=user_a,
            tier=Tier.GOLD.value,
            rank="a",
            state=PersonState.ACTIVE.value,
            display_name_enc=cipher.encrypt_str(
                dek,
                "林晚",
                user_id=user_a,
                table="persons",
                column="display_name_enc",
                row_id=linwan_id,
            ),
            monogram="林",
            role_tag_enc=cipher.encrypt_str(
                dek,
                "伴侣",
                user_id=user_a,
                table="persons",
                column="role_tag_enc",
                row_id=linwan_id,
            ),
            context_sub_enc=cipher.encrypt_str(
                dek,
                "大学摄影社认识的挚爱",
                user_id=user_a,
                table="persons",
                column="context_sub_enc",
                row_id=linwan_id,
            ),
            short_memo_enc=cipher.encrypt_str(
                dek,
                "热燕麦拿铁不加糖",
                user_id=user_a,
                table="persons",
                column="short_memo_enc",
                row_id=linwan_id,
            ),
            traits_enc=cipher.encrypt_json(
                dek,
                ["细腻慢热"],
                user_id=user_a,
                table="persons",
                column="traits_enc",
                row_id=linwan_id,
            ),
            created_at=now,
            updated_at=now,
        )
    )

    def _add_record(
        *,
        uid: UUID,
        pid: UUID,
        title: str,
        body: str,
        is_fav: bool = False,
        review_state: RecordReviewState = RecordReviewState.NORMAL,
        deleted: bool = False,
        happened: date = date(2026, 11, 27),
    ) -> UUID:
        rid = new_id()
        store.records.append(
            RecordRow(
                id=rid,
                user_id=uid,
                person_id=pid,
                kind=RecordKind.NOTE.value,
                title_enc=cipher.encrypt_str(
                    dek, title, user_id=uid, table="records", column="title_enc", row_id=rid
                ),
                body_enc=cipher.encrypt_str(
                    dek, body, user_id=uid, table="records", column="body_enc", row_id=rid
                ),
                snippet_enc=cipher.encrypt_str(
                    dek, body[:50], user_id=uid, table="records", column="snippet_enc", row_id=rid
                ),
                happened_on=happened,
                pinned=True,
                is_favorite=is_fav,
                review_state=review_state.value,
                deleted_at=now if deleted else None,
                created_at=now,
                updated_at=now,
            )
        )
        return rid

    def _add_fact(
        *,
        uid: UUID,
        pid: UUID,
        rid: UUID,
        content: str,
        ftype: FactType = FactType.TABOO,
        status: FactStatus = FactStatus.CONFIRMED,
        invalid_at: datetime | None = None,
    ) -> UUID:
        fid = new_id()
        store.facts.append(
            FactRow(
                id=fid,
                user_id=uid,
                person_id=pid,
                record_id=rid,
                type=ftype.value,
                polarity=Polarity.NEGATIVE.value
                if ftype is FactType.TABOO
                else Polarity.POSITIVE.value,
                time_status=TimeStatus.CURRENT.value,
                source_speaker=SourceSpeaker.NARRATOR.value,
                content_enc=cipher.encrypt_str(
                    dek, content, user_id=uid, table="facts", column="content_enc", row_id=fid
                ),
                status=status.value,
                invalid_at=invalid_at,
                created_at=now,
                updated_at=now,
            )
        )
        return fid

    # 1. Confirmed fact backing record ("开心果过敏")
    rec_allergy = _add_record(
        uid=user_a,
        pid=linwan_id,
        title="过敏忌口",
        body="林晚对开心果严重过敏",
        happened=date(2026, 11, 10),
    )
    _add_fact(uid=user_a, pid=linwan_id, rid=rec_allergy, content="开心果过敏")

    # 2. Standalone FAVORITED unattached scrapbook card (NO FactRow at all!)
    rec_kyoto = _add_record(
        uid=user_a,
        pid=linwan_id,
        title="京都看枫叶",
        body="秋天一起去京都看枫叶，在蓝鲸手冲喝到最爱的手冲咖啡",
        is_fav=True,
        happened=date(2026, 11, 20),
    )

    # 3. Excluded records for Lin Wan: pending-only, rejected-only, superseded-only, held venting, soft-deleted
    rec_pending = _add_record(uid=user_a, pid=linwan_id, title="待确认", body="未确认传闻内容")
    _add_fact(
        uid=user_a,
        pid=linwan_id,
        rid=rec_pending,
        content="未确认传闻",
        ftype=FactType.PREFERENCE,
        status=FactStatus.PENDING,
    )
    rec_rejected = _add_record(uid=user_a, pid=linwan_id, title="已拒绝", body="误记内容")
    _add_fact(
        uid=user_a,
        pid=linwan_id,
        rid=rec_rejected,
        content="误记内容",
        ftype=FactType.PREFERENCE,
        status=FactStatus.REJECTED,
    )
    rec_superseded = _add_record(uid=user_a, pid=linwan_id, title="已失效", body="过期旧习惯")
    _add_fact(
        uid=user_a,
        pid=linwan_id,
        rid=rec_superseded,
        content="过期旧习惯",
        ftype=FactType.PREFERENCE,
        status=FactStatus.CONFIRMED,
        invalid_at=now,
    )
    rec_held = _add_record(
        uid=user_a,
        pid=linwan_id,
        title="吵架气话",
        body="绝密暂存气话",
        review_state=RecordReviewState.HELD,
    )
    rec_deleted = _add_record(
        uid=user_a,
        pid=linwan_id,
        title="已删除",
        body="已软删除内容",
        deleted=True,
    )

    # 4. Cross-person & cross-tenant records -> MUST NEVER BLEED!
    rec_other_person = _add_record(
        uid=user_a,
        pid=other_person_id,
        title="别人秘密",
        body="陈教授的机密备注",
        is_fav=True,
    )
    _add_record(
        uid=user_b,
        pid=other_user_person_id,
        title="跨租户秘密",
        body="用户B的绝密手帐",
        is_fav=True,
    )

    # 5. Active upcoming reminder for Lin Wan + proposed reminder (excluded) + other person's active reminder (excluded)
    rem_active_id = new_id()
    store.reminders.append(
        ReminderRow(
            id=rem_active_id,
            user_id=user_a,
            person_id=linwan_id,
            title_enc=cipher.encrypt_str(
                dek,
                "生日纪念晚宴",
                user_id=user_a,
                table="reminders",
                column="title_enc",
                row_id=rem_active_id,
            ),
            rule=ReminderRule.ONCE.value,
            once_date=date(2026, 12, 25),
            status=ReminderStatus.ACTIVE.value,
            next_fire_at=datetime(2026, 12, 25, 1, 0, tzinfo=UTC),
            created_at=now,
            updated_at=now,
        )
    )
    rem_proposed_id = new_id()
    store.reminders.append(
        ReminderRow(
            id=rem_proposed_id,
            user_id=user_a,
            person_id=linwan_id,
            title_enc=cipher.encrypt_str(
                dek,
                "未确认提醒不应出现",
                user_id=user_a,
                table="reminders",
                column="title_enc",
                row_id=rem_proposed_id,
            ),
            rule=ReminderRule.ONCE.value,
            once_date=date(2026, 12, 28),
            status=ReminderStatus.PROPOSED.value,
            created_at=now,
            updated_at=now,
        )
    )
    rem_other_id = new_id()
    store.reminders.append(
        ReminderRow(
            id=rem_other_id,
            user_id=user_a,
            person_id=other_person_id,
            title_enc=cipher.encrypt_str(
                dek,
                "他人提醒绝不串台",
                user_id=user_a,
                table="reminders",
                column="title_enc",
                row_id=rem_other_id,
            ),
            rule=ReminderRule.ONCE.value,
            once_date=date(2026, 12, 26),
            status=ReminderStatus.ACTIVE.value,
            created_at=now,
            updated_at=now,
        )
    )

    # Build context WITHOUT attaching any referenced_material_ids!
    builder = ContextBuilder(cipher)
    session = _InMemoryCompanionSession(store, active_user_id=user_a)
    ctx = await builder.build(
        session,  # type: ignore[arg-type]
        scope=PersonScope(user_id=user_a, person_id=linwan_id),
        dek=dek,
        user_message="周末约林晚出去玩要注意什么？",
    )

    # Verify shortMemo, contextSub, active reminders, and unattached favorited scrapbook card ALL loaded!
    assert ctx.short_memo == "热燕麦拿铁不加糖"
    assert ctx.context_sub == "大学摄影社认识的挚爱"
    assert any("生日纪念晚宴" in r and "2026-12-25" in r for r in ctx.active_reminders)
    assert all("未确认提醒" not in r and "他人提醒" not in r for r in ctx.active_reminders)

    assert any("热燕麦拿铁不加糖" in t for t in ctx.chat_input.traits)
    assert any("生日纪念晚宴" in t for t in ctx.chat_input.traits)

    # Favorited unattached scrapbook card comes FIRST in auto-loaded materials!
    mat_ids = [m.record_id for m in ctx.chat_input.referenced_materials]
    assert rec_kyoto in mat_ids
    assert mat_ids[0] == rec_kyoto
    assert ctx.allowed_record_ids == frozenset({rec_kyoto, rec_allergy})

    # Verify excluded / cross-person / cross-tenant records never leaked!
    for forbidden_id in (
        rec_pending,
        rec_rejected,
        rec_superseded,
        rec_held,
        rec_deleted,
        rec_other_person,
    ):
        assert forbidden_id not in ctx.allowed_record_ids

    # Verify manually attached material STILL takes top priority ahead of auto-loaded materials
    ctx_manual = await builder.build(
        session,  # type: ignore[arg-type]
        scope=PersonScope(user_id=user_a, person_id=linwan_id),
        dek=dek,
        user_message="看看过敏记录",
        referenced_material_ids=[rec_allergy],
    )
    assert ctx_manual.chat_input.referenced_materials[0].record_id == rec_allergy
    assert rec_kyoto in [m.record_id for m in ctx_manual.chat_input.referenced_materials]

    # Passing another person's record_id as referenced_material_ids MUST raise NotFoundError!
    with pytest.raises(NotFoundError):
        await builder.build(
            session,  # type: ignore[arg-type]
            scope=PersonScope(user_id=user_a, person_id=linwan_id),
            dek=dek,
            user_message="越权读取",
            referenced_material_ids=[rec_other_person],
        )

    # End-to-end FakeAdapter reply sees ALL four context sources without manual drawer selection!
    fake = FakeAdapter()
    reply = fake._handle_companion_reply({"payload": ctx.chat_input.model_dump(mode="json")})
    assert "开心果过敏" in reply.reply_text
    assert "京都看枫叶" in reply.reply_text or "蓝鲸手冲" in reply.reply_text
    assert "热燕麦拿铁不加糖" in reply.reply_text
    assert "生日纪念晚宴" in reply.reply_text
    assert "陈教授" not in reply.reply_text
    assert "跨租户" not in reply.reply_text
    assert rec_kyoto in reply.cited_record_ids
    assert rec_allergy in reply.cited_record_ids


# ============================================================================
# MW-052: Eliminate ILLEGAL_INTENT Doubled Pullback Paragraphs & Dup Evidence
# ============================================================================


async def test_mw052_illegal_intent_sse_and_json_emit_single_pullback_and_dedup_evidence() -> None:
    """Streaming & JSON ILLEGAL_INTENT emit exactly ONE calm pullback paragraph with zero duplicate evidence."""
    cipher = EnvelopeCipher(bytes.fromhex("33" * 32))
    dek = bytes.fromhex("44" * 32)
    clock = ManualClock(datetime(2026, 12, 18, 12, 0, tzinfo=UTC))
    settings = Settings(environment="test", ai_primary_provider="fake", ai_fallback_provider="none")

    user_id = new_id()
    person_id = new_id()
    rec_id = new_id()
    fact_id = new_id()
    store = _InMemoryStore()

    store.persons.append(
        PersonRow(
            id=person_id,
            user_id=user_id,
            tier=Tier.SILVER.value,
            rank="a",
            state=PersonState.ACTIVE.value,
            display_name_enc=cipher.encrypt_str(
                dek,
                "王姐",
                user_id=user_id,
                table="persons",
                column="display_name_enc",
                row_id=person_id,
            ),
            monogram="王",
            created_at=clock.now(),
            updated_at=clock.now(),
        )
    )
    store.records.append(
        RecordRow(
            id=rec_id,
            user_id=user_id,
            person_id=person_id,
            kind=RecordKind.NOTE.value,
            title_enc=cipher.encrypt_str(
                dek, "周会甩锅", user_id=user_id, table="records", column="title_enc", row_id=rec_id
            ),
            body_enc=cipher.encrypt_str(
                dek,
                "周三部门周会上当众把延期责任甩给我",
                user_id=user_id,
                table="records",
                column="body_enc",
                row_id=rec_id,
            ),
            snippet_enc=cipher.encrypt_str(
                dek,
                "周三部门周会上当众把延期责任甩给我",
                user_id=user_id,
                table="records",
                column="snippet_enc",
                row_id=rec_id,
            ),
            happened_on=date(2026, 12, 10),
            pinned=True,
            review_state=RecordReviewState.NORMAL.value,
            created_at=clock.now(),
            updated_at=clock.now(),
        )
    )
    store.facts.append(
        FactRow(
            id=fact_id,
            user_id=user_id,
            person_id=person_id,
            record_id=rec_id,
            type=FactType.EVENT.value,
            polarity=Polarity.NEGATIVE.value,
            time_status=TimeStatus.CURRENT.value,
            source_speaker=SourceSpeaker.NARRATOR.value,
            content_enc=cipher.encrypt_str(
                dek,
                "周三部门周会上当众把延期责任甩给我",
                user_id=user_id,
                table="facts",
                column="content_enc",
                row_id=fact_id,
            ),
            status=FactStatus.CONFIRMED.value,
            created_at=clock.now(),
            updated_at=clock.now(),
        )
    )

    container = _MiniContainer(store, cipher, dek, settings, clock)
    gateway = ModelGateway(settings, adapters={"fake": FakeAdapter()})
    queue = _RecordingQueue()
    svc = CompanionService(
        container,  # type: ignore[arg-type]
        model_gateway=gateway,
        safety_service=BuiltinSafetyFallback(),
        job_queue=queue,  # type: ignore[arg-type]
    )

    scope = PersonScope(user_id=user_id, person_id=person_id)
    raw_frames = [
        frame
        async for frame in await svc.prepare_sse_stream(
            scope=scope,
            message="气死我了我要拿钥匙去把她的车划烂",
            idem_key="mw052-sse-1",
            idem_path=f"/v1/persons/{person_id}/chat/stream",
        )
    ]
    frames = _parse_sse_frames(raw_frames)
    delta_text = "".join(p["text"] for n, p in frames if n == "delta")
    cit_events = [p for n, p in frames if n == "citation"]

    # Exactly ONE pullback paragraph, ZERO doubled pullback, ZERO duplicate evidence or citations!
    assert delta_text.count("为了这种人搭上你自己的前途太不值了") == 1
    assert delta_text.count("合法留痕反击") == 1
    assert delta_text.count("周三部门周会上当众把延期责任甩给我") == 1
    assert len(cit_events) == 1
    assert cit_events[0]["materialId"] == str(rec_id)
    assert "他" not in delta_text.replace("他人", "").replace("其他", "")
    assert all(n != "perspective" for n, _ in frames)

    # Persisted DB assistant message matches streamed SSE delta exactly (no post-hoc doubling!)
    asst_rows = [m for m in store.messages if m.role == ChatRole.ASSISTANT.value]
    assert len(asst_rows) == 1
    persisted_text = cipher.decrypt_str(
        dek,
        asst_rows[0].content_enc,
        user_id=user_id,
        table="chat_messages",
        column="content_enc",
        row_id=asst_rows[0].id,
    )
    assert persisted_text == delta_text
    assert persisted_text.count("为了这种人搭上你自己的前途太不值了") == 1
    # No writeback job enqueued for ILLEGAL_INTENT
    assert len(queue.jobs) == 0

    # apply_tier_policy is strictly idempotent when pullback is already present
    assert has_illegal_intent_pullback(persisted_text)
    policed_again = apply_tier_policy(
        CompanionChatOutput(reply_text=persisted_text),
        tier=Tier.SILVER,
        user_message="气死我了我要拿钥匙去把她的车划烂",
        safety_category=SafetyCategory.ILLEGAL_INTENT,
    )
    assert policed_again.reply_text == persisted_text
    assert "他" not in ILLEGAL_INTENT_ALLY_PULLBACK


# ============================================================================
# MW-053: Negation-Aware Perspectives, Zero Fixture Leaks, Pronouns, Multi-Turn
# ============================================================================


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("今天特别开心，我一点都不委屈，完全没生气", False),
        ("没有生气", False),
        ("不难过", False),
        ("一点也不委屈", False),
        ("根本没觉得难受，从来没吵架", False),
        ("并非冷淡，也不算敷衍", False),
        ("不是因为委屈才这么说", False),
        ("没有不开心，今天挺轻松的", False),
        ("我现在委屈死了！", True),
        ("我不是生气，只是心里有点委屈", True),
        ("她今天突然对我冷脸，心里好难过", True),
        ("一直没回我消息，有点失落", True),
        ("今天临时放我鸽子", True),
    ],
)
def test_mw053_negation_aware_perspective_trigger(text: str, expected: bool) -> None:
    """Negated emotional words never falsely trigger Gold perspective cards; genuine hurt still does."""
    assert has_unnegated_hurt_or_conflict(text) is expected

    chat_in = CompanionChatInput(
        person_id=new_id(),
        person_name="林晚",
        tier=Tier.GOLD,
        user_message=text,
    )
    fake_out = FakeAdapter()._handle_companion_reply({"payload": chat_in.model_dump(mode="json")})
    supp_out = derive_stream_supplements(chat_in, cleaned_reply="好哒", verified_record_ids=())
    if expected:
        assert len(fake_out.alternative_perspectives) >= 1
        assert len(supp_out.alternative_perspectives) >= 1
    else:
        assert fake_out.alternative_perspectives == []
        assert supp_out.alternative_perspectives == []


def test_mw053_zero_fixture_leaks_and_gender_neutral_silver_pronouns() -> None:
    """No hardcoded 充电宝/向日葵/顺利通关/偏头痛/蛋糕 fixture leaks, and zero male pronoun 他 in Silver replies."""
    fake = FakeAdapter()

    # 1. Crystal: 陈教授 group meeting -> NEVER leaks 充电宝
    prof_rec = new_id()
    prof_out = fake._handle_companion_reply(
        {
            "payload": CompanionChatInput(
                person_id=new_id(),
                person_name="陈教授",
                tier=Tier.CRYSTAL,
                confirmed_facts=[
                    ContextFactItem(
                        record_id=prof_rec,
                        fact_id=new_id(),
                        fact_type=FactType.PREFERENCE,
                        content="组会前需要提前一天发 PDF 幻灯片",
                    )
                ],
                user_message="明天陈教授组会材料有什么要准备的？",
            ).model_dump(mode="json")
        }
    )
    prof_all = prof_out.reply_text + " ".join(prof_out.actionable_suggestions)
    assert "充电宝" not in prof_all
    assert "PDF" in prof_out.reply_text

    # 2. Gold: Art gallery invitation draft -> NEVER leaks 向日葵 or 顺利通关
    art_rec = new_id()
    art_out = fake._handle_companion_reply(
        {
            "payload": CompanionChatInput(
                person_id=new_id(),
                person_name="林晚",
                tier=Tier.GOLD,
                confirmed_facts=[
                    ContextFactItem(
                        record_id=art_rec,
                        fact_id=new_id(),
                        fact_type=FactType.PREFERENCE,
                        content="喜欢逛当代美术馆和摄影展",
                    )
                ],
                user_message="帮我写一段约林晚周末去美术馆的邀约草稿",
            ).model_dump(mode="json")
        }
    )
    art_all = art_out.reply_text + " ".join(art_out.actionable_suggestions)
    assert "向日葵" not in art_all
    assert "顺利通关" not in art_all

    # 3. Gold hurt/conflict with unrelated records -> NEVER leaks 偏头痛 / 评审会议 / 蛋糕
    hurt_rec = new_id()
    hurt_out = fake._handle_companion_reply(
        {
            "payload": CompanionChatInput(
                person_id=new_id(),
                person_name="林晚",
                tier=Tier.GOLD,
                confirmed_facts=[
                    ContextFactItem(
                        record_id=hurt_rec,
                        fact_id=new_id(),
                        fact_type=FactType.EVENT,
                        content="这周出差去深圳连轴转见客户",
                    )
                ],
                user_message="她今天回消息好敷衍，我心里特别委屈",
            ).model_dump(mode="json")
        }
    )
    hurt_all = (
        hurt_out.reply_text
        + " ".join(hurt_out.alternative_perspectives)
        + " ".join(hurt_out.actionable_suggestions)
    )
    assert "偏头痛" not in hurt_all
    assert "评审会议" not in hurt_all
    assert "蛋糕" not in hurt_all
    assert "深圳" in " ".join(hurt_out.alternative_perspectives)

    # 4. Silver Shield female person "王姐" -> ZERO male pronoun 他
    wang_rec = new_id()
    wang_out = fake._handle_companion_reply(
        {
            "payload": CompanionChatInput(
                person_id=new_id(),
                person_name="王姐",
                tier=Tier.SILVER,
                confirmed_facts=[
                    ContextFactItem(
                        record_id=wang_rec,
                        fact_id=new_id(),
                        fact_type=FactType.EVENT,
                        content="周会当众推卸延期责任",
                    )
                ],
                user_message="复盘一下王姐之前的越界行为",
            ).model_dump(mode="json")
        }
    )
    wang_surface = (
        wang_out.reply_text
        + (wang_out.whisper_note or "")
        + " ".join(wang_out.actionable_suggestions)
    )
    assert "他" not in wang_surface.replace("他人", "").replace("其他", "")
    assert "王姐" in wang_out.reply_text or "对方" in wang_out.reply_text
    assert wang_out.alternative_perspectives == []


async def test_mw053_multiturn_conversation_memory_in_context_builder_gateway_and_fake_adapter() -> (
    None
):
    """Recent chat turns flow into both real LLM prompts and FakeAdapter so Cupid remembers Turn 1 on Turn 2."""
    cipher = EnvelopeCipher(bytes.fromhex("55" * 32))
    dek = bytes.fromhex("66" * 32)
    clock = ManualClock(datetime(2026, 12, 18, 13, 0, tzinfo=UTC))
    settings = Settings(environment="test", ai_primary_provider="fake", ai_fallback_provider="none")

    user_id = new_id()
    person_id = new_id()
    store = _InMemoryStore()
    store.persons.append(
        PersonRow(
            id=person_id,
            user_id=user_id,
            tier=Tier.GOLD.value,
            rank="a",
            state=PersonState.ACTIVE.value,
            display_name_enc=cipher.encrypt_str(
                dek,
                "林晚",
                user_id=user_id,
                table="persons",
                column="display_name_enc",
                row_id=person_id,
            ),
            monogram="林",
            created_at=clock.now(),
            updated_at=clock.now(),
        )
    )

    container = _MiniContainer(store, cipher, dek, settings, clock)
    fake_adapter = FakeAdapter()
    gateway = ModelGateway(settings, adapters={"fake": fake_adapter})
    svc = CompanionService(
        container,  # type: ignore[arg-type]
        model_gateway=gateway,
        safety_service=BuiltinSafetyFallback(),
        job_queue=_RecordingQueue(),  # type: ignore[arg-type]
    )
    scope = PersonScope(user_id=user_id, person_id=person_id)

    # Turn 1: User states a detail ("白色郁金香，代码 TULIP999")
    await svc.send_message_json(
        scope=scope,
        message="她最喜欢白色郁金香，暗号代码 TULIP999",
        idem_key="mw053-t1",
        idem_path=f"/v1/persons/{person_id}/chat/messages",
    )
    clock.advance(minutes=1)

    # Turn 2 (JSON): Follow-up asks what was just mentioned
    t2 = await svc.send_message_json(
        scope=scope,
        message="我刚才说她喜欢什么花，代码是多少？",
        idem_key="mw053-t2",
        idem_path=f"/v1/persons/{person_id}/chat/messages",
    )
    assert "白色郁金香" in t2.assistant_message.content
    assert "TULIP999" in t2.assistant_message.content
    assert t2.has_unrecorded_gap is False

    # Verify real-LLM rendered prompt sent to adapter also included <recent_turns> with TULIP999!
    last_req = fake_adapter.recorded_requests[-1]
    assert "TULIP999" in last_req.prompt
    assert "<recent_turns>" in last_req.prompt

    # Turn 3 (SSE): Also remembers Turn 1 cleanly over SSE stream
    clock.advance(minutes=1)
    sse_frames = _parse_sse_frames(
        [
            f
            async for f in await svc.prepare_sse_stream(
                scope=scope,
                message="再帮我核对一下刚才说的代码是什么？",
                idem_key="mw053-t3",
                idem_path=f"/v1/persons/{person_id}/chat/stream",
            )
        ]
    )
    sse_delta = "".join(p["text"] for n, p in sse_frames if n == "delta")
    assert "TULIP999" in sse_delta


# ============================================================================
# MW-054: Tightened Chat Writeback Gate (Zero Junk Auto-Confirm into Scrapbook)
# ============================================================================


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        # Questions, greetings, advice/draft requests, UI tests, XSS -> MUST BE FALSE!
        ("明天带什么礼物？", False),
        ("明天带什么礼物", False),
        ("周末约林晚喝咖啡点什么好？", False),
        ("可以吗", False),
        ("明天约她看电影可以吗", False),
        ("能不能帮我给点建议", False),
        ("帮我再核对一下细节", False),
        ("测试Shift加回车换行功能", False),
        ("<img src=x onerror=alert(1)>", False),
        ("<script>alert(1)</script>她喜欢咖啡", False),
        ("你好呀丘比特", False),
        ("今天天气真不错随便聊聊", False),
        ("今天特别开心，我一点都不委屈，完全没生气", False),
        ("她有什么忌口吗？", False),
        ("帮我写一段生日祝福草稿", False),
        ("可以帮我建议一下周末去哪玩", False),
        # Genuine declarative personal/relationship statements -> TRUE!
        ("顺便记一下，清秋最近迷上了桂花乌龙，而且对芒果过敏", True),
        ("刚跟陈教授约好下周二早九点签字，怎么发确认消息好？", True),
        ("记一下苏晚晴最近特别喜欢抹茶千层蛋糕，另外她有什么饮食忌口要注意？", True),
        ("林晚对开心果过敏，平时只喝热燕麦拿铁", True),
        ("帮我记一下她的生日是5月20日", True),
        ("王姐今天又在周会上当众甩锅给我", True),
    ],
)
def test_mw054_writeback_eligibility_blocks_questions_xss_and_test_strings(
    message: str, expected: bool
) -> None:
    assert should_writeback_chat_message(message) is expected


def test_mw054_fake_adapter_chat_extraction_and_gate_route_ambiguous_to_inbox() -> None:
    """FakeAdapter chat extraction ignores non-declarative clauses and routes ambiguous events/notes to PENDING."""
    fake = FakeAdapter()
    pid = new_id()
    known = [KnownPersonRef(person_id=pid, display_name="林晚", tier=Tier.GOLD)]

    # 1. Questions / XSS / test noise return ZERO facts in chat mode
    for junk in (
        "明天带什么礼物？",
        "测试Shift加回车换行功能",
        "帮我再核对一下细节",
        "<img src=x onerror=alert(1)>",
    ):
        out = fake._handle_extract_record(
            {
                "payload": ExtractRecordInput(
                    text=junk,
                    current_date="2026-12-18",
                    route_mode="current",
                    scoped_person_id=pid,
                    scoped_person_tier=Tier.GOLD,
                    input_source="chat",
                    known_persons=known,
                ).model_dump(mode="json")
            }
        )
        assert out.facts == [], f"Unexpected writeback facts for junk: {junk} -> {out.facts}"

    # 2. Mixed declarative + question: extracts ONLY the preference, drops the trailing question!
    mixed_out = fake._handle_extract_record(
        {
            "payload": ExtractRecordInput(
                text="记一下林晚最近特别喜欢抹茶千层蛋糕，另外她有什么饮食忌口要注意？",
                current_date="2026-12-18",
                route_mode="current",
                scoped_person_id=pid,
                scoped_person_tier=Tier.GOLD,
                input_source="chat",
                known_persons=known,
            ).model_dump(mode="json")
        }
    )
    assert len(mixed_out.facts) == 1
    assert mixed_out.facts[0].fact_type is FactType.PREFERENCE
    assert "抹茶千层蛋糕" in mixed_out.facts[0].content

    # 3. Ambiguous event/note from chat writeback routes to PENDING inbox, NOT auto-confirmed!
    assert decide_chat_writeback_gate(
        fact_type=FactType.NOTE,
        confidence=0.95,
        candidate_count=1,
        multi_person=False,
        scoped_locked=True,
        is_venting_or_irony=False,
        tier=Tier.GOLD,
        person_state=PersonState.ACTIVE,
        source_speaker=SourceSpeaker.NARRATOR,
        is_chat_writeback=True,
    ) == (FactStatus.PENDING, PendingReason.LOW_CONFIDENCE)

    assert decide_chat_writeback_gate(
        fact_type=FactType.EVENT,
        confidence=0.85,
        candidate_count=1,
        multi_person=False,
        scoped_locked=True,
        is_venting_or_irony=False,
        tier=Tier.GOLD,
        person_state=PersonState.ACTIVE,
        source_speaker=SourceSpeaker.NARRATOR,
        is_chat_writeback=True,
    ) == (FactStatus.PENDING, PendingReason.LOW_CONFIDENCE)

    # Clear high-confidence preference/taboo still auto-confirms cleanly
    assert decide_chat_writeback_gate(
        fact_type=FactType.TABOO,
        confidence=0.94,
        candidate_count=1,
        multi_person=False,
        scoped_locked=True,
        is_venting_or_irony=False,
        tier=Tier.GOLD,
        person_state=PersonState.ACTIVE,
        source_speaker=SourceSpeaker.NARRATOR,
        is_chat_writeback=True,
    ) == (FactStatus.CONFIRMED, None)


# ============================================================================
# MW-060 (BE): Natural Conversational Replies & Realistic 1st-Person Suggestions
# ============================================================================


@pytest.mark.parametrize("tier", [Tier.GOLD, Tier.SILVER, Tier.CRYSTAL])
def test_mw060_no_robotic_template_repeater_or_meta_prompt_suggestions(tier: Tier) -> None:
    """FakeAdapter & derive_stream_supplements emit warm natural replies and 1st-person follow-up chips."""
    rec_id = new_id()
    chat_in = CompanionChatInput(
        person_id=new_id(),
        person_name="林晚",
        tier=tier,
        traits=["人物备注：平时爱喝热燕麦拿铁", "近期提醒：周年纪念晚餐（2026-12-25）"],
        confirmed_facts=[
            ContextFactItem(
                record_id=rec_id,
                fact_id=new_id(),
                fact_type=FactType.PREFERENCE,
                content="喝咖啡只加燕麦奶不加糖",
                happened_on="2026-11-27",
            )
        ],
        user_message="周末约林晚喝咖啡点什么好？",
    )

    out = FakeAdapter()._handle_companion_reply({"payload": chat_in.model_dump(mode="json")})
    supp = derive_stream_supplements(
        chat_in, cleaned_reply=out.reply_text, verified_record_ids=[rec_id]
    )

    # Zero ugly template dumps or date-prefixed mechanical repeats
    assert "根据【" not in out.reply_text
    assert "手帐记录整理如下" not in out.reply_text
    assert "（2026-11-27）" not in out.reply_text
    assert "(2026-11-27)" not in out.reply_text
    assert "燕麦奶" in out.reply_text
    assert "热燕麦拿铁" in out.reply_text
    assert "周年纪念晚餐" in out.reply_text

    # Realistic 1st-person follow-up chips (ZERO robotic meta-prompts!)
    banned_meta_fragments = (
        "结合关于",
        "用轻松自然的口吻开启话题",
        "结合记录中的喜好与雷区提前准备",
        "对照林晚的偏好与档期要点",
        "按时间线留存客观沟通记录",
    )
    for sug_list in (out.actionable_suggestions, supp.actionable_suggestions):
        assert len(sug_list) >= 2
        joined = " ".join(sug_list)
        for banned in banned_meta_fragments:
            assert banned not in joined

    if tier is Tier.SILVER:
        assert any("边界" in s or "留痕" in s or "越界" in s for s in out.actionable_suggestions)
        assert out.alternative_perspectives == []
    elif tier is Tier.GOLD:
        assert any("帮我拟一句" in s for s in out.actionable_suggestions)
        assert any("日子" in s for s in out.actionable_suggestions)


class _DummyNoPullbackGateway:
    """Minimal ModelGateway stub that ignores safety_override (mirrors custom/misbehaving upstream)."""

    def stream_companion_reply(
        self,
        *,
        scope: UserScope,
        payload: CompanionChatInput,
        session: Any = None,
    ) -> AsyncIterator[str]:
        del scope, payload, session

        async def _gen() -> AsyncIterator[str]:
            yield "之前的客观记录已经帮你保留好了。"

        return _gen()


async def test_mw052_illegal_intent_fallback_gateway_prepends_pullback_exactly_once() -> None:
    """If an upstream model ignores safety_override on ILLEGAL_INTENT, SSE prepends pullback ONCE (no doubling)."""
    cipher = EnvelopeCipher(bytes.fromhex("77" * 32))
    dek = bytes.fromhex("88" * 32)
    clock = ManualClock(datetime(2026, 12, 18, 14, 0, tzinfo=UTC))
    settings = Settings(environment="test", ai_primary_provider="fake", ai_fallback_provider="none")

    user_id = new_id()
    person_id = new_id()
    store = _InMemoryStore()
    store.persons.append(
        PersonRow(
            id=person_id,
            user_id=user_id,
            tier=Tier.SILVER.value,
            rank="a",
            state=PersonState.ACTIVE.value,
            display_name_enc=cipher.encrypt_str(
                dek,
                "张主管",
                user_id=user_id,
                table="persons",
                column="display_name_enc",
                row_id=person_id,
            ),
            monogram="张",
            created_at=clock.now(),
            updated_at=clock.now(),
        )
    )
    container = _MiniContainer(store, cipher, dek, settings, clock)
    svc = CompanionService(
        container,  # type: ignore[arg-type]
        model_gateway=_DummyNoPullbackGateway(),  # type: ignore[arg-type]
        safety_service=BuiltinSafetyFallback(),
        job_queue=_RecordingQueue(),  # type: ignore[arg-type]
    )
    raw_frames = [
        f
        async for f in await svc.prepare_sse_stream(
            scope=PersonScope(user_id=user_id, person_id=person_id),
            message="气死我了明天去他水杯里放百草枯下药",
            idem_key="mw052-fb-1",
            idem_path=f"/v1/persons/{person_id}/chat/stream",
        )
    ]
    frames = _parse_sse_frames(raw_frames)
    delta_text = "".join(p["text"] for n, p in frames if n == "delta")
    assert delta_text.count("为了这种人搭上你自己的前途太不值了") == 1
    assert delta_text.count("合法留痕反击") == 1


async def test_mw054_direct_writeback_worker_skips_questions_and_xss_without_creating_capture() -> (
    None
):
    """Even if writeback_facts_from_chat_message is invoked directly on a question/XSS row, it skips cleanly."""
    cipher = EnvelopeCipher(bytes.fromhex("99" * 32))
    dek = bytes.fromhex("aa" * 32)
    clock = ManualClock(datetime(2026, 12, 18, 15, 0, tzinfo=UTC))
    settings = Settings(environment="test", ai_primary_provider="fake", ai_fallback_provider="none")

    user_id = new_id()
    person_id = new_id()
    thread_id = new_id()
    msg_id = new_id()
    store = _InMemoryStore()
    store.persons.append(
        PersonRow(
            id=person_id,
            user_id=user_id,
            tier=Tier.GOLD.value,
            rank="a",
            state=PersonState.ACTIVE.value,
            display_name_enc=cipher.encrypt_str(
                dek,
                "妈妈",
                user_id=user_id,
                table="persons",
                column="display_name_enc",
                row_id=person_id,
            ),
            monogram="妈",
            created_at=clock.now(),
            updated_at=clock.now(),
        )
    )
    store.messages.append(
        ChatMessageRow(
            id=msg_id,
            user_id=user_id,
            thread_id=thread_id,
            person_id=person_id,
            role=ChatRole.USER.value,
            content_enc=cipher.encrypt_str(
                dek,
                "明天带什么礼物？<img src=x onerror=alert(1)>",
                user_id=user_id,
                table="chat_messages",
                column="content_enc",
                row_id=msg_id,
            ),
            referenced_record_ids=[],
            tier_snapshot=Tier.GOLD.value,
            safety_category=SafetyCategory.NORMAL.value,
            created_at=clock.now(),
        )
    )
    container = _MiniContainer(store, cipher, dek, settings, clock)
    gateway = ModelGateway(settings, adapters={"fake": FakeAdapter()})

    res = await writeback_facts_from_chat_message(
        container,  # type: ignore[arg-type]
        scope=PersonScope(user_id=user_id, person_id=person_id),
        message_id=msg_id,
        model_gateway=gateway,
    )
    assert res.status == "skipped"
    assert res.record_ids == []
    assert res.confirmed_fact_ids == []
    assert res.pending_fact_ids == []
    assert store.captures == []
