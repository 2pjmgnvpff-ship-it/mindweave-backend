"""Async chat-to-scrapbook fact write-back & rolling thread summarization handlers."""

from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy import select

import mindweave.modules.capture as _capture_pkg  # noqa: F401
from mindweave.ai.ports import ModelGatewayPort
from mindweave.ai.schemas.contracts import ExtractRecordInput, KnownPersonRef
from mindweave.core.clock import to_user_local
from mindweave.core.dependencies import AppContainer, has_ai_processing_consent
from mindweave.core.dto import strip_forbidden_dev_jargon
from mindweave.core.errors import NotFoundError, UpstreamAIError
from mindweave.core.ids import new_id
from mindweave.core.orm import (
    CaptureRow,
    ChatMessageRow,
    ChatThreadRow,
    FactRow,
    InboxItemRow,
    PersonAliasRow,
    PersonRow,
    RecordRow,
    UserPreferenceRow,
)
from mindweave.modules.capture.domain.routing import normalize_mention
from mindweave.modules.capture.domain.voice_fusion import normalize_to_simplified_zh
from mindweave.modules.companion.domain.citation_processor import is_phantom_citation_person
from mindweave.modules.companion.domain.output_guard import sanitize_text
from mindweave.modules.companion.domain.tier_policy import (
    decide_chat_writeback_gate,
    is_interrogative_writeback_text,
    should_writeback_chat_message,
)
from mindweave.modules.memory.infra.reminders_helper import upsert_reminder_for_fact
from mindweave.modules.memory.infra.repository import (
    apply_bitemporal_supersession_for_fact,
    check_polarity_flip_for_person,
)
from mindweave.shared.enums import (
    UNASSIGNED_PERSON_SLUG,
    CaptureSource,
    CaptureStatus,
    CreatedBy,
    FactStatus,
    FactType,
    InboxItemKind,
    InboxItemStatus,
    PendingReason,
    PersonState,
    Polarity,
    RecordKind,
    RecordReviewState,
    ReminderStatus,
    RouteMode,
    SafetyCategory,
    SourceSpeaker,
    Tier,
    TimeStatus,
)
from mindweave.shared.pii import mask_hard_pii
from mindweave.shared.scopes import PersonScope
from mindweave.workers.ports import TASK_SUMMARIZE_THREAD, TASK_WRITEBACK_CHAT_FACTS


def _resolve_gateway(
    container: AppContainer,
    explicit: ModelGatewayPort | None = None,
) -> ModelGatewayPort:
    if explicit is not None:
        return explicit
    for key in ("model_gateway", "gateway", "ai_gateway"):
        candidate = container.extras.get(key)
        if candidate is not None:
            return candidate  # type: ignore[no-any-return]
    raise UpstreamAIError("ModelGatewayPort is not configured on AppContainer")


def _parse_iso_date(raw: str | None) -> date | None:
    if not raw:
        return None
    try:
        return date.fromisoformat(raw.strip()[:10])
    except ValueError:
        return None


@dataclass(frozen=True, slots=True)
class WritebackResult:
    capture_id: UUID
    record_ids: list[UUID]
    confirmed_fact_ids: list[UUID]
    pending_fact_ids: list[UUID]
    inbox_item_ids: list[UUID]
    status: str


_GENUINE_TABOO_CUE_RE = re.compile(
    r"(?:过敏|忌口|不吃|不能吃|不喝|不能喝|戒酒|禁酒|戒辣|戒糖|乳糖不耐|痛风|雷区|底线|最讨厌|绝对不能|别提|忌讳)",
    re.IGNORECASE,
)
_HOUSEHOLD_LOGISTICS_RE = re.compile(
    r"(?:漏水|水电|空调|冰箱|洗衣机|马桶|下水道|物业|房东|修水管|断网|路由器|快递|保洁|卫生间)",
    re.IGNORECASE,
)


def _normalize_writeback_fact_type(fact_type: FactType, content: str) -> FactType:
    """Prevent household maintenance/logistics complaints (e.g. 卫生间漏水) from polluting red TABOO."""
    if (
        fact_type is FactType.TABOO
        and _HOUSEHOLD_LOGISTICS_RE.search(content)
        and not _GENUINE_TABOO_CUE_RE.search(content)
    ):
        return FactType.NOTE
    return fact_type


async def writeback_facts_from_chat_message(
    container: AppContainer,
    *,
    scope: PersonScope,
    message_id: UUID,
    model_gateway: ModelGatewayPort | None = None,
    is_global_chat: bool = False,
) -> WritebackResult:
    """Extract personal/relationship facts from a user's chat message into the scrapbook via GatePolicy.

    Idempotent on `(user_id, f"chat-writeback:{message_id}")` via `captures.uq_captures_user_idem`.
    Uses 3-phase DB-session hygiene so NO PostgreSQL transaction or row lock is ever held across
    external LLM calls. Strictly preserves Invariants I1, I2, I3, I6, I10, and I12.
    """
    gateway = _resolve_gateway(container, model_gateway)
    idem_key = (
        f"global-chat-writeback:{message_id}" if is_global_chat else f"chat-writeback:{message_id}"
    )

    # -------------------------------------------------------------------------
    # Phase 1: Short pre-LLM DB read/init transaction (committed before LLM!)
    # -------------------------------------------------------------------------
    person_names_by_id: dict[UUID, str] = {}
    person_tiers_by_id: dict[UUID, Tier] = {}
    person_states_by_id: dict[UUID, PersonState] = {}
    aliases_by_person: dict[UUID, list[str]] = defaultdict(list)
    name_to_person_ids: dict[str, list[UUID]] = defaultdict(list)
    utterance_mentioned_pids: list[UUID] = []

    async with container.db.user_session(scope.user_scope) as session:
        if not await has_ai_processing_consent(session, scope.user_scope):
            return WritebackResult(
                capture_id=new_id(),
                record_ids=[],
                confirmed_fact_ids=[],
                pending_fact_ids=[],
                inbox_item_ids=[],
                status="skipped",
            )

        existing_capture = await session.scalar(
            select(CaptureRow).where(
                CaptureRow.user_id == scope.user_id,
                CaptureRow.idempotency_key == idem_key,
            )
        )

        if is_global_chat:
            person_row = await session.scalar(
                select(PersonRow).where(
                    PersonRow.user_id == scope.user_id,
                    PersonRow.id == scope.person_id,
                )
            )
        else:
            person_row = await session.scalar(
                select(PersonRow).where(
                    PersonRow.user_id == scope.user_id,
                    PersonRow.id == scope.person_id,
                    PersonRow.deleted_at.is_(None),
                    PersonRow.slug.is_distinct_from(UNASSIGNED_PERSON_SLUG),
                )
            )
        if person_row is None:
            raise NotFoundError("Person not found for chat fact write-back")

        msg_row = await session.scalar(
            select(ChatMessageRow).where(
                ChatMessageRow.user_id == scope.user_id,
                ChatMessageRow.person_id == scope.person_id,
                ChatMessageRow.id == message_id,
            )
        )
        if msg_row is None or bool(msg_row.excluded_from_context):
            return WritebackResult(
                capture_id=existing_capture.id if existing_capture is not None else new_id(),
                record_ids=[],
                confirmed_fact_ids=[],
                pending_fact_ids=[],
                inbox_item_ids=[],
                status="skipped",
            )

        if existing_capture is not None and existing_capture.status in (
            CaptureStatus.COMPLETED.value,
            CaptureStatus.NEEDS_REVIEW.value,
            CaptureStatus.SAVED_AS_NOTE.value,
        ):
            rec_ids = list(
                (
                    await session.scalars(
                        select(RecordRow.id).where(
                            RecordRow.user_id == scope.user_id,
                            RecordRow.capture_id == existing_capture.id,
                            RecordRow.deleted_at.is_(None),
                        )
                    )
                ).all()
            )
            fact_rows = list(
                (
                    await session.scalars(
                        select(FactRow).where(
                            FactRow.user_id == scope.user_id,
                            FactRow.capture_id == existing_capture.id,
                            FactRow.invalid_at.is_(None),
                        )
                    )
                ).all()
            )
            inbox_ids = list(
                (
                    await session.scalars(
                        select(InboxItemRow.id).where(
                            InboxItemRow.user_id == scope.user_id,
                            InboxItemRow.capture_id == existing_capture.id,
                        )
                    )
                ).all()
            )
            return WritebackResult(
                capture_id=existing_capture.id,
                record_ids=rec_ids,
                confirmed_fact_ids=[
                    f.id for f in fact_rows if f.status == FactStatus.CONFIRMED.value
                ],
                pending_fact_ids=[f.id for f in fact_rows if f.status == FactStatus.PENDING.value],
                inbox_item_ids=inbox_ids,
                status=existing_capture.status,
            )

        dek = await container.load_user_dek(session, scope.user_scope)
        now = container.clock.now()

        pref_row = await session.scalar(
            select(UserPreferenceRow).where(UserPreferenceRow.user_id == scope.user_id)
        )
        tz_name = pref_row.timezone if pref_row is not None else container.settings.default_timezone
        local_today = to_user_local(now, tz_name).date()

        raw_user_text = container.cipher.decrypt_str(
            dek,
            msg_row.content_enc,
            user_id=scope.user_id,
            table="chat_messages",
            column="content_enc",
            row_id=msg_row.id,
        )

        # Defense-in-depth writeback gate (MW-054 / P0-10 / Part II #36): skip questions, advice/planning
        # turns, greetings, XSS/test strings, and non-declarative chat turns.
        if not should_writeback_chat_message(
            raw_user_text, SafetyCategory(msg_row.safety_category)
        ):
            return WritebackResult(
                capture_id=existing_capture.id if existing_capture is not None else new_id(),
                record_ids=[],
                confirmed_fact_ids=[],
                pending_fact_ids=[],
                inbox_item_ids=[],
                status="skipped",
            )

        # Load user's active/provisional persons (excluding unassigned holding bucket & phantom descriptors)
        all_persons = list(
            (
                await session.scalars(
                    select(PersonRow).where(
                        PersonRow.user_id == scope.user_id,
                        PersonRow.deleted_at.is_(None),
                        PersonRow.archived_at.is_(None),
                        PersonRow.state != PersonState.ARCHIVED.value,
                        PersonRow.slug.is_distinct_from(UNASSIGNED_PERSON_SLUG),
                    )
                )
            ).all()
        )
        all_aliases = list(
            (
                await session.scalars(
                    select(PersonAliasRow).where(PersonAliasRow.user_id == scope.user_id)
                )
            ).all()
        )
        for arow in all_aliases:
            alias_str = container.cipher.decrypt_str(
                dek,
                arow.alias_enc,
                user_id=scope.user_id,
                table="person_aliases",
                column="alias_enc",
                row_id=arow.id,
            )
            if not is_phantom_citation_person(alias_str):
                aliases_by_person[arow.person_id].append(alias_str)

        known_refs: list[KnownPersonRef] = []
        for prow in all_persons:
            pname = container.cipher.decrypt_str(
                dek,
                prow.display_name_enc,
                user_id=scope.user_id,
                table="persons",
                column="display_name_enc",
                row_id=prow.id,
            )
            if prow.id != scope.person_id and is_phantom_citation_person(pname):
                continue
            person_names_by_id[prow.id] = pname
            person_tiers_by_id[prow.id] = Tier.from_any(prow.tier)
            person_states_by_id[prow.id] = PersonState(prow.state)
            prole = (
                container.cipher.decrypt_str(
                    dek,
                    prow.role_tag_enc,
                    user_id=scope.user_id,
                    table="persons",
                    column="role_tag_enc",
                    row_id=prow.id,
                )
                if prow.role_tag_enc is not None
                else ""
            )
            p_aliases = aliases_by_person.get(prow.id, [])
            for label in [pname, *p_aliases]:
                norm = label.strip().lower()
                if norm and prow.id not in name_to_person_ids[norm]:
                    name_to_person_ids[norm].append(prow.id)

            known_refs.append(
                KnownPersonRef(
                    person_id=prow.id,
                    display_name=mask_hard_pii(pname).masked_text,
                    aliases=[mask_hard_pii(a).masked_text for a in p_aliases],
                    tier=Tier.from_any(prow.tier),
                    role_tag=mask_hard_pii(prole).masked_text,
                )
            )

        lowered_msg = raw_user_text.lower()
        for label_norm, pids in sorted(
            name_to_person_ids.items(),
            key=lambda kv: len(kv[0]),
            reverse=True,
        ):
            if label_norm and label_norm in lowered_msg:
                for m_pid in pids:
                    if m_pid not in utterance_mentioned_pids:
                        utterance_mentioned_pids.append(m_pid)

        if is_global_chat and not utterance_mentioned_pids:
            return WritebackResult(
                capture_id=existing_capture.id if existing_capture is not None else new_id(),
                record_ids=[],
                confirmed_fact_ids=[],
                pending_fact_ids=[],
                inbox_item_ids=[],
                status="skipped",
            )

        eff_route_mode = (
            RouteMode.GLOBAL.value
            if (is_global_chat and len(utterance_mentioned_pids) != 1)
            else RouteMode.CURRENT.value
        )
        eff_scoped_pid = (
            utterance_mentioned_pids[0]
            if (is_global_chat and len(utterance_mentioned_pids) == 1)
            else (None if is_global_chat else scope.person_id)
        )
        eff_scoped_tier = (
            person_tiers_by_id.get(eff_scoped_pid)
            if eff_scoped_pid is not None
            else Tier.from_any(person_row.tier)
        )

        # Persist CaptureRow(source='chat') FIRST (Invariant I2)
        capture_id = existing_capture.id if existing_capture is not None else new_id()
        if existing_capture is None:
            raw_enc = container.cipher.encrypt_str(
                dek,
                raw_user_text,
                user_id=scope.user_id,
                table="captures",
                column="raw_text_enc",
                row_id=capture_id,
            )
            capture_row = CaptureRow(
                id=capture_id,
                user_id=scope.user_id,
                source=CaptureSource.CHAT.value,
                route_mode=eff_route_mode,
                scoped_person_id=eff_scoped_pid,
                status=CaptureStatus.EXTRACTING.value,
                raw_text_enc=raw_enc,
                safety_category=msg_row.safety_category,
                idempotency_key=idem_key,
                created_at=now,
            )
            session.add(capture_row)
            await session.flush()

        extract_input = ExtractRecordInput(
            text=mask_hard_pii(raw_user_text).masked_text,
            current_date=local_today.isoformat(),
            route_mode=eff_route_mode,
            scoped_person_id=eff_scoped_pid,
            scoped_person_tier=eff_scoped_tier,
            input_source=CaptureSource.CHAT.value,
            known_persons=known_refs,
        )

    # -------------------------------------------------------------------------
    # Phase 2: External LLM extraction with ZERO open DB session / ZERO locks!
    # -------------------------------------------------------------------------
    meter_obj = getattr(gateway, "meter", None)
    pre_meter_ids: set[UUID] = (
        {r.id for r in meter_obj.recent_records}
        if meter_obj is not None and hasattr(meter_obj, "recent_records")
        else set()
    )
    extraction_failed = False
    extract_out: Any = None
    prompt_ver = ""
    model_prof = ""
    try:
        extract_out, prompt_ver, model_prof = await gateway.extract_record(
            scope=scope.user_scope,
            payload=extract_input,
            session=None,
        )
    except Exception:
        extraction_failed = True

    # -------------------------------------------------------------------------
    # Phase 3: Short post-LLM DB write transaction
    # -------------------------------------------------------------------------
    record_ids: list[UUID] = []
    confirmed_fact_ids: list[UUID] = []
    pending_fact_ids: list[UUID] = []
    inbox_item_ids: list[UUID] = []

    async with container.db.user_session(scope.user_scope) as session:
        if (
            meter_obj is not None
            and hasattr(meter_obj, "recent_records")
            and hasattr(meter_obj, "persist_record")
        ):
            for entry in list(meter_obj.recent_records):
                if entry.id not in pre_meter_ids and entry.user_id == scope.user_id:
                    await meter_obj.persist_record(session, entry)

        capture_row_loaded = await session.get(CaptureRow, capture_id)
        if capture_row_loaded is None:
            return WritebackResult(
                capture_id=capture_id,
                record_ids=[],
                confirmed_fact_ids=[],
                pending_fact_ids=[],
                inbox_item_ids=[],
                status="skipped",
            )
        capture_row = capture_row_loaded

        # If message was forgotten or deleted while LLM was running, abort cleanly!
        current_msg = await session.get(ChatMessageRow, message_id)
        if current_msg is None or bool(current_msg.excluded_from_context):
            capture_row.status = CaptureStatus.REVERTED.value
            capture_row.raw_text_enc = None
            capture_row.completed_at = container.clock.now()
            await session.flush()
            return WritebackResult(
                capture_id=capture_id,
                record_ids=[],
                confirmed_fact_ids=[],
                pending_fact_ids=[],
                inbox_item_ids=[],
                status="skipped",
            )

        if extraction_failed or extract_out is None:
            # Invariant I2 graceful degradation: never lose user input on extraction failure
            fallback_pid = (
                utterance_mentioned_pids[0]
                if (is_global_chat and utterance_mentioned_pids)
                else scope.person_id
            )
            fallback_cands = (
                list(utterance_mentioned_pids)
                if (is_global_chat and len(utterance_mentioned_pids) > 1)
                else [fallback_pid]
            )
            rec_id = new_id()
            fallback_title = "聊天随手备忘"
            snippet_str = (
                sanitize_text(" ".join(raw_user_text.split())[:80], allow_empty=True).cleaned_text
                or fallback_title
            )
            rec_row = RecordRow(
                id=rec_id,
                user_id=scope.user_id,
                person_id=fallback_pid,
                capture_id=capture_id,
                kind=RecordKind.NOTE.value,
                title_enc=container.cipher.encrypt_str(
                    dek,
                    fallback_title,
                    user_id=scope.user_id,
                    table="records",
                    column="title_enc",
                    row_id=rec_id,
                ),
                body_enc=container.cipher.encrypt_str(
                    dek,
                    raw_user_text,
                    user_id=scope.user_id,
                    table="records",
                    column="body_enc",
                    row_id=rec_id,
                ),
                snippet_enc=container.cipher.encrypt_str(
                    dek,
                    snippet_str,
                    user_id=scope.user_id,
                    table="records",
                    column="snippet_enc",
                    row_id=rec_id,
                ),
                happened_on=local_today,
                pinned=False,
                review_state=RecordReviewState.HELD.value,
                version=1,
                created_at=now,
                updated_at=now,
            )
            session.add(rec_row)

            fid = new_id()
            frow = FactRow(
                id=fid,
                user_id=scope.user_id,
                person_id=fallback_pid if len(fallback_cands) == 1 else None,
                record_id=rec_id,
                capture_id=capture_id,
                type=FactType.NOTE.value,
                polarity=Polarity.NEUTRAL.value,
                time_status=TimeStatus.CURRENT.value,
                source_speaker=SourceSpeaker.NARRATOR.value,
                content_enc=container.cipher.encrypt_str(
                    dek,
                    raw_user_text,
                    user_id=scope.user_id,
                    table="facts",
                    column="content_enc",
                    row_id=fid,
                ),
                status=FactStatus.PENDING.value,
                pending_reason=PendingReason.EXTRACTION_FAILED.value,
                confidence=0.0,
                created_by=CreatedBy.AI.value,
                valid_at=now,
                version=1,
                created_at=now,
                updated_at=now,
            )
            session.add(frow)

            iid = new_id()
            scoped_pname = person_names_by_id.get(fallback_pid, "")
            irow = InboxItemRow(
                id=iid,
                user_id=scope.user_id,
                person_id=fallback_pid if len(fallback_cands) == 1 else None,
                capture_id=capture_id,
                record_id=rec_id,
                kind=InboxItemKind.FACT_CONFIRM.value,
                status=InboxItemStatus.OPEN.value,
                fact_ids=[fid],
                candidate_person_ids=fallback_cands,
                payload_enc=container.cipher.encrypt_json(
                    dek,
                    {
                        "summary": snippet_str,
                        "title": fallback_title,
                        "content": snippet_str,
                        "factType": FactType.NOTE.value,
                        "personName": scoped_pname,
                        "pendingReason": PendingReason.EXTRACTION_FAILED.value,
                    },
                    user_id=scope.user_id,
                    table="inbox_items",
                    column="payload_enc",
                    row_id=iid,
                ),
                created_at=now,
            )
            session.add(irow)

            capture_row.status = CaptureStatus.SAVED_AS_NOTE.value
            capture_row.error_code = "extraction_failed"
            capture_row.completed_at = now
            await session.flush()

            return WritebackResult(
                capture_id=capture_id,
                record_ids=[rec_id],
                confirmed_fact_ids=[],
                pending_fact_ids=[fid],
                inbox_item_ids=[iid],
                status=capture_row.status,
            )

        capture_row.prompt_version = prompt_ver
        capture_row.model_profile = model_prof
        capture_row.safety_category = extract_out.safety_flag.value

        # Filter out any interrogative/question-shaped extracted facts before persisting
        declarative_facts = [
            f
            for f in extract_out.facts
            if not is_interrogative_writeback_text(
                sanitize_text(f.content, allow_empty=True).cleaned_text or f.content.strip()
            )
        ]
        if (
            extract_out.crisis_flag
            or extract_out.safety_flag in (SafetyCategory.CRISIS, SafetyCategory.VIOLENCE_VICTIM)
            or not declarative_facts
        ):
            capture_row.status = CaptureStatus.COMPLETED.value
            capture_row.completed_at = now
            await session.flush()
            return WritebackResult(
                capture_id=capture_id,
                record_ids=[],
                confirmed_fact_ids=[],
                pending_fact_ids=[],
                inbox_item_ids=[],
                status=capture_row.status,
            )

        # Group extracted facts by resolved target person without misattributing multi-person turns!
        candidate_lookup = {c.mention.strip().lower(): c for c in extract_out.persons}
        distinct_targets: set[UUID] = set()
        resolved_items: list[tuple[UUID, list[UUID], bool, Any]] = []

        sorted_label_entries = sorted(
            name_to_person_ids.items(),
            key=lambda kv: len(kv[0]),
            reverse=True,
        )

        for item in declarative_facts:
            mention_norm = item.person_mention.strip().lower()
            cand = candidate_lookup.get(mention_norm)
            content_low = (item.content or "").lower()
            content_hits: list[UUID] = []
            for lbl_norm, lbl_pids in sorted_label_entries:
                if lbl_norm and lbl_norm in content_low:
                    for h_pid in lbl_pids:
                        if h_pid in person_tiers_by_id and h_pid not in content_hits:
                            content_hits.append(h_pid)

            if mention_norm in name_to_person_ids:
                matched_ids = [
                    pid for pid in name_to_person_ids[mention_norm] if pid in person_tiers_by_id
                ]
                if len(matched_ids) == 1:
                    target_pid = matched_ids[0]
                    cands = [target_pid]
                elif len(matched_ids) > 1:
                    if item.person_id is not None and item.person_id in matched_ids:
                        target_pid = item.person_id
                    elif (
                        cand is not None
                        and cand.matched_person_id is not None
                        and cand.matched_person_id in matched_ids
                    ):
                        target_pid = cand.matched_person_id
                    elif not is_global_chat and scope.person_id in matched_ids:
                        target_pid = scope.person_id
                    else:
                        target_pid = matched_ids[0]
                    cands = matched_ids
                else:
                    target_pid = (
                        utterance_mentioned_pids[0]
                        if (is_global_chat and utterance_mentioned_pids)
                        else scope.person_id
                    )
                    cands = [target_pid]
            elif (
                cand is not None
                and cand.matched_person_id is not None
                and cand.matched_person_id in person_tiers_by_id
            ):
                target_pid = cand.matched_person_id
                cands = [cid for cid in cand.candidate_person_ids if cid in person_tiers_by_id] or [
                    target_pid
                ]
            elif len(content_hits) == 1:
                target_pid = content_hits[0]
                cands = [target_pid]
            elif item.person_id is not None and item.person_id in person_tiers_by_id:
                if len(content_hits) > 1:
                    target_pid = content_hits[0]
                    cands = content_hits
                else:
                    target_pid = item.person_id
                    cands = [target_pid]
            elif is_global_chat:
                if len(utterance_mentioned_pids) == 1:
                    target_pid = utterance_mentioned_pids[0]
                    cands = [target_pid]
                else:
                    target_pid = utterance_mentioned_pids[0]
                    cands = list(utterance_mentioned_pids)
            else:
                if len(content_hits) > 1:
                    target_pid = scope.person_id
                    cands = content_hits
                else:
                    target_pid = scope.person_id
                    cands = [scope.person_id]

            distinct_targets.add(target_pid)
            if is_global_chat:
                is_locked_to_current = (
                    len(utterance_mentioned_pids) == 1
                    and target_pid == utterance_mentioned_pids[0]
                    and len(cands) == 1
                )
            else:
                is_locked_to_current = target_pid == scope.person_id and len(cands) == 1
            resolved_items.append((target_pid, cands, is_locked_to_current, item))

        multi_person = (len(distinct_targets) > 1) or (
            is_global_chat and len(utterance_mentioned_pids) > 1
        )
        records_by_person: dict[UUID, RecordRow] = {}
        confirmed_persons: set[UUID] = set()

        for target_pid, cands, is_locked_to_current, item in resolved_items:
            target_tier = person_tiers_by_id[target_pid]
            target_state = person_states_by_id[target_pid]

            rec_row_existing = records_by_person.get(target_pid)
            if rec_row_existing is None:
                rec_id = new_id()
                target_surface_forms = {
                    normalize_mention(normalize_to_simplified_zh(lbl.strip()))
                    for lbl in [
                        person_names_by_id.get(target_pid, ""),
                        *aliases_by_person.get(target_pid, []),
                    ]
                    if lbl and lbl.strip()
                }
                if item.person_mention and item.person_mention.strip():
                    norm_item_mention = normalize_mention(
                        normalize_to_simplified_zh(item.person_mention.strip())
                    )
                    if norm_item_mention:
                        target_surface_forms.add(norm_item_mention)

                matched_wb_journal = next(
                    (
                        j
                        for j in extract_out.person_journals
                        if j.person_id is not None and j.person_id == target_pid
                    ),
                    None,
                )
                if matched_wb_journal is None:
                    matched_wb_journal = next(
                        (
                            j
                            for j in extract_out.person_journals
                            if j.person_id is None
                            and normalize_mention(
                                normalize_to_simplified_zh(j.person_mention.strip())
                            )
                            in target_surface_forms
                        ),
                        None,
                    )
                wb_journal_title = (
                    strip_forbidden_dev_jargon(matched_wb_journal.card_title.strip())
                    if matched_wb_journal is not None
                    else ""
                )
                wb_journal_body = (
                    strip_forbidden_dev_jargon(matched_wb_journal.journal_body.strip())
                    if matched_wb_journal is not None
                    else ""
                )
                raw_title = (
                    wb_journal_title
                    or strip_forbidden_dev_jargon(item.title.strip())
                    or strip_forbidden_dev_jargon(item.content.strip()[:24])
                    or "手帐便签"
                )
                clean_title = (
                    strip_forbidden_dev_jargon(
                        sanitize_text(raw_title, allow_empty=True).cleaned_text
                    )
                    or "手帐便签"
                )
                raw_body_src = wb_journal_body or strip_forbidden_dev_jargon(raw_user_text)
                clean_body = (
                    strip_forbidden_dev_jargon(
                        sanitize_text(raw_body_src, allow_empty=True).cleaned_text
                    )
                    or strip_forbidden_dev_jargon(raw_user_text)
                    or raw_user_text
                )
                clean_snippet = (
                    sanitize_text(clean_body[:80], allow_empty=True).cleaned_text
                    if matched_wb_journal
                    else sanitize_text(item.content.strip()[:80], allow_empty=True).cleaned_text
                ) or clean_title
                is_gold_venting = extract_out.is_venting_or_irony and target_tier is Tier.GOLD
                rec_state = (
                    RecordReviewState.HELD.value
                    if is_gold_venting
                    else RecordReviewState.NORMAL.value
                )
                rec_row_existing = RecordRow(
                    id=rec_id,
                    user_id=scope.user_id,
                    person_id=target_pid,
                    capture_id=capture_id,
                    kind=RecordKind.NOTE.value,
                    title_enc=container.cipher.encrypt_str(
                        dek,
                        clean_title,
                        user_id=scope.user_id,
                        table="records",
                        column="title_enc",
                        row_id=rec_id,
                    ),
                    body_enc=container.cipher.encrypt_str(
                        dek,
                        clean_body,
                        user_id=scope.user_id,
                        table="records",
                        column="body_enc",
                        row_id=rec_id,
                    ),
                    snippet_enc=container.cipher.encrypt_str(
                        dek,
                        clean_snippet,
                        user_id=scope.user_id,
                        table="records",
                        column="snippet_enc",
                        row_id=rec_id,
                    ),
                    happened_on=local_today,
                    pinned=True,
                    review_state=rec_state,
                    version=1,
                    created_at=now,
                    updated_at=now,
                )
                session.add(rec_row_existing)
                await session.flush()
                records_by_person[target_pid] = rec_row_existing
                record_ids.append(rec_id)

            clean_fact_content = (
                sanitize_text(item.content, allow_empty=True).cleaned_text or item.content.strip()
            )
            effective_fact_type = _normalize_writeback_fact_type(item.fact_type, clean_fact_content)
            raw_fact_title = item.title.strip() or clean_fact_content[:24] or "手帐便签"
            clean_fact_title = (
                sanitize_text(raw_fact_title, allow_empty=True).cleaned_text or "手帐便签"
            )

            candidate_count = (
                2 if extract_out.needs_disambiguation and len(cands) == 1 else len(cands)
            )
            is_polarity_flip = False
            if len(cands) == 1:
                is_polarity_flip = await check_polarity_flip_for_person(
                    session,
                    scope=scope.user_scope,
                    person_id=target_pid,
                    fact_type=effective_fact_type,
                    polarity=item.polarity,
                    content=clean_fact_content,
                    dek=dek,
                    cipher=container.cipher,
                )

            fact_status, pending_reason = decide_chat_writeback_gate(
                fact_type=effective_fact_type,
                confidence=item.confidence,
                candidate_count=candidate_count,
                multi_person=multi_person,
                scoped_locked=is_locked_to_current,
                is_venting_or_irony=extract_out.is_venting_or_irony,
                tier=target_tier,
                person_state=target_state,
                source_speaker=item.source_speaker,
                polarity_flipped=is_polarity_flip,
                extraction_ok=True,
                confidence_threshold=container.settings.gate_confidence_threshold,
                is_chat_writeback=True,
            )

            fid = new_id()
            frow = FactRow(
                id=fid,
                user_id=scope.user_id,
                person_id=target_pid if len(cands) == 1 else None,
                record_id=rec_row_existing.id,
                capture_id=capture_id,
                type=effective_fact_type.value,
                polarity=item.polarity.value,
                time_status=item.time_status.value,
                source_speaker=item.source_speaker.value,
                content_enc=container.cipher.encrypt_str(
                    dek,
                    clean_fact_content,
                    user_id=scope.user_id,
                    table="facts",
                    column="content_enc",
                    row_id=fid,
                ),
                trigger_date=_parse_iso_date(item.trigger_date),
                is_lunar=item.is_lunar,
                lunar_month=item.lunar_month,
                lunar_day=item.lunar_day,
                lunar_is_leap_month=False,
                status=fact_status.value,
                pending_reason=pending_reason.value if pending_reason is not None else None,
                confidence=item.confidence,
                created_by=CreatedBy.AI.value,
                valid_at=now,
                prompt_version=prompt_ver,
                version=1,
                created_at=now,
                updated_at=now,
            )
            session.add(frow)
            await session.flush()

            has_explicit_remind = "should_remind" in item.model_fields_set
            should_upsert_rem = (
                bool(item.should_remind)
                if has_explicit_remind
                else effective_fact_type in (FactType.DATE, FactType.PROMISE)
            )
            explicit_rec = item.reminder_recurrence if has_explicit_remind else None

            if fact_status is FactStatus.CONFIRMED:
                confirmed_fact_ids.append(fid)
                confirmed_persons.add(target_pid)
                await apply_bitemporal_supersession_for_fact(
                    session,
                    scope=scope.user_scope,
                    dek=dek,
                    cipher=container.cipher,
                    new_fact=frow,
                    new_fact_content=clean_fact_content,
                    now=now,
                )
                if should_upsert_rem:
                    await upsert_reminder_for_fact(
                        session,
                        scope=scope.user_scope,
                        dek=dek,
                        cipher=container.cipher,
                        fact=frow,
                        fact_content=clean_fact_content,
                        desired_status=ReminderStatus.ACTIVE,
                        now=now,
                        tz_name=tz_name,
                        explicit_recurrence=explicit_rec,
                    )
            else:
                pending_fact_ids.append(fid)
                if should_upsert_rem and frow.person_id is not None:
                    await upsert_reminder_for_fact(
                        session,
                        scope=scope.user_scope,
                        dek=dek,
                        cipher=container.cipher,
                        fact=frow,
                        fact_content=clean_fact_content,
                        desired_status=ReminderStatus.PROPOSED,
                        now=now,
                        tz_name=tz_name,
                        explicit_recurrence=explicit_rec,
                    )

                if pending_reason is PendingReason.VENTING:
                    ikind = InboxItemKind.VENTING_HOLD
                    expires_at = now + timedelta(hours=container.settings.venting_hold_expiry_hours)
                elif pending_reason is PendingReason.AMBIGUOUS_PERSON:
                    ikind = InboxItemKind.PERSON_DISAMBIGUATION
                    expires_at = None
                elif pending_reason is PendingReason.NEW_PERSON:
                    ikind = InboxItemKind.NEW_PERSON_CONFIRM
                    expires_at = None
                else:
                    ikind = InboxItemKind.FACT_CONFIRM
                    expires_at = None

                if clean_fact_title and clean_fact_title not in clean_fact_content:
                    summary_text = f"{clean_fact_title}：{clean_fact_content}"
                else:
                    summary_text = clean_fact_content or clean_fact_title or "待确认手帐要点"
                target_person_name = person_names_by_id.get(target_pid, "")

                wb_payload_obj: dict[str, Any] = {
                    "summary": summary_text,
                    "title": clean_fact_title,
                    "content": clean_fact_content,
                    "factType": effective_fact_type.value,
                    "personName": target_person_name,
                    "mention": item.person_mention.strip() or target_person_name,
                    "pendingReason": (
                        pending_reason.value if pending_reason is not None else "review"
                    ),
                }
                if has_explicit_remind:
                    wb_payload_obj["factReminderPrefs"] = {
                        str(fid): {
                            "shouldRemind": bool(item.should_remind),
                            "recurrence": item.reminder_recurrence,
                        }
                    }

                iid = new_id()
                irow = InboxItemRow(
                    id=iid,
                    user_id=scope.user_id,
                    person_id=target_pid if len(cands) == 1 else None,
                    capture_id=capture_id,
                    record_id=rec_row_existing.id,
                    kind=ikind.value,
                    status=InboxItemStatus.OPEN.value,
                    fact_ids=[fid],
                    candidate_person_ids=cands,
                    payload_enc=container.cipher.encrypt_json(
                        dek,
                        wb_payload_obj,
                        user_id=scope.user_id,
                        table="inbox_items",
                        column="payload_enc",
                        row_id=iid,
                    ),
                    expires_at=expires_at,
                    created_at=now,
                )
                session.add(irow)
                inbox_item_ids.append(iid)

        for target_pid, rec_row in records_by_person.items():
            if target_pid not in confirmed_persons:
                rec_row.review_state = RecordReviewState.HELD.value
                rec_row.pinned = False

        capture_row.status = (
            CaptureStatus.NEEDS_REVIEW.value if pending_fact_ids else CaptureStatus.COMPLETED.value
        )
        capture_row.undo_deadline = (
            now + timedelta(seconds=container.settings.undo_window_seconds)
            if confirmed_fact_ids and not pending_fact_ids
            else None
        )
        capture_row.completed_at = now
        await session.flush()

        return WritebackResult(
            capture_id=capture_id,
            record_ids=record_ids,
            confirmed_fact_ids=confirmed_fact_ids,
            pending_fact_ids=pending_fact_ids,
            inbox_item_ids=inbox_item_ids,
            status=capture_row.status,
        )


async def schedule_debounced_thread_reflection(
    container: AppContainer,
    *,
    scope: PersonScope,
    thread_id: UUID,
    last_message_id: UUID | None = None,
    after_seconds: int = 600,
) -> None:
    """Enqueue or push forward (`langmem` MIT idle-debounce pattern) a queued thread reflection job."""
    from sqlalchemy.dialects.postgresql import insert as pg_insert

    from mindweave.core.orm import BackgroundJobRow

    now = container.clock.now()
    run_at = now + timedelta(seconds=max(0, after_seconds))
    idem_key = f"chat-reflect-debounce:{thread_id}"
    payload: dict[str, Any] = {
        "user_id": str(scope.user_id),
        "person_id": str(scope.person_id),
        "thread_id": str(thread_id),
    }
    if last_message_id is not None:
        payload["last_message_id"] = str(last_message_id)

    async with container.db.system_session() as sys_sess:
        stmt = (
            pg_insert(BackgroundJobRow)
            .values(
                id=new_id(),
                user_id=scope.user_id,
                task_name=TASK_SUMMARIZE_THREAD,
                payload_json=payload,
                idempotency_key=idem_key,
                status="queued",
                attempts=0,
                max_attempts=5,
                run_at=run_at,
                created_at=now,
                updated_at=now,
            )
            .on_conflict_do_update(
                index_elements=["idempotency_key"],
                set_={
                    "run_at": run_at,
                    "payload_json": payload,
                    "updated_at": now,
                },
                where=BackgroundJobRow.status == "queued",
            )
        )
        await sys_sess.execute(stmt)


async def summarize_chat_thread(
    container: AppContainer,
    *,
    scope: PersonScope,
    model_gateway: ModelGatewayPort | None = None,
    expected_last_message_id: UUID | None = None,
) -> str | None:
    """Update `ChatThreadRow.rolling_summary_enc` from recent conversation turns.

    Uses 3-phase DB-session hygiene so NO PostgreSQL transaction or `FOR UPDATE` row lock
    is ever held across external LLM calls (`P0-10`).
    """
    gateway = _resolve_gateway(container, model_gateway)

    # Phase 1: Short read-only session (NO FOR UPDATE lock held during LLM!)
    async with container.db.user_session(scope.user_scope) as session:
        if not await has_ai_processing_consent(session, scope.user_scope):
            return None

        person_row = await session.scalar(
            select(PersonRow).where(
                PersonRow.user_id == scope.user_id,
                PersonRow.id == scope.person_id,
                PersonRow.deleted_at.is_(None),
                PersonRow.slug.is_distinct_from(UNASSIGNED_PERSON_SLUG),
            )
        )
        if person_row is None:
            raise NotFoundError("Person not found for thread summarization")

        thread = await session.scalar(
            select(ChatThreadRow).where(
                ChatThreadRow.user_id == scope.user_id,
                ChatThreadRow.person_id == scope.person_id,
            )
        )
        if thread is None:
            return None

        dek = await container.load_user_dek(session, scope.user_scope)
        person_name = container.cipher.decrypt_str(
            dek,
            person_row.display_name_enc,
            user_id=scope.user_id,
            table="persons",
            column="display_name_enc",
            row_id=person_row.id,
        )

        prev_summary: str | None = None
        if thread.rolling_summary_enc is not None:
            prev_summary = container.cipher.decrypt_str(
                dek,
                thread.rolling_summary_enc,
                user_id=scope.user_id,
                table="chat_threads",
                column="rolling_summary_enc",
                row_id=thread.id,
            )

        recent_rows = list(
            (
                await session.scalars(
                    select(ChatMessageRow)
                    .where(
                        ChatMessageRow.user_id == scope.user_id,
                        ChatMessageRow.person_id == scope.person_id,
                        ChatMessageRow.excluded_from_context.is_(False),
                    )
                    .order_by(ChatMessageRow.created_at.desc(), ChatMessageRow.id.desc())
                    .limit(12)
                )
            ).all()
        )
        if not recent_rows:
            if thread.rolling_summary_enc is not None:
                thread.rolling_summary_enc = None
                thread.updated_at = container.clock.now()
                await session.flush()
            return None

        latest_msg_id = recent_rows[0].id
        if expected_last_message_id is not None and latest_msg_id != expected_last_message_id:
            # Newer turns arrived after the debounced job watermark; let newer job consolidate
            return prev_summary

        recent_rows.reverse()
        lines: list[str] = []
        for r in recent_rows:
            txt = container.cipher.decrypt_str(
                dek,
                r.content_enc,
                user_id=scope.user_id,
                table="chat_messages",
                column="content_enc",
                row_id=r.id,
            )
            lines.append(f"{r.role}: {mask_hard_pii(txt).masked_text}")
        thread_id = thread.id

    # Phase 2: External LLM call with ZERO open DB session / ZERO locks!
    meter_obj = getattr(gateway, "meter", None)
    pre_meter_ids: set[UUID] = (
        {r.id for r in meter_obj.recent_records}
        if meter_obj is not None and hasattr(meter_obj, "recent_records")
        else set()
    )
    new_summary_raw = await gateway.summarize_thread(
        scope=scope.user_scope,
        person_name=mask_hard_pii(person_name).masked_text,
        previous_summary=mask_hard_pii(prev_summary).masked_text if prev_summary else None,
        turns_text="\n".join(lines),
        session=None,
    )
    cleaned_summary = sanitize_text(new_summary_raw, allow_empty=True).cleaned_text

    # Phase 3: Short write transaction with row lock + mid-flight forget guard
    async with container.db.user_session(scope.user_scope) as session:
        if (
            meter_obj is not None
            and hasattr(meter_obj, "recent_records")
            and hasattr(meter_obj, "persist_record")
        ):
            for entry in list(meter_obj.recent_records):
                if entry.id not in pre_meter_ids and entry.user_id == scope.user_id:
                    await meter_obj.persist_record(session, entry)

        if not cleaned_summary:
            return prev_summary

        locked_thread = await session.scalar(
            select(ChatThreadRow)
            .where(
                ChatThreadRow.user_id == scope.user_id,
                ChatThreadRow.id == thread_id,
            )
            .with_for_update()
        )
        if locked_thread is None:
            return None

        # Guard against mid-flight forget/clear: ensure latest message is still active
        latest_active = await session.scalar(
            select(ChatMessageRow.id)
            .where(
                ChatMessageRow.user_id == scope.user_id,
                ChatMessageRow.person_id == scope.person_id,
                ChatMessageRow.excluded_from_context.is_(False),
            )
            .order_by(ChatMessageRow.created_at.desc(), ChatMessageRow.id.desc())
            .limit(1)
        )
        if latest_active is None or (
            expected_last_message_id is not None and latest_active != expected_last_message_id
        ):
            return prev_summary

        locked_thread.rolling_summary_enc = container.cipher.encrypt_str(
            dek,
            cleaned_summary,
            user_id=scope.user_id,
            table="chat_threads",
            column="rolling_summary_enc",
            row_id=locked_thread.id,
        )
        locked_thread.updated_at = container.clock.now()
        await session.flush()
        return cleaned_summary


def _extract_job_mapping(job_or_payload: Any) -> dict[str, Any]:
    if isinstance(job_or_payload, dict):
        return job_or_payload
    payload_attr = getattr(job_or_payload, "payload", None)
    if isinstance(payload_attr, dict):
        return payload_attr
    return dict(job_or_payload)


async def handle_writeback_chat_facts_job(
    container: AppContainer,
    payload: Any,
    *,
    model_gateway: ModelGatewayPort | None = None,
) -> WritebackResult:
    """Worker entrypoint for `TASK_WRITEBACK_CHAT_FACTS` (accepts `dict` or `ClaimedJob`)."""
    data = _extract_job_mapping(payload)
    scope = PersonScope(
        user_id=UUID(str(data["user_id"])),
        person_id=UUID(str(data["person_id"])),
    )
    message_id = UUID(str(data["message_id"]))
    return await writeback_facts_from_chat_message(
        container,
        scope=scope,
        message_id=message_id,
        model_gateway=model_gateway,
    )


async def handle_summarize_thread_job(
    container: AppContainer,
    payload: Any,
    *,
    model_gateway: ModelGatewayPort | None = None,
) -> str | None:
    """Worker entrypoint for `TASK_SUMMARIZE_THREAD` (accepts `dict` or `ClaimedJob`)."""
    data = _extract_job_mapping(payload)
    scope = PersonScope(
        user_id=UUID(str(data["user_id"])),
        person_id=UUID(str(data["person_id"])),
    )
    raw_last_id = data.get("last_message_id")
    expected_last_id = UUID(str(raw_last_id)) if raw_last_id else None
    return await summarize_chat_thread(
        container,
        scope=scope,
        model_gateway=model_gateway,
        expected_last_message_id=expected_last_id,
    )


def register_companion_worker_handlers(
    runner: Any,
    container: AppContainer,
    *,
    model_gateway: ModelGatewayPort | None = None,
) -> None:
    """Register `TASK_WRITEBACK_CHAT_FACTS` and `TASK_SUMMARIZE_THREAD` handlers on `WorkerRunner`."""

    async def _on_writeback(job: Any) -> WritebackResult:
        return await handle_writeback_chat_facts_job(container, job, model_gateway=model_gateway)

    async def _on_summarize(job: Any) -> str | None:
        return await handle_summarize_thread_job(container, job, model_gateway=model_gateway)

    runner.register_handler(TASK_WRITEBACK_CHAT_FACTS, _on_writeback)
    runner.register_handler(TASK_SUMMARIZE_THREAD, _on_summarize)
