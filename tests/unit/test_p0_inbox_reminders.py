"""Unit tests for Wave 1A P0 remediation: MW-022 (Inbox Guard) & MW-023 (Recurring Reminder :done)."""

from __future__ import annotations

from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID

import pytest

from mindweave.core.clock import ManualClock
from mindweave.core.crypto import EnvelopeCipher, EnvKekProvider
from mindweave.core.errors import ConflictError, ValidationFailedError
from mindweave.core.ids import new_id
from mindweave.core.orm import (
    FactRow,
    InboxItemRow,
    PersonRow,
    RecordRow,
    ReminderRow,
    TelemetryEventRow,
)
from mindweave.modules.memory.application.dto import InboxResolveRequest
from mindweave.modules.memory.application.service import MemoryService
from mindweave.modules.memory.domain.inbox_policy import (
    InboxDomainError,
    InboxResolutionInput,
    validate_inbox_resolution,
)
from mindweave.modules.reminders.application.service import (
    ReminderService,
    UpdateReminderInput,
)
from mindweave.modules.reminders.domain.schedule import (
    compute_next_fire_slot,
    evaluate_yearly_done_transition,
)
from mindweave.modules.reminders.infra.push import InMemoryPushRecorder
from mindweave.shared.enums import (
    CreatedBy,
    FactStatus,
    FactType,
    InboxItemKind,
    InboxItemStatus,
    InboxResolutionAction,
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
from mindweave.shared.scopes import UserScope

# ============================================================================
# Lightweight In-Memory Doubles for Zero-PG Service Unit Tests
# ============================================================================


def _make_cipher_and_dek(user_id: UUID) -> tuple[EnvelopeCipher, bytes]:
    kek = EnvKekProvider(kek_hex="ab" * 32, kek_id="kek-p0-unit")
    cipher = EnvelopeCipher(kek)
    wrapped, kid = cipher.generate_wrapped_dek(user_id)
    dek = cipher.load_dek(user_id=user_id, wrapped_dek=wrapped, kek_id=kid)
    return cipher, dek


class _ScalarResult:
    def __init__(self, items: list[Any]) -> None:
        self._items = items

    def all(self) -> list[Any]:
        return list(self._items)


class _FakeIdempotencyStore:
    def __init__(self) -> None:
        self.completed: list[tuple[int, dict[str, Any]]] = []

    async def claim_or_replay(self, *_args: Any, **_kwargs: Any) -> tuple[object, None]:
        return object(), None

    async def complete(
        self,
        _session: Any,
        _idem_row: Any,
        *,
        status_code: int,
        response_body: dict[str, Any],
    ) -> None:
        self.completed.append((status_code, response_body))


@dataclass
class _FakeSession:
    persons: dict[UUID, PersonRow] = field(default_factory=dict)
    inbox_items: dict[UUID, InboxItemRow] = field(default_factory=dict)
    facts: dict[UUID, FactRow] = field(default_factory=dict)
    records: dict[UUID, RecordRow] = field(default_factory=dict)
    reminders: dict[UUID, ReminderRow] = field(default_factory=dict)
    added: list[Any] = field(default_factory=list)
    flushes: int = 0

    def add(self, obj: Any) -> None:
        self.added.append(obj)
        if isinstance(obj, PersonRow):
            self.persons[obj.id] = obj
        elif isinstance(obj, RecordRow):
            self.records[obj.id] = obj
        elif isinstance(obj, FactRow):
            self.facts[obj.id] = obj
        elif isinstance(obj, ReminderRow):
            self.reminders[obj.id] = obj

    async def flush(self) -> None:
        self.flushes += 1

    async def scalar(self, stmt: Any) -> Any:
        froms = stmt.get_final_froms()
        table_name = getattr(froms[0], "name", "") if froms else ""
        compiled = stmt.compile()
        params = compiled.params
        if table_name == "inbox_items":
            for val in params.values():
                if isinstance(val, UUID) and val in self.inbox_items:
                    return self.inbox_items[val]
            return None
        if table_name == "persons":
            sql_text = str(compiled)
            wants_unassigned = (
                "__unassigned__" in params.values() and "IS DISTINCT FROM" not in sql_text
            )
            excludes_unassigned = (
                "__unassigned__" in params.values() and "IS DISTINCT FROM" in sql_text
            )
            for val in params.values():
                if isinstance(val, UUID) and val in self.persons:
                    person = self.persons[val]
                    if wants_unassigned and person.slug != "__unassigned__":
                        return None
                    if excludes_unassigned and person.slug == "__unassigned__":
                        return None
                    return person
            return None
        if table_name == "records":
            for val in params.values():
                if isinstance(val, UUID) and val in self.records:
                    return self.records[val]
            return None
        if table_name == "reminders":
            for val in params.values():
                if isinstance(val, UUID) and val in self.reminders:
                    return self.reminders[val]
            return None
        if table_name == "user_preferences":
            return "Asia/Shanghai"
        return None

    async def scalars(self, stmt: Any) -> _ScalarResult:
        froms = stmt.get_final_froms()
        table_name = getattr(froms[0], "name", "") if froms else ""
        compiled = stmt.compile()
        params = compiled.params
        if table_name == "facts":
            # Match either by fact ID list or by person_id (bitemporal check)
            id_lists = [v for v in params.values() if isinstance(v, list)]
            if id_lists:
                wanted = set(id_lists[0])
                return _ScalarResult([f for fid, f in self.facts.items() if fid in wanted])
            return _ScalarResult([])
        if table_name == "persons":
            id_lists = [v for v in params.values() if isinstance(v, list)]
            if id_lists:
                wanted = set(id_lists[0])
                return _ScalarResult([p for pid, p in self.persons.items() if pid in wanted])
            return _ScalarResult([])
        return _ScalarResult([])

    @property
    def telemetry_events(self) -> list[TelemetryEventRow]:
        return [obj for obj in self.added if isinstance(obj, TelemetryEventRow)]


class _FakeDb:
    def __init__(self, session: _FakeSession) -> None:
        self._session = session

    @asynccontextmanager
    async def user_session(self, _scope: UserScope):
        yield self._session


class _FakeContainer:
    def __init__(
        self,
        *,
        session: _FakeSession,
        cipher: EnvelopeCipher,
        dek: bytes,
        clock: ManualClock,
    ) -> None:
        self.db = _FakeDb(session)
        self.cipher = cipher
        self._dek = dek
        self.clock = clock
        self.idempotency = _FakeIdempotencyStore()
        self.extras: dict[str, Any] = {}

    async def load_user_dek(self, _session: Any, _scope: UserScope) -> bytes:
        return self._dek


def _build_person_row(
    *,
    cipher: EnvelopeCipher,
    dek: bytes,
    user_id: UUID,
    name: str,
    tier: Tier,
    state: PersonState,
    now: datetime,
    rank: str = "i",
    archived_at: datetime | None = None,
) -> PersonRow:
    pid = new_id()
    return PersonRow(
        id=pid,
        user_id=user_id,
        slug=None,
        tier=tier.value,
        rank=rank,
        state=state.value,
        display_name_enc=cipher.encrypt_str(
            dek,
            name,
            user_id=user_id,
            table="persons",
            column="display_name_enc",
            row_id=pid,
        ),
        monogram=name[0],
        visual_tokens={},
        version=1,
        archived_at=archived_at,
        deleted_at=None,
        created_at=now,
        updated_at=now,
    )


def _build_inbox_fixture(
    *,
    cipher: EnvelopeCipher,
    dek: bytes,
    user_id: UUID,
    person: PersonRow | None,
    kind: InboxItemKind,
    now: datetime,
    mention: str | None = "林晚",
    fact_content: str = "改喝燕麦拿铁了",
) -> tuple[InboxItemRow, FactRow, RecordRow]:
    rec_id = new_id()
    fact_id = new_id()
    inbox_id = new_id()
    person_id = person.id if person is not None else None
    rec = RecordRow(
        id=rec_id,
        user_id=user_id,
        person_id=person_id or new_id(),
        capture_id=None,
        kind=RecordKind.NOTE.value,
        title_enc=cipher.encrypt_str(
            dek,
            "随手记",
            user_id=user_id,
            table="records",
            column="title_enc",
            row_id=rec_id,
        ),
        body_enc=cipher.encrypt_str(
            dek,
            fact_content,
            user_id=user_id,
            table="records",
            column="body_enc",
            row_id=rec_id,
        ),
        snippet_enc=cipher.encrypt_str(
            dek,
            fact_content,
            user_id=user_id,
            table="records",
            column="snippet_enc",
            row_id=rec_id,
        ),
        happened_on=now.date(),
        pinned=True,
        review_state=RecordReviewState.NORMAL.value,
        version=1,
        deleted_at=None,
        created_at=now,
        updated_at=now,
    )
    fact = FactRow(
        id=fact_id,
        user_id=user_id,
        person_id=person_id,
        record_id=rec_id,
        capture_id=None,
        type=FactType.PREFERENCE.value,
        polarity=Polarity.POSITIVE.value,
        time_status=TimeStatus.CURRENT.value,
        source_speaker=SourceSpeaker.NARRATOR.value,
        content_enc=cipher.encrypt_str(
            dek,
            fact_content,
            user_id=user_id,
            table="facts",
            column="content_enc",
            row_id=fact_id,
        ),
        trigger_date=None,
        is_lunar=False,
        lunar_month=None,
        lunar_day=None,
        lunar_is_leap_month=False,
        status=FactStatus.PENDING.value,
        pending_reason=PendingReason.POLARITY_FLIP.value,
        confidence=0.92,
        created_by=CreatedBy.AI.value,
        valid_at=now,
        invalid_at=None,
        superseded_by_id=None,
        version=1,
        created_at=now,
        updated_at=now,
    )
    item = InboxItemRow(
        id=inbox_id,
        user_id=user_id,
        person_id=person_id,
        capture_id=None,
        record_id=rec_id,
        kind=kind.value,
        status=InboxItemStatus.OPEN.value,
        fact_ids=[fact_id],
        candidate_person_ids=[person_id] if person_id else [],
        payload_enc=cipher.encrypt_json(
            dek,
            {"summary": fact_content, "mention": mention},
            user_id=user_id,
            table="inbox_items",
            column="payload_enc",
            row_id=inbox_id,
        ),
        resolution_action=None,
        expires_at=None,
        resolved_at=None,
        created_at=now,
    )
    return item, fact, rec


def _build_reminder_row(
    *,
    cipher: EnvelopeCipher,
    dek: bytes,
    user_id: UUID,
    person_id: UUID,
    title: str,
    rule: ReminderRule,
    now: datetime,
    is_lunar: bool = False,
    target_month: int | None = None,
    target_day: int | None = None,
    is_leap_month: bool = False,
    once_date: date | None = None,
    lead_days: list[int] | None = None,
    fire_hour: int = 9,
    fire_minute: int = 0,
    timezone: str = "Asia/Shanghai",
    status: ReminderStatus = ReminderStatus.ACTIVE,
    next_fire_at: datetime | None = None,
    next_lead_day: int | None = None,
    last_fired_at: datetime | None = None,
    action_done_at: datetime | None = None,
) -> ReminderRow:
    rid = new_id()
    leads = list(lead_days) if lead_days is not None else [7, 1, 0]
    if status is ReminderStatus.ACTIVE and next_fire_at is None:
        slot = compute_next_fire_slot(
            rule=rule,
            timezone=timezone,
            fire_hour=fire_hour,
            fire_minute=fire_minute,
            lead_days=leads,
            once_date=once_date,
            is_lunar=is_lunar,
            target_month=target_month,
            target_day=target_day,
            is_leap_month=is_leap_month,
            reference_utc=now,
        )
        assert slot is not None
        next_fire_at = slot.scheduled_for_utc
        next_lead_day = slot.lead_day

    return ReminderRow(
        id=rid,
        user_id=user_id,
        person_id=person_id,
        fact_id=None,
        title_enc=cipher.encrypt_str(
            dek,
            title,
            user_id=user_id,
            table="reminders",
            column="title_enc",
            row_id=rid,
        ),
        rule=rule.value,
        is_lunar=is_lunar,
        target_month=target_month,
        target_day=target_day,
        is_leap_month=is_leap_month,
        once_date=once_date,
        fire_hour=fire_hour,
        fire_minute=fire_minute,
        lead_days=leads,
        timezone=timezone,
        next_fire_at=next_fire_at,
        next_lead_day=next_lead_day,
        status=status.value,
        last_fired_at=last_fired_at,
        action_done_at=action_done_at,
        version=1,
        created_at=now,
        updated_at=now,
    )


# ============================================================================
# MW-022: Domain Policy & Service Tests (Inbox Active-Person Demotion Guard)
# ============================================================================


def test_mw022_domain_policy_blocks_create_person_on_active_and_non_new_items() -> None:
    gold_id = new_id()

    # 1. fact_confirm bound to an ACTIVE person -> rejected
    with pytest.raises(InboxDomainError) as exc1:
        validate_inbox_resolution(
            InboxResolutionInput(
                item_kind=InboxItemKind.FACT_CONFIRM,
                item_status=InboxItemStatus.OPEN,
                action=InboxResolutionAction.CREATE_PERSON,
                current_person_id=gold_id,
                current_person_state=PersonState.ACTIVE,
                display_name="林晚",
            )
        )
    assert exc1.value.code == "active_person_create_conflict"

    # 2. fact_confirm bound to existing person even if state omitted -> rejected
    with pytest.raises(InboxDomainError) as exc2:
        validate_inbox_resolution(
            InboxResolutionInput(
                item_kind=InboxItemKind.FACT_CONFIRM,
                item_status=InboxItemStatus.OPEN,
                action=InboxResolutionAction.CREATE_PERSON,
                current_person_id=gold_id,
                display_name="林晚",
            )
        )
    assert exc2.value.code == "active_person_create_conflict"

    # 3. new_person_confirm whose person is ALREADY active -> rejected (no demotion!)
    with pytest.raises(InboxDomainError) as exc3:
        validate_inbox_resolution(
            InboxResolutionInput(
                item_kind=InboxItemKind.NEW_PERSON_CONFIRM,
                item_status=InboxItemStatus.OPEN,
                action=InboxResolutionAction.CREATE_PERSON,
                current_person_id=gold_id,
                current_person_state=PersonState.ACTIVE,
            )
        )
    assert exc3.value.code == "active_person_create_conflict"

    # 4. create_person targeting an ACTIVE target_person_id -> rejected
    with pytest.raises(InboxDomainError) as exc4:
        validate_inbox_resolution(
            InboxResolutionInput(
                item_kind=InboxItemKind.PERSON_DISAMBIGUATION,
                item_status=InboxItemStatus.OPEN,
                action=InboxResolutionAction.CREATE_PERSON,
                current_person_id=None,
                target_person_id=gold_id,
                target_person_state=PersonState.ACTIVE,
                display_name="林晚",
            )
        )
    assert exc4.value.code == "active_person_create_conflict"

    # 5. venting_hold + create_person -> rejected
    with pytest.raises(InboxDomainError) as exc5:
        validate_inbox_resolution(
            InboxResolutionInput(
                item_kind=InboxItemKind.VENTING_HOLD,
                item_status=InboxItemStatus.OPEN,
                action=InboxResolutionAction.CREATE_PERSON,
                current_person_id=gold_id,
                current_person_state=PersonState.ACTIVE,
            )
        )
    assert exc5.value.code == "create_person_conflict"

    # 6. merge_person on non-provisional source person -> rejected
    with pytest.raises(InboxDomainError) as exc6:
        validate_inbox_resolution(
            InboxResolutionInput(
                item_kind=InboxItemKind.NEW_PERSON_CONFIRM,
                item_status=InboxItemStatus.OPEN,
                action=InboxResolutionAction.MERGE_PERSON,
                current_person_id=gold_id,
                target_person_id=new_id(),
                current_person_state=PersonState.ACTIVE,
            )
        )
    assert exc6.value.code == "merge_source_not_provisional"

    # 7. Allowed paths: provisional new_person_confirm & unbound person_disambiguation
    validate_inbox_resolution(
        InboxResolutionInput(
            item_kind=InboxItemKind.NEW_PERSON_CONFIRM,
            item_status=InboxItemStatus.OPEN,
            action=InboxResolutionAction.CREATE_PERSON,
            current_person_id=new_id(),
            current_person_state=PersonState.PROVISIONAL,
        )
    )
    validate_inbox_resolution(
        InboxResolutionInput(
            item_kind=InboxItemKind.PERSON_DISAMBIGUATION,
            item_status=InboxItemStatus.OPEN,
            action=InboxResolutionAction.CREATE_PERSON,
            current_person_id=None,
            display_name="新认识的老陈",
        )
    )


@pytest.mark.asyncio
async def test_mw022_service_rejects_create_person_on_active_gold_and_silver_persons() -> None:
    user_id = new_id()
    scope = UserScope(user_id)
    now = datetime(2026, 12, 18, 9, 0, 0, tzinfo=UTC)
    cipher, dek = _make_cipher_and_dek(user_id)
    clock = ManualClock(now)

    for original_tier, person_name in ((Tier.GOLD, "林晚"), (Tier.SILVER, "严苛甲方")):
        session = _FakeSession()
        person = _build_person_row(
            cipher=cipher,
            dek=dek,
            user_id=user_id,
            name=person_name,
            tier=original_tier,
            state=PersonState.ACTIVE,
            now=now,
            rank="i",
        )
        item, fact, rec = _build_inbox_fixture(
            cipher=cipher,
            dek=dek,
            user_id=user_id,
            person=person,
            kind=InboxItemKind.FACT_CONFIRM,
            now=now,
            mention=person_name,
        )
        session.persons[person.id] = person
        session.inbox_items[item.id] = item
        session.facts[fact.id] = fact
        session.records[rec.id] = rec

        container = _FakeContainer(session=session, cipher=cipher, dek=dek, clock=clock)
        svc = MemoryService(container)  # type: ignore[arg-type]

        with pytest.raises(ConflictError) as exc_info:
            await svc.resolve_inbox_item(
                scope=scope,
                item_id=item.id,
                req=InboxResolveRequest(
                    action=InboxResolutionAction.CREATE_PERSON,
                    display_name=person_name,
                    tier=Tier.CRYSTAL,
                ),
                idem_key="mw022-demote-attempt",
                route_path=f"/v1/inbox/{item.id}:resolve",
            )
        assert exc_info.value.status_code == 409
        assert exc_info.value.error_code == "active_person_create_conflict"
        # Active person's tier, rank, state, and version MUST remain completely untouched!
        assert person.tier == original_tier.value
        assert person.rank == "i"
        assert person.state == PersonState.ACTIVE.value
        assert person.version == 1
        assert item.status == InboxItemStatus.OPEN.value


@pytest.mark.asyncio
async def test_mw022_service_rejects_create_person_when_target_person_id_is_active() -> None:
    user_id = new_id()
    scope = UserScope(user_id)
    now = datetime(2026, 12, 18, 9, 0, 0, tzinfo=UTC)
    cipher, dek = _make_cipher_and_dek(user_id)
    clock = ManualClock(now)

    session = _FakeSession()
    gold_person = _build_person_row(
        cipher=cipher,
        dek=dek,
        user_id=user_id,
        name="林晚",
        tier=Tier.GOLD,
        state=PersonState.ACTIVE,
        now=now,
    )
    item, fact, rec = _build_inbox_fixture(
        cipher=cipher,
        dek=dek,
        user_id=user_id,
        person=None,
        kind=InboxItemKind.PERSON_DISAMBIGUATION,
        now=now,
        mention="林晚",
    )
    session.persons[gold_person.id] = gold_person
    session.inbox_items[item.id] = item
    session.facts[fact.id] = fact
    session.records[rec.id] = rec

    container = _FakeContainer(session=session, cipher=cipher, dek=dek, clock=clock)
    svc = MemoryService(container)  # type: ignore[arg-type]

    with pytest.raises(ConflictError) as exc_info:
        await svc.resolve_inbox_item(
            scope=scope,
            item_id=item.id,
            req=InboxResolveRequest(
                action=InboxResolutionAction.CREATE_PERSON,
                target_person_id=gold_person.id,
                display_name="林晚",
                tier=Tier.CRYSTAL,
            ),
            idem_key="mw022-target-active",
            route_path=f"/v1/inbox/{item.id}:resolve",
        )
    assert exc_info.value.status_code == 409
    assert gold_person.tier == Tier.GOLD.value
    assert gold_person.version == 1


@pytest.mark.asyncio
async def test_mw022_confirm_on_active_gold_person_preserves_tier_and_confirms_fact(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user_id = new_id()
    scope = UserScope(user_id)
    now = datetime(2026, 12, 18, 9, 0, 0, tzinfo=UTC)
    cipher, dek = _make_cipher_and_dek(user_id)
    clock = ManualClock(now)

    session = _FakeSession()
    gold_person = _build_person_row(
        cipher=cipher,
        dek=dek,
        user_id=user_id,
        name="林晚",
        tier=Tier.GOLD,
        state=PersonState.ACTIVE,
        now=now,
        rank="a",
    )
    item, fact, rec = _build_inbox_fixture(
        cipher=cipher,
        dek=dek,
        user_id=user_id,
        person=gold_person,
        kind=InboxItemKind.FACT_CONFIRM,
        now=now,
        mention="林晚",
        fact_content="最近改喝热燕麦拿铁",
    )
    session.persons[gold_person.id] = gold_person
    session.inbox_items[item.id] = item
    session.facts[fact.id] = fact
    session.records[rec.id] = rec

    monkeypatch.setattr(
        "mindweave.modules.memory.application.service.apply_bitemporal_supersession_for_fact",
        AsyncMock(return_value=[]),
    )
    monkeypatch.setattr(
        "mindweave.modules.memory.application.service.sync_capture_status_after_inbox_resolution",
        AsyncMock(return_value=None),
    )

    container = _FakeContainer(session=session, cipher=cipher, dek=dek, clock=clock)
    svc = MemoryService(container)  # type: ignore[arg-type]

    resp, hit = await svc.resolve_inbox_item(
        scope=scope,
        item_id=item.id,
        req=InboxResolveRequest(
            action=InboxResolutionAction.CONFIRM,
            tier=Tier.CRYSTAL,  # Must be ignored by `confirm`!
        ),
        idem_key="mw022-confirm-gold",
        route_path=f"/v1/inbox/{item.id}:resolve",
    )
    assert hit is None
    assert resp is not None
    assert resp.target_person_id == gold_person.id
    assert resp.resolved_fact_ids == [fact.id]
    assert fact.status == FactStatus.CONFIRMED.value
    assert item.status == InboxItemStatus.RESOLVED.value
    assert item.resolution_action == InboxResolutionAction.CONFIRM.value
    # Gold Arrow tier & rank preserved untouched!
    assert gold_person.tier == Tier.GOLD.value
    assert gold_person.rank == "a"
    assert gold_person.state == PersonState.ACTIVE.value
    assert gold_person.version == 1


@pytest.mark.asyncio
async def test_mw022_create_person_promotes_provisional_and_creates_new_with_requested_tier(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user_id = new_id()
    scope = UserScope(user_id)
    now = datetime(2026, 12, 18, 9, 0, 0, tzinfo=UTC)
    cipher, dek = _make_cipher_and_dek(user_id)
    clock = ManualClock(now)

    monkeypatch.setattr(
        "mindweave.modules.memory.application.service.apply_bitemporal_supersession_for_fact",
        AsyncMock(return_value=[]),
    )
    monkeypatch.setattr(
        "mindweave.modules.memory.application.service.sync_capture_status_after_inbox_resolution",
        AsyncMock(return_value=None),
    )
    monkeypatch.setattr(
        "mindweave.modules.memory.application.service.next_rank_for_tier",
        AsyncMock(return_value="n"),
    )

    # Case 1: Promote PROVISIONAL person with explicit user-chosen `gold` tier
    session1 = _FakeSession()
    prov = _build_person_row(
        cipher=cipher,
        dek=dek,
        user_id=user_id,
        name="苏医生",
        tier=Tier.CRYSTAL,
        state=PersonState.PROVISIONAL,
        now=now,
    )
    item1, fact1, rec1 = _build_inbox_fixture(
        cipher=cipher,
        dek=dek,
        user_id=user_id,
        person=prov,
        kind=InboxItemKind.NEW_PERSON_CONFIRM,
        now=now,
        mention="苏医生",
    )
    session1.persons[prov.id] = prov
    session1.inbox_items[item1.id] = item1
    session1.facts[fact1.id] = fact1
    session1.records[rec1.id] = rec1

    svc1 = MemoryService(
        _FakeContainer(session=session1, cipher=cipher, dek=dek, clock=clock)  # type: ignore[arg-type]
    )
    resp1, _ = await svc1.resolve_inbox_item(
        scope=scope,
        item_id=item1.id,
        req=InboxResolveRequest(action=InboxResolutionAction.CREATE_PERSON, tier=Tier.GOLD),
        idem_key="mw022-promote-prov-gold",
        route_path=f"/v1/inbox/{item1.id}:resolve",
    )
    assert resp1 is not None
    assert resp1.target_person_id == prov.id
    assert prov.state == PersonState.ACTIVE.value
    assert prov.tier == Tier.GOLD.value

    # Case 2: Unbound person_disambiguation creates brand-new person, respecting explicit tier or defaulting to crystal
    for chosen_tier, expected_tier in ((Tier.SILVER, Tier.SILVER), (None, Tier.CRYSTAL)):
        session2 = _FakeSession()
        existing_gold = _build_person_row(
            cipher=cipher,
            dek=dek,
            user_id=user_id,
            name="林晚",
            tier=Tier.GOLD,
            state=PersonState.ACTIVE,
            now=now,
        )
        session2.persons[existing_gold.id] = existing_gold
        item2, fact2, rec2 = _build_inbox_fixture(
            cipher=cipher,
            dek=dek,
            user_id=user_id,
            person=None,
            kind=InboxItemKind.PERSON_DISAMBIGUATION,
            now=now,
            mention="新朋友小周",
        )
        session2.inbox_items[item2.id] = item2
        session2.facts[fact2.id] = fact2
        session2.records[rec2.id] = rec2

        created_holder: list[PersonRow] = []

        async def _fake_create_person(
            sess: Any,
            *,
            scope: UserScope,
            dek: bytes,
            cipher: EnvelopeCipher,
            display_name: str,
            tier: Tier,
            state: PersonState,
            now: datetime,
            _holder: list[PersonRow] = created_holder,
        ) -> PersonRow:
            row = _build_person_row(
                cipher=cipher,
                dek=dek,
                user_id=scope.user_id,
                name=display_name,
                tier=tier,
                state=state,
                now=now,
            )
            sess.add(row)
            _holder.append(row)
            return row

        monkeypatch.setattr(
            "mindweave.modules.memory.application.service.create_person_with_primary_alias",
            _fake_create_person,
        )

        svc2 = MemoryService(
            _FakeContainer(session=session2, cipher=cipher, dek=dek, clock=clock)  # type: ignore[arg-type]
        )
        resp2, _ = await svc2.resolve_inbox_item(
            scope=scope,
            item_id=item2.id,
            req=InboxResolveRequest(
                action=InboxResolutionAction.CREATE_PERSON,
                display_name="新朋友小周",
                tier=chosen_tier,
            ),
            idem_key=f"mw022-new-{expected_tier.value}",
            route_path=f"/v1/inbox/{item2.id}:resolve",
        )
        assert resp2 is not None
        assert len(created_holder) == 1
        assert created_holder[0].tier == expected_tier.value
        assert created_holder[0].state == PersonState.ACTIVE.value
        # Pre-existing active Gold person untouched!
        assert existing_gold.tier == Tier.GOLD.value


# ============================================================================
# MW-023: Domain Schedule & Service Tests (Recurring Solar/Lunar :done)
# ============================================================================


def test_mw023_lunar_yearly_done_advances_to_next_year_and_is_cycle_idempotent() -> None:
    # Exact BE-21 repro: lunar 8-15, leadDays=[7, 1, 0], 09:00 Asia/Shanghai (01:00 UTC)
    # 2027 lunar 8-15 = 2027-09-15 (lead 7 = 2027-09-08T01:00:00Z)
    # 2028 lunar 8-15 = 2028-10-03 (lead 7 = 2028-09-26T01:00:00Z)
    # 2029 lunar 8-15 = 2029-09-22 (lead 7 = 2029-09-15T01:00:00Z)
    t1 = datetime(2026, 12, 18, 8, 0, 0, tzinfo=UTC)
    initial_slot = compute_next_fire_slot(
        rule=ReminderRule.YEARLY,
        timezone="Asia/Shanghai",
        fire_hour=9,
        fire_minute=0,
        lead_days=[7, 1, 0],
        is_lunar=True,
        target_month=8,
        target_day=15,
        reference_utc=t1,
    )
    assert initial_slot is not None
    assert initial_slot.scheduled_for_utc == datetime(2027, 9, 8, 1, 0, 0, tzinfo=UTC)
    assert initial_slot.occurrence_date == date(2027, 9, 15)

    # 1st :done -> skips 2027's lead=7, 1, 0 and advances strictly to 2028!
    ev1 = evaluate_yearly_done_transition(
        timezone="Asia/Shanghai",
        fire_hour=9,
        fire_minute=0,
        lead_days=[7, 1, 0],
        is_lunar=True,
        target_month=8,
        target_day=15,
        current_next_fire_at=initial_slot.scheduled_for_utc,
        current_next_lead_day=initial_slot.lead_day,
        last_fired_at=None,
        action_done_at=None,
        now_utc=t1,
    )
    assert ev1.already_done_for_cycle is False
    assert ev1.next_slot.occurrence_date == date(2028, 10, 3)
    assert ev1.next_slot.lead_day == 7
    assert ev1.next_slot.scheduled_for_utc == datetime(2028, 9, 26, 1, 0, 0, tzinfo=UTC)

    # 2nd :done 5 seconds later (or mid-2027 inside 2027's lead window!) -> idempotent!
    for dup_time in (
        t1 + timedelta(seconds=5),
        datetime(2027, 9, 10, 2, 0, 0, tzinfo=UTC),
    ):
        ev_dup = evaluate_yearly_done_transition(
            timezone="Asia/Shanghai",
            fire_hour=9,
            fire_minute=0,
            lead_days=[7, 1, 0],
            is_lunar=True,
            target_month=8,
            target_day=15,
            current_next_fire_at=ev1.next_slot.scheduled_for_utc,
            current_next_lead_day=ev1.next_slot.lead_day,
            last_fired_at=None,
            action_done_at=t1,
            now_utc=dup_time,
        )
        assert ev_dup.already_done_for_cycle is True
        assert ev_dup.next_slot == ev1.next_slot

    # Next year (2028 lead-7 window arrived!) -> allows :done and advances to 2029!
    t_next_year = datetime(2028, 9, 26, 2, 0, 0, tzinfo=UTC)
    ev2 = evaluate_yearly_done_transition(
        timezone="Asia/Shanghai",
        fire_hour=9,
        fire_minute=0,
        lead_days=[7, 1, 0],
        is_lunar=True,
        target_month=8,
        target_day=15,
        current_next_fire_at=ev1.next_slot.scheduled_for_utc,
        current_next_lead_day=ev1.next_slot.lead_day,
        last_fired_at=None,
        action_done_at=t1,
        now_utc=t_next_year,
    )
    assert ev2.already_done_for_cycle is False
    assert ev2.next_slot.occurrence_date == date(2029, 9, 22)
    assert ev2.next_slot.lead_day == 7
    assert ev2.next_slot.scheduled_for_utc == datetime(2029, 9, 15, 1, 0, 0, tzinfo=UTC)


def test_mw023_edge_cases_lead_skip_worker_rollover_leap_month_feb29_and_dst() -> None:
    # 1. Lead-7 fired -> user clicks :done before lead-1 & lead-0 -> jumps to 2028
    ev_mid_lead = evaluate_yearly_done_transition(
        timezone="Asia/Shanghai",
        fire_hour=9,
        fire_minute=0,
        lead_days=[7, 1, 0],
        is_lunar=True,
        target_month=8,
        target_day=15,
        current_next_fire_at=datetime(2027, 9, 14, 1, 0, 0, tzinfo=UTC),
        current_next_lead_day=1,
        last_fired_at=datetime(2027, 9, 8, 1, 0, 5, tzinfo=UTC),
        action_done_at=None,
        now_utc=datetime(2027, 9, 8, 2, 0, 0, tzinfo=UTC),
    )
    assert ev_mid_lead.already_done_for_cycle is False
    assert ev_mid_lead.next_slot.occurrence_date == date(2028, 10, 3)
    assert ev_mid_lead.next_slot.lead_day == 7

    # 2. Worker already fired lead=0 on 2027-09-15 01:00 UTC and rolled next_fire_at to 2028-09-26;
    #    user taps :done 5 min later -> records done WITHOUT skipping 2028; 2nd tap is idempotent!
    t_after_push = datetime(2027, 9, 15, 1, 5, 0, tzinfo=UTC)
    ev_post_push = evaluate_yearly_done_transition(
        timezone="Asia/Shanghai",
        fire_hour=9,
        fire_minute=0,
        lead_days=[7, 1, 0],
        is_lunar=True,
        target_month=8,
        target_day=15,
        current_next_fire_at=datetime(2028, 9, 26, 1, 0, 0, tzinfo=UTC),
        current_next_lead_day=7,
        last_fired_at=datetime(2027, 9, 15, 1, 0, 5, tzinfo=UTC),
        action_done_at=None,
        now_utc=t_after_push,
    )
    assert ev_post_push.already_done_for_cycle is False
    assert ev_post_push.next_slot.occurrence_date == date(2028, 10, 3)

    ev_post_push_dup = evaluate_yearly_done_transition(
        timezone="Asia/Shanghai",
        fire_hour=9,
        fire_minute=0,
        lead_days=[7, 1, 0],
        is_lunar=True,
        target_month=8,
        target_day=15,
        current_next_fire_at=ev_post_push.next_slot.scheduled_for_utc,
        current_next_lead_day=ev_post_push.next_slot.lead_day,
        last_fired_at=datetime(2027, 9, 15, 1, 0, 5, tzinfo=UTC),
        action_done_at=t_after_push,
        now_utc=t_after_push + timedelta(minutes=1),
    )
    assert ev_post_push_dup.already_done_for_cycle is True
    assert ev_post_push_dup.next_slot.occurrence_date == date(2028, 10, 3)

    # 3. Overdue lead=0 slot (worker not yet run) + immediate repeat :done
    t_overdue = datetime(2027, 9, 15, 1, 5, 0, tzinfo=UTC)
    ev_overdue = evaluate_yearly_done_transition(
        timezone="Asia/Shanghai",
        fire_hour=9,
        fire_minute=0,
        lead_days=[7, 1, 0],
        is_lunar=True,
        target_month=8,
        target_day=15,
        current_next_fire_at=datetime(2027, 9, 15, 1, 0, 0, tzinfo=UTC),
        current_next_lead_day=0,
        last_fired_at=None,
        action_done_at=None,
        now_utc=t_overdue,
    )
    assert ev_overdue.already_done_for_cycle is False
    assert ev_overdue.next_slot.occurrence_date == date(2028, 10, 3)

    ev_overdue_dup = evaluate_yearly_done_transition(
        timezone="Asia/Shanghai",
        fire_hour=9,
        fire_minute=0,
        lead_days=[7, 1, 0],
        is_lunar=True,
        target_month=8,
        target_day=15,
        current_next_fire_at=ev_overdue.next_slot.scheduled_for_utc,
        current_next_lead_day=ev_overdue.next_slot.lead_day,
        last_fired_at=None,
        action_done_at=t_overdue,
        now_utc=t_overdue + timedelta(minutes=1),
    )
    assert ev_overdue_dup.already_done_for_cycle is True

    # 4. Solar Feb 29 leap year -> Feb 28 in non-leap year 2025, and 2027 Feb 28 -> 2028 Feb 29
    ev_feb29 = evaluate_yearly_done_transition(
        timezone="Asia/Shanghai",
        fire_hour=9,
        fire_minute=0,
        lead_days=[7, 0],
        is_lunar=False,
        target_month=2,
        target_day=29,
        current_next_fire_at=datetime(2024, 2, 22, 1, 0, 0, tzinfo=UTC),
        current_next_lead_day=7,
        last_fired_at=None,
        action_done_at=None,
        now_utc=datetime(2024, 2, 22, 2, 0, 0, tzinfo=UTC),
    )
    assert ev_feb29.next_slot.occurrence_date == date(2025, 2, 28)
    assert ev_feb29.next_slot.scheduled_for_utc == datetime(2025, 2, 21, 1, 0, 0, tzinfo=UTC)

    ev_feb29_back = evaluate_yearly_done_transition(
        timezone="Asia/Shanghai",
        fire_hour=9,
        fire_minute=0,
        lead_days=[7, 0],
        is_lunar=False,
        target_month=2,
        target_day=29,
        current_next_fire_at=datetime(2027, 2, 21, 1, 0, 0, tzinfo=UTC),
        current_next_lead_day=7,
        last_fired_at=None,
        action_done_at=None,
        now_utc=datetime(2027, 2, 22, 0, 0, 0, tzinfo=UTC),
    )
    assert ev_feb29_back.next_slot.occurrence_date == date(2028, 2, 29)
    assert ev_feb29_back.next_slot.scheduled_for_utc == datetime(2028, 2, 22, 1, 0, 0, tzinfo=UTC)

    # 5. Lunar leap month (闰二月十五 2023-04-05 -> 2024 regular 二月十五 2024-03-24)
    ev_leap = evaluate_yearly_done_transition(
        timezone="Asia/Shanghai",
        fire_hour=9,
        fire_minute=0,
        lead_days=[7, 0],
        is_lunar=True,
        target_month=2,
        target_day=15,
        is_leap_month=True,
        current_next_fire_at=datetime(2023, 3, 29, 1, 0, 0, tzinfo=UTC),
        current_next_lead_day=7,
        last_fired_at=None,
        action_done_at=None,
        now_utc=datetime(2023, 3, 30, 0, 0, 0, tzinfo=UTC),
    )
    assert ev_leap.next_slot.occurrence_date == date(2024, 3, 24)
    assert ev_leap.next_slot.scheduled_for_utc == datetime(2024, 3, 17, 1, 0, 0, tzinfo=UTC)

    # 6. Lunar 30-day small month clamping (2023 腊月三十 2024-02-09 -> 2024 腊月廿九 2025-01-28)
    ev_small_month = evaluate_yearly_done_transition(
        timezone="Asia/Shanghai",
        fire_hour=9,
        fire_minute=0,
        lead_days=[7, 0],
        is_lunar=True,
        target_month=12,
        target_day=30,
        current_next_fire_at=datetime(2024, 2, 2, 1, 0, 0, tzinfo=UTC),
        current_next_lead_day=7,
        last_fired_at=None,
        action_done_at=None,
        now_utc=datetime(2024, 2, 2, 2, 0, 0, tzinfo=UTC),
    )
    assert ev_small_month.next_slot.occurrence_date == date(2025, 1, 28)
    assert ev_small_month.next_slot.scheduled_for_utc == datetime(2025, 1, 21, 1, 0, 0, tzinfo=UTC)

    # 7. America/New_York DST transition (Mar 15: lead-7 falls before DST on Mar 8 EST = 14:00 UTC)
    ev_dst = evaluate_yearly_done_transition(
        timezone="America/New_York",
        fire_hour=9,
        fire_minute=0,
        lead_days=[7, 0],
        is_lunar=False,
        target_month=3,
        target_day=15,
        current_next_fire_at=datetime(2027, 3, 8, 14, 0, 0, tzinfo=UTC),
        current_next_lead_day=7,
        last_fired_at=None,
        action_done_at=None,
        now_utc=datetime(2027, 3, 8, 15, 0, 0, tzinfo=UTC),
    )
    assert ev_dst.next_slot.occurrence_date == date(2028, 3, 15)
    # 2028-03-08 is EST (UTC-5, DST starts Mar 12, 2028) -> 09:00 EST == 14:00 UTC
    assert ev_dst.next_slot.scheduled_for_utc == datetime(2028, 3, 8, 14, 0, 0, tzinfo=UTC)


@pytest.mark.asyncio
async def test_mw023_service_once_done_is_idempotent_with_zero_duplicate_telemetry() -> None:
    user_id = new_id()
    scope = UserScope(user_id)
    now = datetime(2026, 12, 18, 8, 0, 0, tzinfo=UTC)
    cipher, dek = _make_cipher_and_dek(user_id)
    clock = ManualClock(now)

    session = _FakeSession()
    person = _build_person_row(
        cipher=cipher,
        dek=dek,
        user_id=user_id,
        name="林晚",
        tier=Tier.GOLD,
        state=PersonState.ACTIVE,
        now=now,
    )
    once_rem = _build_reminder_row(
        cipher=cipher,
        dek=dek,
        user_id=user_id,
        person_id=person.id,
        title="一次性提醒",
        rule=ReminderRule.ONCE,
        once_date=date(2027, 5, 1),
        lead_days=[7, 1, 0],
        now=now,
    )
    session.persons[person.id] = person
    session.reminders[once_rem.id] = once_rem

    container = _FakeContainer(session=session, cipher=cipher, dek=dek, clock=clock)
    svc = ReminderService(container, push_provider=InMemoryPushRecorder())  # type: ignore[arg-type]

    # 1st :done -> transitions active -> completed & emits exactly 1 telemetry row
    res1 = await svc.mark_reminder_done(session, scope, once_rem.id)  # type: ignore[arg-type]
    assert res1.status is ReminderStatus.COMPLETED
    assert res1.next_fire_at is None
    assert res1.next_lead_day is None
    assert res1.action_done_at == now
    assert res1.version == 2
    assert len(session.telemetry_events) == 1
    assert session.telemetry_events[0].metadata_json == {"rule": "once"}

    # 2nd :done (simulating a DIFFERENT Idempotency-Key 10s later!) -> idempotent, ZERO extra telemetry
    clock.advance(seconds=10)
    res2 = await svc.mark_reminder_done(session, scope, once_rem.id)  # type: ignore[arg-type]
    assert res2.status is ReminderStatus.COMPLETED
    assert res2.version == 2
    assert res2.action_done_at == now
    assert len(session.telemetry_events) == 1

    # Cancelled reminder -> 409 Conflict
    cancelled_rem = _build_reminder_row(
        cipher=cipher,
        dek=dek,
        user_id=user_id,
        person_id=person.id,
        title="已取消提醒",
        rule=ReminderRule.ONCE,
        once_date=date(2027, 5, 1),
        status=ReminderStatus.CANCELLED,
        now=now,
    )
    session.reminders[cancelled_rem.id] = cancelled_rem
    with pytest.raises(ConflictError):
        await svc.mark_reminder_done(session, scope, cancelled_rem.id)  # type: ignore[arg-type]
    assert len(session.telemetry_events) == 1


@pytest.mark.asyncio
async def test_mw023_service_yearly_lunar_and_solar_done_rollover_and_idempotency() -> None:
    user_id = new_id()
    scope = UserScope(user_id)
    t0 = datetime(2026, 12, 18, 8, 0, 0, tzinfo=UTC)
    cipher, dek = _make_cipher_and_dek(user_id)
    clock = ManualClock(t0)

    session = _FakeSession()
    person = _build_person_row(
        cipher=cipher,
        dek=dek,
        user_id=user_id,
        name="妈妈",
        tier=Tier.GOLD,
        state=PersonState.ACTIVE,
        now=t0,
    )
    lunar_rem = _build_reminder_row(
        cipher=cipher,
        dek=dek,
        user_id=user_id,
        person_id=person.id,
        title="妈妈农历八月十五生日",
        rule=ReminderRule.YEARLY,
        is_lunar=True,
        target_month=8,
        target_day=15,
        lead_days=[7, 1, 0],
        now=t0,
    )
    solar_rem = _build_reminder_row(
        cipher=cipher,
        dek=dek,
        user_id=user_id,
        person_id=person.id,
        title="结婚纪念日",
        rule=ReminderRule.YEARLY,
        is_lunar=False,
        target_month=6,
        target_day=18,
        lead_days=[7, 1, 0],
        now=t0,
    )
    session.persons[person.id] = person
    session.reminders[lunar_rem.id] = lunar_rem
    session.reminders[solar_rem.id] = solar_rem
    assert lunar_rem.next_fire_at == datetime(2027, 9, 8, 1, 0, 0, tzinfo=UTC)
    assert solar_rem.next_fire_at == datetime(2027, 6, 11, 1, 0, 0, tzinfo=UTC)

    container = _FakeContainer(session=session, cipher=cipher, dek=dek, clock=clock)
    svc = ReminderService(container, push_provider=InMemoryPushRecorder())  # type: ignore[arg-type]

    # Lunar :done #1 -> advances strictly to 2028, stays ACTIVE, emits 1 telemetry
    l1 = await svc.mark_reminder_done(session, scope, lunar_rem.id)  # type: ignore[arg-type]
    assert l1.status is ReminderStatus.ACTIVE
    assert l1.next_fire_at == datetime(2028, 9, 26, 1, 0, 0, tzinfo=UTC)
    assert l1.next_lead_day == 7
    assert l1.action_done_at == t0
    assert l1.version == 2
    assert len(session.telemetry_events) == 1

    # Lunar :done #2 (same cycle, different Idempotency-Key) -> idempotent! Does NOT jump to 2029!
    clock.advance(seconds=30)
    l2 = await svc.mark_reminder_done(session, scope, lunar_rem.id)  # type: ignore[arg-type]
    assert l2.status is ReminderStatus.ACTIVE
    assert l2.next_fire_at == datetime(2028, 9, 26, 1, 0, 0, tzinfo=UTC)
    assert l2.version == 2
    assert l2.action_done_at == t0
    assert len(session.telemetry_events) == 1

    # Solar :done #1 & #2 -> advances 2027 -> 2028 and is idempotent on repeat
    s1 = await svc.mark_reminder_done(session, scope, solar_rem.id)  # type: ignore[arg-type]
    assert s1.status is ReminderStatus.ACTIVE
    assert s1.next_fire_at == datetime(2028, 6, 11, 1, 0, 0, tzinfo=UTC)
    assert s1.version == 2
    assert len(session.telemetry_events) == 2

    clock.advance(seconds=15)
    s2 = await svc.mark_reminder_done(session, scope, solar_rem.id)  # type: ignore[arg-type]
    assert s2.next_fire_at == datetime(2028, 6, 11, 1, 0, 0, tzinfo=UTC)
    assert s2.version == 2
    assert len(session.telemetry_events) == 2

    # Advance clock to 2028 lunar lead-7 window -> Lunar :done #3 advances cleanly to 2029!
    t_2028 = datetime(2028, 9, 26, 2, 0, 0, tzinfo=UTC)
    clock.set(t_2028)
    l3 = await svc.mark_reminder_done(session, scope, lunar_rem.id)  # type: ignore[arg-type]
    assert l3.status is ReminderStatus.ACTIVE
    assert l3.next_fire_at == datetime(2029, 9, 15, 1, 0, 0, tzinfo=UTC)
    assert l3.action_done_at == t_2028
    assert l3.version == 3
    assert len(session.telemetry_events) == 3


@pytest.mark.asyncio
async def test_mw023_patch_status_completed_on_yearly_never_kills_recurrence() -> None:
    user_id = new_id()
    scope = UserScope(user_id)
    t0 = datetime(2026, 12, 18, 8, 0, 0, tzinfo=UTC)
    cipher, dek = _make_cipher_and_dek(user_id)
    clock = ManualClock(t0)

    session = _FakeSession()
    person = _build_person_row(
        cipher=cipher,
        dek=dek,
        user_id=user_id,
        name="林晚",
        tier=Tier.GOLD,
        state=PersonState.ACTIVE,
        now=t0,
    )
    yearly_lunar = _build_reminder_row(
        cipher=cipher,
        dek=dek,
        user_id=user_id,
        person_id=person.id,
        title="农历中秋生日",
        rule=ReminderRule.YEARLY,
        is_lunar=True,
        target_month=8,
        target_day=15,
        lead_days=[7, 1, 0],
        now=t0,
    )
    once_rem = _build_reminder_row(
        cipher=cipher,
        dek=dek,
        user_id=user_id,
        person_id=person.id,
        title="周末寄贺卡",
        rule=ReminderRule.ONCE,
        once_date=date(2027, 5, 1),
        lead_days=[1, 0],
        now=t0,
    )
    archived_person = _build_person_row(
        cipher=cipher,
        dek=dek,
        user_id=user_id,
        name="归档人物",
        tier=Tier.SILVER,
        state=PersonState.ARCHIVED,
        now=t0,
        archived_at=t0,
    )
    archived_yearly = _build_reminder_row(
        cipher=cipher,
        dek=dek,
        user_id=user_id,
        person_id=archived_person.id,
        title="已暂停年度提醒",
        rule=ReminderRule.YEARLY,
        is_lunar=False,
        target_month=5,
        target_day=20,
        status=ReminderStatus.PAUSED,
        now=t0,
    )
    session.persons[person.id] = person
    session.persons[archived_person.id] = archived_person
    session.reminders[yearly_lunar.id] = yearly_lunar
    session.reminders[once_rem.id] = once_rem
    session.reminders[archived_yearly.id] = archived_yearly

    container = _FakeContainer(session=session, cipher=cipher, dek=dek, clock=clock)
    svc = ReminderService(container, push_provider=InMemoryPushRecorder())  # type: ignore[arg-type]

    # Legacy PATCH {"status": "completed"} on YEARLY reminder MUST NOT kill next year's schedule!
    patched = await svc.update_reminder(
        session,  # type: ignore[arg-type]
        scope,
        yearly_lunar.id,
        UpdateReminderInput(status=ReminderStatus.COMPLETED),
        expected_version=1,
    )
    assert patched.status is ReminderStatus.ACTIVE
    assert patched.next_fire_at == datetime(2028, 9, 26, 1, 0, 0, tzinfo=UTC)
    assert patched.next_lead_day == 7
    assert patched.action_done_at == t0
    assert patched.version == 2
    assert len(session.telemetry_events) == 1

    # Repeat PATCH {"status": "completed"} in the same cycle is idempotent (no double-advance/telemetry)
    clock.advance(seconds=20)
    patched_dup = await svc.update_reminder(
        session,  # type: ignore[arg-type]
        scope,
        yearly_lunar.id,
        UpdateReminderInput(status=ReminderStatus.COMPLETED),
        expected_version=2,
    )
    assert patched_dup.status is ReminderStatus.ACTIVE
    assert patched_dup.next_fire_at == datetime(2028, 9, 26, 1, 0, 0, tzinfo=UTC)
    assert patched_dup.version == 2
    assert len(session.telemetry_events) == 1

    # Editing lead_days/title after :done preserves 2028 cycle instead of pulling back to 2027!
    patched_lead = await svc.update_reminder(
        session,  # type: ignore[arg-type]
        scope,
        yearly_lunar.id,
        UpdateReminderInput(lead_days=[3, 0]),
        expected_version=2,
    )
    assert patched_lead.next_fire_at == datetime(2028, 9, 30, 1, 0, 0, tzinfo=UTC)
    assert patched_lead.next_lead_day == 3
    assert patched_lead.version == 3

    # Explicit pause on YEARLY reminder still works cleanly
    paused = await svc.update_reminder(
        session,  # type: ignore[arg-type]
        scope,
        yearly_lunar.id,
        UpdateReminderInput(status=ReminderStatus.PAUSED),
        expected_version=3,
    )
    assert paused.status is ReminderStatus.PAUSED
    assert paused.next_fire_at is None

    # PATCH {"status": "completed"} on ONCE reminder still completes cleanly
    once_patched = await svc.update_reminder(
        session,  # type: ignore[arg-type]
        scope,
        once_rem.id,
        UpdateReminderInput(status=ReminderStatus.COMPLETED),
        expected_version=1,
    )
    assert once_patched.status is ReminderStatus.COMPLETED
    assert once_patched.next_fire_at is None

    # Archived person's yearly reminder cannot be activated/completed via :done or PATCH
    with pytest.raises(ValidationFailedError):
        await svc.mark_reminder_done(session, scope, archived_yearly.id)  # type: ignore[arg-type]
    with pytest.raises(ValidationFailedError):
        await svc.update_reminder(
            session,  # type: ignore[arg-type]
            scope,
            archived_yearly.id,
            UpdateReminderInput(status=ReminderStatus.COMPLETED),
            expected_version=1,
        )
