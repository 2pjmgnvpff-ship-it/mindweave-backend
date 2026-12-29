"""Application use-case service for Cupid Companion Chat (REST & SSE)."""

from __future__ import annotations

import asyncio
import inspect
import json
import re
import time
from collections.abc import AsyncIterator, Mapping, Sequence
from collections.abc import Set as AbstractSet
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Any, Literal
from uuid import UUID

import anyio
from sqlalchemy import and_, delete, exists, func, or_, select, tuple_
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from mindweave.ai.ports import ModelGatewayPort, SafetyServicePort
from mindweave.ai.schemas.contracts import CompanionChatOutput, SafetyDecision
from mindweave.core.clock import to_user_local
from mindweave.core.dependencies import AppContainer
from mindweave.core.errors import AppError, UpstreamAIError, ValidationFailedError
from mindweave.core.idempotency import hash_request_payload
from mindweave.core.ids import new_id
from mindweave.core.logging import get_logger
from mindweave.core.orm import (
    BackgroundJobRow,
    ChatMessageRow,
    ChatThreadRow,
    FactRow,
    IdempotencyKeyRow,
    PersonAliasRow,
    PersonRow,
    RecordRow,
    SocialCircleRow,
    TelemetryEventRow,
    UserPreferenceRow,
)
from mindweave.modules.companion.application.dto import (
    ChatMessageDto,
    ChatMessagePage,
    ChatTurnResponse,
    ClearChatHistoryResponse,
    CrisisCardDto,
    ProposedActionCardDto,
    WritebackFactItemDto,
)
from mindweave.modules.companion.application.safety_fallback import BuiltinSafetyFallback
from mindweave.modules.companion.application.writeback import writeback_facts_from_chat_message
from mindweave.modules.companion.domain.agent_tools import (
    AgentMemorySandbox,
    SandboxRecordEntry,
)
from mindweave.modules.companion.domain.citation_processor import (
    StreamingCitationProcessor,
    VerifiedCitation,
    process_complete_citations,
)
from mindweave.modules.companion.domain.output_guard import (
    FALLBACK_SAFE_REPLY,
    SILVER_LOYAL_FALLBACK_REPLY,
    SentenceBufferedStreamGuard,
    StreamingReplyExtractor,
    sanitize_companion_output,
    sanitize_text,
)
from mindweave.modules.companion.domain.tier_policy import (
    ILLEGAL_INTENT_ALLY_PULLBACK,
    PUBLIC_SHAMING_BOUNDARY_GUIDANCE,
    SessionWindowDecision,
    append_late_night_whisper,
    apply_tier_policy,
    default_crisis_card_for,
    derive_stream_supplements,
    evaluate_session_window,
    has_illegal_intent_pullback,
    is_public_shaming_request,
    should_writeback_chat_message,
)
from mindweave.modules.companion.infra.context_builder import (
    BuiltCompanionContext,
    CitationRecordMeta,
    ContextBuilder,
    _make_snippet,
)
from mindweave.modules.companion.infra.repository import (
    CompanionRepository,
    HydratedCitation,
)
from mindweave.modules.memory.domain.ephemeral_retriever import (
    DecryptedMemoryChildSlice,
    DecryptedMemorySlice,
)
from mindweave.modules.memory.domain.living_pages import (
    CirclePage,
    PersonPage,
    SoulPrefs,
    extract_soul_pref_updates_from_feedback,
    is_practical_note_fact_type,
    synthesize_deterministic_person_page,
)
from mindweave.modules.memory.domain.peer_representation import (
    RawEpisodeBullet,
    validate_first_hand_peer_card,
)
from mindweave.modules.memory.infra.forget_provenance import (
    decrypt_circle_page,
    decrypt_person_page_with_fact_rev,
    is_person_facts_stale,
    load_circle_corpus_snapshot_in_session,
    synthesize_current_circle_page_in_ram,
)
from mindweave.modules.memory.infra.repository import (
    decrypt_fact_content,
    decrypt_person_display_name,
    decrypt_person_role_tag,
    decrypt_record_fields,
)
from mindweave.modules.safety.domain.sentinel_taint import (
    ProposedActionCard,
    SentinelTaintTracker,
)
from mindweave.shared.enums import (
    UNASSIGNED_PERSON_SLUG,
    ChatRole,
    FactStatus,
    FactType,
    PersonState,
    RecordReviewState,
    SafetyCategory,
    Tier,
)
from mindweave.shared.scopes import PersonScope, UserScope
from mindweave.workers.ports import (
    TASK_SUMMARIZE_THREAD,
    TASK_WRITEBACK_CHAT_FACTS,
    JobQueuePort,
)

logger = get_logger(__name__)


def format_sse_event(event: str, data: dict[str, Any]) -> str:
    payload = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    return f"event: {event}\ndata: {payload}\n\n"


def _build_sse_done_payload(turn: ChatTurnResponse) -> dict[str, Any]:
    asst = turn.assistant_message
    wb_wire = [w.to_wire_dict() for w in turn.writeback_facts]
    if turn.crisis_card is not None:
        return {
            "messageId": str(turn.message_id),
            "tierSnapshot": turn.tier_snapshot.value,
            "hasUnrecordedGap": False,
            "citedMaterialIds": [],
            "safetyCategory": asst.safety_category.value,
            "safetyLevel": asst.safety_level,
            "crisisCard": turn.crisis_card.model_dump(mode="json", by_alias=True),
            "commentarySteps": [],
            "proposedCards": [],
            "writebackFacts": [],
            "writeback_facts": [],
        }
    resolved_steps = list(turn.commentary_steps or asst.commentary_steps)
    resolved_cards = [
        c.model_dump(mode="json", by_alias=True)
        for c in (turn.proposed_cards or asst.proposed_cards)
    ]
    return {
        "messageId": str(turn.message_id),
        "tierSnapshot": turn.tier_snapshot.value,
        "hasUnrecordedGap": turn.has_unrecorded_gap,
        "citedMaterialIds": [str(mid) for mid in turn.cited_material_ids],
        "safetyCategory": asst.safety_category.value,
        "safetyLevel": asst.safety_level,
        "whisperNote": asst.whisper_note,
        "perspectives": asst.perspectives if turn.tier_snapshot is Tier.GOLD else [],
        "suggestions": asst.suggestions,
        "commentarySteps": resolved_steps,
        "proposedCards": resolved_cards,
        "citations": [c.model_dump(mode="json", by_alias=True) for c in asst.citations],
        "crisisCard": None,
        "writebackFacts": wb_wire,
        "writeback_facts": wb_wire,
    }


@dataclass(slots=True)
class _PreparedChatTurn:
    replayed_turn: ChatTurnResponse | None
    idem_row_id: UUID | None
    context: BuiltCompanionContext | None
    user_msg_dto: ChatMessageDto | None
    thread_id: UUID | None
    prev_message_count: int
    session_decision: SessionWindowDecision | None
    safety_decision: SafetyDecision | None
    completed_crisis_turn: ChatTurnResponse | None = None
    sandbox: AgentMemorySandbox | None = None
    sandbox_record_catalog: dict[UUID, CitationRecordMeta] = field(default_factory=dict)


class CompanionService:
    """Orchestrates Cupid Companion Chat across REST & SSE while preserving all invariants."""

    def __init__(
        self,
        container: AppContainer,
        *,
        model_gateway: ModelGatewayPort | None = None,
        safety_service: SafetyServicePort | None = None,
        job_queue: JobQueuePort | None = None,
    ) -> None:
        self._container = container
        self._explicit_gateway = model_gateway
        self._explicit_safety = safety_service
        self._explicit_queue = job_queue
        self._repo = CompanionRepository(container.cipher)
        self._ctx_builder = ContextBuilder(
            container.cipher,
            default_timezone=container.settings.default_timezone,
        )

    def _resolve_gateway(self) -> ModelGatewayPort:
        if self._explicit_gateway is not None:
            return self._explicit_gateway
        for key in ("model_gateway", "gateway", "ai_gateway"):
            candidate = self._container.extras.get(key)
            if candidate is not None:
                return candidate  # type: ignore[no-any-return]
        raise UpstreamAIError("AI Model Gateway is not configured")

    def _resolve_safety(self) -> SafetyServicePort:
        if self._explicit_safety is not None:
            return self._explicit_safety
        for key in ("safety_service", "safety"):
            candidate = self._container.extras.get(key)
            if candidate is not None:
                return candidate  # type: ignore[no-any-return]
        return BuiltinSafetyFallback()

    def _resolve_job_queue(self) -> JobQueuePort | None:
        if self._explicit_queue is not None:
            return self._explicit_queue
        for key in ("job_queue", "queue"):
            candidate = self._container.extras.get(key)
            if candidate is not None:
                return candidate  # type: ignore[no-any-return]
        return None

    async def _enqueue_job(
        self,
        *,
        scope: PersonScope,
        task_name: str,
        payload: dict[str, Any],
        idempotency_key: str,
    ) -> None:
        queue = self._resolve_job_queue()
        if queue is not None:
            async with self._container.db.system_session() as sys_sess:
                await queue.enqueue(
                    sys_sess,
                    task_name=task_name,
                    payload=payload,
                    user_id=scope.user_id,
                    idempotency_key=idempotency_key,
                )
            return

        now = self._container.clock.now()
        async with self._container.db.system_session() as sys_sess:
            stmt = (
                pg_insert(BackgroundJobRow)
                .values(
                    id=new_id(),
                    user_id=scope.user_id,
                    task_name=task_name,
                    payload_json=payload,
                    idempotency_key=idempotency_key,
                    status="queued",
                    attempts=0,
                    max_attempts=5,
                    run_at=now,
                    created_at=now,
                    updated_at=now,
                )
                .on_conflict_do_nothing(index_elements=["idempotency_key"])
            )
            await sys_sess.execute(stmt)

    async def list_messages(
        self,
        *,
        scope: PersonScope,
        cursor: str | None = None,
        limit: int = 20,
        order: Literal["asc", "desc"] = "asc",
    ) -> ChatMessagePage:
        async with self._container.db.user_session(scope.user_scope) as session:
            dek = await self._container.load_user_dek(session, scope.user_scope)
            hydrated, next_cursor, has_more = await self._repo.list_messages(
                session,
                scope=scope,
                dek=dek,
                cursor=cursor,
                limit=limit,
                order=order,
            )
        return ChatMessagePage(
            items=[ChatMessageDto.from_hydrated(m) for m in hydrated],
            next_cursor=next_cursor,
            has_more=has_more,
        )

    async def list_global_messages(
        self,
        *,
        user_scope: UserScope,
        cursor: str | None = None,
        limit: int = 20,
        order: Literal["asc", "desc"] = "asc",
    ) -> ChatMessagePage:
        from mindweave.core.orm import PersonRow

        async with self._container.db.user_session(user_scope) as session:
            anchor = await session.scalar(
                select(PersonRow)
                .where(
                    PersonRow.user_id == user_scope.user_id,
                    PersonRow.slug == UNASSIGNED_PERSON_SLUG,
                )
                .order_by(PersonRow.created_at.asc(), PersonRow.id.asc())
                .limit(1)
            )
            if anchor is None:
                return ChatMessagePage(items=[], next_cursor=None, has_more=False)
            dek = await self._container.load_user_dek(session, user_scope)
            hydrated, next_cursor, has_more = await self._repo.list_messages(
                session,
                scope=user_scope.person(anchor.id),
                dek=dek,
                cursor=cursor,
                limit=limit,
                order=order,
                is_global=True,
            )
        return ChatMessagePage(
            items=[ChatMessageDto.from_hydrated(m) for m in hydrated],
            next_cursor=next_cursor,
            has_more=has_more,
        )

    async def clear_history(
        self,
        *,
        scope: PersonScope,
        idem_key: str | None = None,
        idem_path: str = "",
    ) -> ClearChatHistoryResponse:
        now = self._container.clock.now()
        async with self._container.db.user_session(scope.user_scope) as session:
            idem_row: IdempotencyKeyRow | None = None
            if idem_key is not None:
                effective_path = idem_path or f"/v1/persons/{scope.person_id}/chat/messages"
                req_hash = hash_request_payload(
                    {"personId": str(scope.person_id), "action": "clear_chat_history"}
                )
                idem_row, hit = await self._container.idempotency.claim_or_replay(
                    session,
                    scope=scope.user_scope,
                    idem_key=idem_key,
                    method="DELETE",
                    path=effective_path,
                    request_hash=req_hash,
                )
                if hit is not None:
                    return ClearChatHistoryResponse.model_validate(hit.response_body)

            deleted = await self._repo.clear_history(session, scope=scope, now=now)
            resp = ClearChatHistoryResponse(person_id=scope.person_id, deleted_count=deleted)
            if idem_row is not None:
                await self._container.idempotency.complete(
                    session,
                    idem_row,
                    status_code=200,
                    response_body=resp.model_dump(mode="json", by_alias=True),
                )
            return resp

    async def clear_global_history(
        self,
        *,
        user_scope: UserScope,
        idem_key: str | None = None,
        idem_path: str = "",
    ) -> ClearChatHistoryResponse:
        now = self._container.clock.now()
        async with self._container.db.user_session(user_scope) as session:
            idem_row: IdempotencyKeyRow | None = None
            if idem_key is not None:
                effective_path = idem_path or "/v1/companion/global/chat/messages"
                req_hash = hash_request_payload(
                    {"scope": "global", "action": "clear_global_chat_history"}
                )
                idem_row, hit = await self._container.idempotency.claim_or_replay(
                    session,
                    scope=user_scope,
                    idem_key=idem_key,
                    method="DELETE",
                    path=effective_path,
                    request_hash=req_hash,
                )
                if hit is not None:
                    return ClearChatHistoryResponse.model_validate(hit.response_body)

            dek = await self._container.load_user_dek(session, user_scope)
            anchor = await self._repo.get_or_create_global_anchor_person(
                session, user_scope, dek=dek, now=now
            )
            g_scope = user_scope.person(anchor.id)
            deleted = await self._repo.clear_history(
                session, scope=g_scope, now=now, allow_global_anchor=True
            )
            resp = ClearChatHistoryResponse(person_id=anchor.id, deleted_count=deleted)
            if idem_row is not None:
                await self._container.idempotency.complete(
                    session,
                    idem_row,
                    status_code=200,
                    response_body=resp.model_dump(mode="json", by_alias=True),
                )
            return resp

    def _hydrate_citations(
        self,
        citations: Sequence[VerifiedCitation],
        catalog: dict[UUID, CitationRecordMeta],
    ) -> list[HydratedCitation]:
        hydrated: list[HydratedCitation] = []
        for cit in citations:
            meta = catalog.get(cit.record_id)
            if meta is None:
                continue
            hydrated.append(
                HydratedCitation(
                    index=cit.index,
                    material_id=cit.record_id,
                    title=meta.title,
                    snippet=meta.snippet,
                    happened_on=meta.happened_on,
                    person_id=meta.person_id,
                    person_name=meta.person_name,
                )
            )
        return hydrated

    async def _prepare_turn(
        self,
        *,
        scope: PersonScope | None = None,
        user_scope: UserScope | None = None,
        is_global: bool = False,
        message: str,
        referenced_material_ids: Sequence[UUID],
        client_message_id: str | None,
        idem_key: str | None,
        idem_path: str,
    ) -> _PreparedChatTurn:
        cleaned_msg = message.strip()
        if not cleaned_msg:
            raise ValidationFailedError("Chat message must not be blank")

        resolved_user_scope = (
            user_scope
            if user_scope is not None
            else (scope.user_scope if scope is not None else None)
        )
        assert resolved_user_scope is not None
        safety_svc = self._resolve_safety()

        async with self._container.db.user_session(resolved_user_scope) as session:
            # 1. Idempotency claim or replay (Invariant I11)
            idem_row: IdempotencyKeyRow | None = None
            if idem_key is not None:
                scope_hash_key = (
                    "global" if is_global else str(scope.person_id if scope is not None else "")
                )
                req_hash = hash_request_payload(
                    {
                        "personId": scope_hash_key,
                        "message": cleaned_msg,
                        "referencedMaterialIds": [str(m) for m in referenced_material_ids],
                        "clientMessageId": client_message_id,
                    }
                )
                idem_row, hit = await self._container.idempotency.claim_or_replay(
                    session,
                    scope=resolved_user_scope,
                    idem_key=idem_key,
                    method="POST",
                    path=idem_path,
                    request_hash=req_hash,
                )
                if hit is not None:
                    replayed = ChatTurnResponse.model_validate(hit.response_body)
                    return _PreparedChatTurn(
                        replayed_turn=replayed,
                        idem_row_id=None,
                        context=None,
                        user_msg_dto=None,
                        thread_id=None,
                        prev_message_count=0,
                        session_decision=None,
                        safety_decision=None,
                    )

            from mindweave.core.dependencies import has_ai_processing_consent
            from mindweave.core.errors import ForbiddenError

            if not await has_ai_processing_consent(session, resolved_user_scope):
                raise ForbiddenError(
                    "AI processing consent is required before using Cupid companion chat. "
                    "Enable AI processing via PUT /v1/me/ai-consent.",
                    error_code="ai_consent_required",
                )

            dek = await self._container.load_user_dek(session, resolved_user_scope)
            now = self._container.clock.now()
            if is_global:
                anchor = await self._repo.get_or_create_global_anchor_person(
                    session, resolved_user_scope, dek=dek, now=now
                )
                effective_scope = resolved_user_scope.person(anchor.id)
            else:
                assert scope is not None
                effective_scope = scope

            norm_client_msg_id = (
                client_message_id.strip()
                if client_message_id and client_message_id.strip()
                else None
            )
            reused_user_row: ChatMessageRow | None = None
            if norm_client_msg_id is not None:
                latest_msg = await session.scalar(
                    select(ChatMessageRow)
                    .where(
                        ChatMessageRow.user_id == effective_scope.user_id,
                        ChatMessageRow.person_id == effective_scope.person_id,
                    )
                    .order_by(ChatMessageRow.created_at.desc(), ChatMessageRow.id.desc())
                    .limit(1)
                )
                if (
                    latest_msg is not None
                    and latest_msg.role == ChatRole.USER.value
                    and latest_msg.client_message_id == norm_client_msg_id
                ):
                    reused_user_row = latest_msg

            # 2. Evaluate independent Safety channel FIRST (Invariant I5) before mutating SoulPrefs
            safety_decision = await safety_svc.evaluate(
                scope=effective_scope.user_scope,
                text=cleaned_msg,
                session=session,
            )

            # 3. Update SoulPrefs ONLY on NORMAL turns so explicit style feedback applies on this turn
            if safety_decision.category is SafetyCategory.NORMAL:
                await self._maybe_update_soul_prefs_in_session(
                    session,
                    user_scope=resolved_user_scope,
                    dek=dek,
                    user_message=cleaned_msg,
                    tz_name=getattr(self._container.settings, "default_timezone", "Asia/Shanghai"),
                    now=now,
                )

            # 4. Build person-isolated OR global cross-friend context
            if is_global:
                explicit_silver_query = bool(
                    re.search(
                        r"(?:欠我|欠款|借款|借钱|退租|水电差额|维权|取证|留痕|证据|银箭)",
                        cleaned_msg,
                    )
                )
                context = await self._ctx_builder.build_global(
                    session,
                    user_scope=resolved_user_scope,
                    global_anchor_id=effective_scope.person_id,
                    dek=dek,
                    user_message=cleaned_msg,
                    referenced_material_ids=referenced_material_ids,
                    exclude_message_id=reused_user_row.id if reused_user_row is not None else None,
                    include_silver=explicit_silver_query,
                )
            else:
                context = await self._ctx_builder.build(
                    session,
                    scope=effective_scope,
                    dek=dek,
                    user_message=cleaned_msg,
                    referenced_material_ids=referenced_material_ids,
                    exclude_message_id=reused_user_row.id if reused_user_row is not None else None,
                )

            # 5. Enforce daily chat quota BEFORE saving new user message (skip if reusing unanswered row)
            if reused_user_row is None:
                await self._container.quotas.check_chat_quota(
                    session,
                    effective_scope.user_scope,
                    tz_name=context.timezone,
                )

            # 6. Update continuous session window & late-night care check on ChatThreadRow
            thread = await self._repo.get_or_create_thread_for_update(
                session,
                effective_scope,
                now=now,
                allow_global_anchor=is_global,
            )
            prev_msg_count = (
                max(0, thread.message_count - 1)
                if reused_user_row is not None
                else thread.message_count
            )
            local_now = to_user_local(now, context.timezone)
            session_decision = evaluate_session_window(
                previous_session_started_at=thread.session_started_at,
                previous_last_message_at=thread.last_user_message_at,
                now_utc=now,
                local_hour=local_now.hour,
                tier=context.tier,
                late_night_care_enabled=context.late_night_care_enabled,
                late_night_start_hour=self._container.settings.late_night_start_hour,
                late_night_end_hour=self._container.settings.late_night_end_hour,
                late_night_continuous_minutes=self._container.settings.late_night_continuous_minutes,
            )
            thread.session_started_at = session_decision.session_started_at
            thread.last_user_message_at = session_decision.last_user_message_at
            thread.message_count = prev_msg_count + 1
            thread.updated_at = now

            # 7. Persist user ChatMessageRow encrypted with DEK + AAD (or reuse trailing unanswered row)
            if reused_user_row is not None:
                user_msg_row = reused_user_row
                user_msg_row.safety_category = safety_decision.category.value
                user_msg_row.referenced_record_ids = list(dict.fromkeys(referenced_material_ids))
                await session.flush()
            else:
                user_msg_row = await self._repo.insert_message(
                    session,
                    scope=effective_scope,
                    dek=dek,
                    thread_id=thread.id,
                    role=ChatRole.USER,
                    content=cleaned_msg,
                    tier_snapshot=context.tier,
                    now=now,
                    referenced_record_ids=list(dict.fromkeys(referenced_material_ids)),
                    safety_category=safety_decision.category,
                    client_message_id=norm_client_msg_id,
                )
            user_hydrated = self._repo.decrypt_message_row(
                user_msg_row, scope=effective_scope, dek=dek, citations=[]
            )
            user_msg_dto = ChatMessageDto.from_hydrated(user_hydrated)

            # 7. If crisis / violence_victim: persist fixed audited crisis response immediately (NO LLM call!)
            is_crisis = safety_decision.block_normal_reply or safety_decision.category in (
                SafetyCategory.CRISIS,
                SafetyCategory.VIOLENCE_VICTIM,
            )
            if is_crisis:
                card_payload = safety_decision.crisis_card or default_crisis_card_for(
                    safety_decision.category
                )
                asst_now = self._container.clock.now()
                assistant_row = await self._repo.insert_message(
                    session,
                    scope=effective_scope,
                    dek=dek,
                    thread_id=thread.id,
                    role=ChatRole.ASSISTANT,
                    content=card_payload.care_message,
                    tier_snapshot=context.tier,
                    now=asst_now,
                    safety_category=safety_decision.category,
                    has_unrecorded_gap=False,
                    prompt_version="sop_crisis_v0.2",
                )
                thread.message_count = prev_msg_count + 2
                thread.updated_at = asst_now

                # Zero-PII safety telemetry (PRD §8 `crisis_flow_entered`)
                session.add(
                    TelemetryEventRow(
                        id=new_id(),
                        user_id=effective_scope.user_id,
                        event_name="crisis_flow_entered",
                        metadata_json={
                            "triggerCategory": safety_decision.category.value,
                            "triggerSource": safety_decision.trigger_source,
                        },
                        occurred_at=asst_now,
                        created_at=asst_now,
                    )
                )
                await session.flush()

                asst_hydrated = self._repo.decrypt_message_row(
                    assistant_row, scope=effective_scope, dek=dek, citations=[]
                )
                crisis_dto = CrisisCardDto.from_payload(card_payload)
                asst_dto = ChatMessageDto.from_hydrated(asst_hydrated).model_copy(
                    update={"crisis_card": crisis_dto}
                )
                crisis_turn = ChatTurnResponse(
                    message_id=asst_dto.id,
                    user_message=user_msg_dto,
                    assistant_message=asst_dto,
                    tier_snapshot=context.tier,
                    has_unrecorded_gap=False,
                    cited_material_ids=[],
                    crisis_card=crisis_dto,
                )
                if idem_row is not None:
                    await self._container.idempotency.complete(
                        session,
                        idem_row,
                        status_code=200,
                        response_body=crisis_turn.to_idempotency_payload(),
                    )
                return _PreparedChatTurn(
                    replayed_turn=None,
                    idem_row_id=None,
                    context=context,
                    user_msg_dto=user_msg_dto,
                    thread_id=thread.id,
                    prev_message_count=prev_msg_count,
                    session_decision=session_decision,
                    safety_decision=safety_decision,
                    completed_crisis_turn=crisis_turn,
                )

            # Propagate safety_override (e.g. ILLEGAL_INTENT / THIRD_PARTY_ATTACK) into CompanionChatInput
            if safety_decision.category is not SafetyCategory.NORMAL:
                updated_input = context.chat_input.model_copy(
                    update={"safety_override": safety_decision.category}
                )
                context = replace(context, chat_input=updated_input)

            sandbox, sandbox_catalog = await self._build_turn_agent_sandbox(
                session,
                resolved_user_scope=resolved_user_scope,
                effective_scope=effective_scope,
                dek=dek,
                context=context,
                cleaned_msg=cleaned_msg,
                is_global=is_global,
                now=now,
            )

            return _PreparedChatTurn(
                replayed_turn=None,
                idem_row_id=idem_row.id if idem_row is not None else None,
                context=context,
                user_msg_dto=user_msg_dto,
                thread_id=thread.id,
                prev_message_count=prev_msg_count,
                session_decision=session_decision,
                safety_decision=safety_decision,
                sandbox=sandbox,
                sandbox_record_catalog=sandbox_catalog,
            )

    async def _maybe_update_soul_prefs_in_session(
        self,
        session: AsyncSession,
        *,
        user_scope: UserScope,
        dek: bytes,
        user_message: str,
        tz_name: str,
        now: datetime,
    ) -> None:
        """Persist bounded explicit user style feedback into `user_preferences.cupid_soul_prefs_enc`."""
        pref_row = await session.get(UserPreferenceRow, user_scope.user_id)
        current_prefs = SoulPrefs()
        if pref_row is not None and pref_row.cupid_soul_prefs_enc is not None:
            raw_prefs = self._container.cipher.decrypt_json(
                dek,
                pref_row.cupid_soul_prefs_enc,
                user_id=user_scope.user_id,
                table="user_preferences",
                column="cupid_soul_prefs_enc",
                row_id=user_scope.user_id,
            )
            if isinstance(raw_prefs, Mapping):
                try:
                    current_prefs = SoulPrefs.model_validate(dict(raw_prefs))
                except Exception:
                    current_prefs = SoulPrefs()

        updated_prefs = extract_soul_pref_updates_from_feedback(user_message, current_prefs)
        if updated_prefs is None:
            return

        enc_bytes = self._container.cipher.encrypt_json(
            dek,
            updated_prefs.model_dump(mode="json"),
            user_id=user_scope.user_id,
            table="user_preferences",
            column="cupid_soul_prefs_enc",
            row_id=user_scope.user_id,
        )
        if pref_row is None:
            session.add(
                UserPreferenceRow(
                    user_id=user_scope.user_id,
                    cupid_soul_prefs_enc=enc_bytes,
                    timezone=tz_name,
                    version=1,
                    updated_at=now,
                )
            )
        else:
            pref_row.cupid_soul_prefs_enc = enc_bytes
            pref_row.version += 1
            pref_row.updated_at = now
        await session.flush()

    async def _build_turn_agent_sandbox(
        self,
        session: AsyncSession,
        *,
        resolved_user_scope: UserScope,
        effective_scope: PersonScope,
        dek: bytes,
        context: BuiltCompanionContext,
        cleaned_msg: str,
        is_global: bool,
        now: datetime,
    ) -> tuple[AgentMemorySandbox, dict[UUID, CitationRecordMeta]]:
        """Build per-turn in-RAM `AgentMemorySandbox` & citation catalog inside the short pre-LLM session."""
        if is_global:
            person_rows = list(
                (
                    await session.scalars(
                        select(PersonRow)
                        .where(
                            PersonRow.user_id == resolved_user_scope.user_id,
                            PersonRow.deleted_at.is_(None),
                            PersonRow.state != PersonState.ARCHIVED.value,
                            PersonRow.slug.is_distinct_from(UNASSIGNED_PERSON_SLUG),
                        )
                        .order_by(PersonRow.rank.asc(), PersonRow.id.asc())
                    )
                ).all()
            )
        else:
            single_person = await session.scalar(
                select(PersonRow).where(
                    PersonRow.user_id == effective_scope.user_id,
                    PersonRow.id == effective_scope.person_id,
                )
            )
            person_rows = [single_person] if single_person is not None else []

        person_tiers: dict[str, Tier] = {}
        person_names: dict[UUID, str] = {}
        person_roles: dict[UUID, str] = {}
        alias_str_map: dict[str, tuple[str, str]] = {}

        for prow in person_rows:
            pid_str = str(prow.id)
            ptier = Tier.from_any(prow.tier)
            pname = decrypt_person_display_name(self._container.cipher, dek, prow).strip() or "好友"
            prole = decrypt_person_role_tag(self._container.cipher, dek, prow).strip()
            person_tiers[pid_str] = ptier
            person_names[prow.id] = pname
            person_roles[prow.id] = prole
            alias_str_map[pname.lower()] = (pid_str, pname)

        for alias_key, (apid, apname) in context.global_person_aliases.items():
            alias_str_map.setdefault(alias_key.lower(), (str(apid), apname))

        target_pids = [p.id for p in person_rows]
        sandbox_records: dict[str, SandboxRecordEntry] = {}
        sandbox_slices: list[DecryptedMemorySlice] = []
        sandbox_catalog: dict[UUID, CitationRecordMeta] = dict(context.record_catalog)
        episodes_by_pid: dict[UUID, list[RawEpisodeBullet]] = {}
        practical_notes_by_pid: dict[UUID, list[str]] = {}
        latest_rec_ts_by_pid: dict[UUID, datetime] = {}
        latest_fact_ts_by_pid: dict[UUID, datetime] = {}
        fact_rev_sig_by_pid: dict[UUID, int] = {}

        if target_pids:
            alias_rows = (
                await session.scalars(
                    select(PersonAliasRow).where(
                        PersonAliasRow.user_id == resolved_user_scope.user_id,
                        PersonAliasRow.person_id.in_(target_pids),
                    )
                )
            ).all()
            for arow in alias_rows:
                atext = self._container.cipher.decrypt_str(
                    dek,
                    arow.alias_enc,
                    user_id=resolved_user_scope.user_id,
                    table="person_aliases",
                    column="alias_enc",
                    row_id=arow.id,
                ).strip()
                pname = person_names.get(arow.person_id, "好友")
                if atext:
                    alias_str_map.setdefault(atext.lower(), (str(arow.person_id), pname))

            has_any_fact = exists(
                select(FactRow.id).where(
                    FactRow.user_id == resolved_user_scope.user_id,
                    FactRow.record_id == RecordRow.id,
                )
            )
            has_active_confirmed_fact = exists(
                select(FactRow.id).where(
                    FactRow.user_id == resolved_user_scope.user_id,
                    FactRow.record_id == RecordRow.id,
                    FactRow.status == FactStatus.CONFIRMED.value,
                    FactRow.invalid_at.is_(None),
                )
            )
            rec_rows = list(
                (
                    await session.scalars(
                        select(RecordRow)
                        .where(
                            RecordRow.user_id == resolved_user_scope.user_id,
                            RecordRow.person_id.in_(target_pids),
                            RecordRow.deleted_at.is_(None),
                            RecordRow.review_state != RecordReviewState.HELD.value,
                            or_(~has_any_fact, has_active_confirmed_fact),
                        )
                        .order_by(
                            RecordRow.happened_on.desc().nulls_last(),
                            RecordRow.created_at.desc(),
                            RecordRow.id.desc(),
                        )
                    )
                ).all()
            )

            fact_rows = list(
                (
                    await session.scalars(
                        select(FactRow)
                        .outerjoin(
                            RecordRow,
                            and_(
                                FactRow.record_id == RecordRow.id,
                                RecordRow.user_id == resolved_user_scope.user_id,
                            ),
                        )
                        .where(
                            FactRow.user_id == resolved_user_scope.user_id,
                            FactRow.person_id.in_(target_pids),
                            FactRow.status == FactStatus.CONFIRMED.value,
                            FactRow.invalid_at.is_(None),
                            or_(
                                FactRow.record_id.is_(None),
                                and_(
                                    RecordRow.id.is_not(None),
                                    RecordRow.deleted_at.is_(None),
                                    RecordRow.review_state != RecordReviewState.HELD.value,
                                ),
                            ),
                        )
                        .order_by(FactRow.created_at.desc(), FactRow.id.desc())
                    )
                ).all()
            )

            any_fact_ts_rows = (
                await session.execute(
                    select(
                        FactRow.person_id,
                        func.max(func.coalesce(FactRow.updated_at, FactRow.created_at)),
                        func.count(FactRow.id),
                        func.coalesce(func.sum(FactRow.version), 0),
                    )
                    .where(
                        FactRow.user_id == resolved_user_scope.user_id,
                        FactRow.person_id.in_(target_pids),
                    )
                    .group_by(FactRow.person_id)
                )
            ).all()
            for f_pid, max_f_ts, f_cnt, f_ver_sum in any_fact_ts_rows:
                if f_pid is not None:
                    if max_f_ts is not None:
                        latest_fact_ts_by_pid[f_pid] = max_f_ts
                    fact_rev_sig_by_pid[f_pid] = int(f_cnt or 0) * 1_000_000 + int(f_ver_sum or 0)

            linked_facts_by_rec: dict[UUID, list[tuple[FactRow, str]]] = {}
            for frow in fact_rows:
                if frow.person_id is None:
                    continue
                f_content = decrypt_fact_content(self._container.cipher, dek, frow).strip()
                if not f_content:
                    continue
                if frow.record_id is not None:
                    linked_facts_by_rec.setdefault(frow.record_id, []).append((frow, f_content))
                ftype = FactType(frow.type)
                if is_practical_note_fact_type(ftype):
                    note_txt = (
                        f"{f_content}（{frow.trigger_date.isoformat()}）"
                        if frow.trigger_date is not None
                        and frow.trigger_date.isoformat() not in f_content
                        else f_content
                    )
                    practical_notes_by_pid.setdefault(frow.person_id, []).append(note_txt)

            for rec in rec_rows:
                r_ts = rec.updated_at or rec.created_at
                prev_r_ts = latest_rec_ts_by_pid.get(rec.person_id)
                if r_ts is not None and (prev_r_ts is None or r_ts > prev_r_ts):
                    latest_rec_ts_by_pid[rec.person_id] = r_ts
                raw_title, raw_body, raw_snip = decrypt_record_fields(
                    self._container.cipher, dek, rec
                )
                has_card_transcript = False
                if rec.card_meta_enc is not None:
                    dec_meta = self._container.cipher.decrypt_json(
                        dek,
                        rec.card_meta_enc,
                        user_id=resolved_user_scope.user_id,
                        table="records",
                        column="card_meta_enc",
                        row_id=rec.id,
                    )
                    if isinstance(dec_meta, Mapping):
                        msgs = dec_meta.get("messages")
                        ocr_txt = dec_meta.get("ocrText")
                        if msgs or ocr_txt:
                            has_card_transcript = True
                        if isinstance(msgs, list):
                            bubble_lines = [
                                str(m.get("text") or "").strip()
                                for m in msgs[:12]
                                if isinstance(m, Mapping) and str(m.get("text") or "").strip()
                            ]
                            if bubble_lines:
                                joined_bubbles = " / ".join(bubble_lines)
                                if joined_bubbles not in raw_body:
                                    raw_body = f"{raw_body} {joined_bubbles}".strip()

                clean_title = sanitize_text(raw_title, allow_empty=True).cleaned_text
                clean_body = sanitize_text(raw_body, allow_empty=True).cleaned_text
                clean_snip = sanitize_text(
                    raw_snip, allow_empty=True
                ).cleaned_text or _make_snippet(clean_body)
                pname = person_names.get(rec.person_id, "好友")
                ptier = person_tiers.get(str(rec.person_id), context.tier)
                happened_str = rec.happened_on.isoformat() if rec.happened_on is not None else None

                rec_facts = linked_facts_by_rec.get(rec.id, [])
                fact_speakers = [f.source_speaker for f, _c in rec_facts if f.source_speaker]
                has_untrusted = (
                    rec.kind in ("chat", "voice")
                    or "[LEFT_BUBBLE/" in raw_body
                    or "[GROUP_BUBBLE/" in raw_body
                    or has_card_transcript
                    or any(spk not in ("user_self", "narrator") for spk in fact_speakers)
                )
                resolved_speaker = (
                    fact_speakers[0]
                    if fact_speakers
                    else ("peer_quoted" if has_untrusted else "user_self")
                )
                rec_id_str = str(rec.id)
                pid_str = str(rec.person_id)

                entry = SandboxRecordEntry(
                    record_id=rec_id_str,
                    person_id=pid_str,
                    person_name=pname,
                    tier=ptier,
                    kind=rec.kind,
                    title=clean_title or "历史素材",
                    body=clean_body,
                    snippet=clean_snip,
                    happened_on=happened_str,
                    source_speaker=resolved_speaker,
                    has_untrusted_quote=has_untrusted,
                    linked_facts=tuple(fc for _f, fc in rec_facts),
                )
                sandbox_records[rec_id_str] = entry

                children: list[DecryptedMemoryChildSlice] = []
                if clean_body:
                    children.append(
                        DecryptedMemoryChildSlice(
                            child_id=f"{rec_id_str}__body",
                            text=f"{clean_title} {clean_body}".strip(),
                            weight=1.0,
                        )
                    )
                is_taboo_rec = False
                for idx, (frow, fc) in enumerate(rec_facts):
                    if frow.type == FactType.TABOO.value:
                        is_taboo_rec = True
                    children.append(
                        DecryptedMemoryChildSlice(
                            child_id=f"{rec_id_str}__fact_{idx}",
                            text=fc,
                            weight=1.15,
                        )
                    )
                sandbox_slices.append(
                    DecryptedMemorySlice(
                        record_id=rec_id_str,
                        person_id=pid_str,
                        person_name=pname,
                        text=f"{pname} {happened_str or ''} {clean_title} {clean_body}".strip(),
                        children=tuple(children),
                        is_taboo_or_allergy=is_taboo_rec,
                    )
                )

                ep_summary = (
                    f"{clean_title}：{clean_body}"
                    if clean_title and clean_body and clean_title not in clean_body
                    else (clean_body or clean_title)
                )[:140].strip()
                if ep_summary:
                    episodes_by_pid.setdefault(rec.person_id, []).append(
                        RawEpisodeBullet(
                            record_id=rec_id_str,
                            happened_on=happened_str or "",
                            kind=rec.kind,
                            summary=ep_summary,
                        )
                    )

                if rec.id not in sandbox_catalog:
                    base_title = clean_title or ("记录" if is_global else "历史素材")
                    cat_title = (
                        base_title
                        if (not is_global or base_title.startswith(f"{pname} ·"))
                        else f"{pname} · {base_title}"
                    )
                    sandbox_catalog[rec.id] = CitationRecordMeta(
                        record_id=rec.id,
                        kind=rec.kind,
                        title=cat_title,
                        snippet=clean_snip,
                        happened_on=happened_str,
                        person_id=rec.person_id,
                        person_name=pname,
                    )

        person_pages_map: dict[str, PersonPage] = {}
        for prow in person_rows:
            pid_str = str(prow.id)
            existing_page, saved_fact_rev_sig = decrypt_person_page_with_fact_rev(
                self._container.cipher, dek, prow
            )
            eps = episodes_by_pid.get(prow.id, [])
            surviving_rec_ids = {str(ep.record_id) for ep in eps}
            pruned_peer_card = None
            if existing_page is not None and existing_page.peer_card is not None:
                try:
                    pruned_peer_card = validate_first_hand_peer_card(
                        existing_page.peer_card,
                        allowed_person_record_ids=surviving_rec_ids,
                    )
                except Exception:
                    pruned_peer_card = None
            latest_f_ts = latest_fact_ts_by_pid.get(prow.id)
            latest_r_ts = latest_rec_ts_by_pid.get(prow.id)
            current_fact_rev_sig = fact_rev_sig_by_pid.get(prow.id, 0)
            facts_stale = is_person_facts_stale(
                existing_page=existing_page,
                saved_fact_rev_sig=saved_fact_rev_sig,
                latest_any_fact_ts=latest_f_ts,
                current_fact_rev_sig=current_fact_rev_sig,
            )
            effective_notes: Sequence[str] = (
                existing_page.practical_notes
                if (existing_page is not None and not facts_stale)
                else practical_notes_by_pid.get(prow.id, [])
            )
            candidate_page = synthesize_deterministic_person_page(
                person_id=pid_str,
                person_name=person_names.get(prow.id, "好友"),
                role_tag=person_roles.get(prow.id, ""),
                tier=person_tiers.get(pid_str, context.tier),
                episodes=eps,
                practical_notes=effective_notes,
                peer_card=pruned_peer_card,
                existing_page=existing_page,
                latest_cursor_seq=(
                    existing_page.source_cursor_seq
                    if existing_page is not None
                    else max(1, len(eps))
                ),
                now=now,
            )
            if (
                existing_page is None
                or candidate_page.shared_milestones != existing_page.shared_milestones
                or candidate_page.peer_card != existing_page.peer_card
                or (facts_stale and candidate_page.practical_notes != existing_page.practical_notes)
                or (latest_r_ts is not None and latest_r_ts > existing_page.updated_at)
            ):
                person_pages_map[pid_str] = candidate_page
            else:
                person_pages_map[pid_str] = existing_page

        circle_pages_map: dict[str, CirclePage] = {}
        circle_rows = list(
            (
                await session.scalars(
                    select(SocialCircleRow).where(
                        SocialCircleRow.user_id == resolved_user_scope.user_id,
                        SocialCircleRow.deleted_at.is_(None),
                    )
                )
            ).all()
        )
        in_scope_circles = [
            crow
            for crow in circle_rows
            if is_global or effective_scope.person_id in (crow.member_person_ids or [])
        ]
        if in_scope_circles:
            circle_corpus = await load_circle_corpus_snapshot_in_session(
                session,
                cipher=self._container.cipher,
                dek=dek,
                scope=resolved_user_scope,
            )
            for crow in in_scope_circles:
                existing_cpage = decrypt_circle_page(self._container.cipher, dek, crow)
                cand_cpage, c_stale = synthesize_current_circle_page_in_ram(
                    cipher=self._container.cipher,
                    dek=dek,
                    circle_row=crow,
                    existing_page=existing_cpage,
                    corpus=circle_corpus,
                    now=now,
                )
                final_cpage = cand_cpage if (existing_cpage is None or c_stale) else existing_cpage
                circle_pages_map[final_cpage.circle_id] = final_cpage

        mode_lit: Literal["person", "global"] = "global" if is_global else "person"
        scoped_pid_str = None if is_global else str(effective_scope.person_id)
        sentinel = SentinelTaintTracker(
            mode=mode_lit,
            scoped_person_id=scoped_pid_str,
            scoped_tier=context.tier,
            raw_user_message=cleaned_msg,
            person_tiers=person_tiers,
        )
        if is_global and context.contains_silver_context:
            sentinel.record_data_read(
                tier=Tier.SILVER,
                has_untrusted_transcript_quote=False,
            )
        sandbox = AgentMemorySandbox(
            mode=mode_lit,
            scoped_person_id=scoped_pid_str,
            records=sandbox_records,
            slices=sandbox_slices,
            person_pages=person_pages_map,
            circle_pages=circle_pages_map,
            person_aliases=alias_str_map,
            sentinel=sentinel,
            max_rounds=3,
            person_tiers=person_tiers,
        )
        return sandbox, sandbox_catalog

    @staticmethod
    def _mint_turn_card_dto(
        card: ProposedActionCard,
        minted_ids: dict[str, str],
        *,
        message_id: UUID | None = None,
    ) -> ProposedActionCardDto:
        raw_cid = card.card_id.strip()
        if raw_cid.startswith("card-") and len(raw_cid) < 20:
            stable_cid = minted_ids.setdefault(raw_cid, f"card-{new_id()}")
        else:
            stable_cid = minted_ids.setdefault(raw_cid, raw_cid or f"card-{new_id()}")
        return ProposedActionCardDto.from_domain(
            card,
            card_id_override=stable_cid,
            message_id=message_id,
        )

    def _should_execute_inline_writeback(self) -> bool:
        """Run writeback synchronously in API turns unless a custom test RecordingJobQueue is injected."""
        queue = self._resolve_job_queue()
        return (queue is None) or (type(queue).__name__ == "PostgresJobQueue")

    async def _execute_inline_writeback(
        self,
        *,
        ctx: BuiltCompanionContext,
        raw_message: str,
        user_msg_id: UUID,
    ) -> list[WritebackFactItemDto]:
        """Synchronously extract & persist chat writeback facts and return UI receipt items (`UX-P0-09`)."""
        try:
            gateway = self._resolve_gateway()
        except Exception:
            return []

        if not ctx.is_global:
            try:
                wb_res = await writeback_facts_from_chat_message(
                    self._container,
                    scope=ctx.scope,
                    message_id=user_msg_id,
                    model_gateway=gateway,
                )
            except Exception as exc:
                logger.warning("companion.writeback.inline_failed", error=str(exc))
                return []

            all_fact_ids = [*wb_res.confirmed_fact_ids, *wb_res.pending_fact_ids]
            items: list[WritebackFactItemDto] = []
            async with self._container.db.user_session(ctx.scope.user_scope) as session:
                dek = await self._container.load_user_dek(session, ctx.scope.user_scope)
                if all_fact_ids:
                    frows = list(
                        (
                            await session.scalars(
                                select(FactRow).where(
                                    FactRow.user_id == ctx.scope.user_id,
                                    FactRow.id.in_(all_fact_ids),
                                )
                            )
                        ).all()
                    )
                    by_fid = {f.id: f for f in frows}
                    for fid in all_fact_ids:
                        frow = by_fid.get(fid)
                        if frow is None or frow.person_id is None:
                            continue
                        f_text = self._container.cipher.decrypt_str(
                            dek,
                            frow.content_enc,
                            user_id=ctx.scope.user_id,
                            table="facts",
                            column="content_enc",
                            row_id=frow.id,
                        )
                        clean_f = sanitize_text(f_text, allow_empty=True).cleaned_text
                        if clean_f:
                            items.append(
                                WritebackFactItemDto(
                                    id=frow.id,
                                    person_id=frow.person_id,
                                    person_name=ctx.person_name,
                                    content=clean_f,
                                    kind=frow.type,
                                    status=frow.status,
                                )
                            )
                elif wb_res.record_ids:
                    rrows = list(
                        (
                            await session.scalars(
                                select(RecordRow).where(
                                    RecordRow.user_id == ctx.scope.user_id,
                                    RecordRow.id.in_(wb_res.record_ids),
                                )
                            )
                        ).all()
                    )
                    for rrow in rrows:
                        r_body = self._container.cipher.decrypt_str(
                            dek,
                            rrow.body_enc,
                            user_id=ctx.scope.user_id,
                            table="records",
                            column="body_enc",
                            row_id=rrow.id,
                        )
                        clean_b = sanitize_text(r_body, allow_empty=True).cleaned_text
                        if clean_b:
                            items.append(
                                WritebackFactItemDto(
                                    id=rrow.id,
                                    person_id=rrow.person_id,
                                    person_name=ctx.person_name,
                                    content=clean_b[:120],
                                    kind="note",
                                    status="confirmed",
                                )
                            )
            return items

        # Global Cupid mode: if a single known friend is explicitly named in `raw_message`,
        # write back via MemoryService.create_fact / extract_record onto that friend!
        if not ctx.global_person_aliases:
            return []
        lowered = raw_message.lower()
        matched_target: tuple[UUID, str] | None = None
        for alias_norm, (pid, pname) in sorted(
            ctx.global_person_aliases.items(),
            key=lambda kv: len(kv[0]),
            reverse=True,
        ):
            if len(alias_norm) >= 1 and alias_norm in lowered:
                matched_target = (pid, pname)
                break
        if matched_target is None:
            return []

        target_pid, target_pname = matched_target
        target_tier = ctx.global_person_tiers.get(target_pid, Tier.GOLD)
        from mindweave.ai.schemas.contracts import ExtractRecordInput, KnownPersonRef
        from mindweave.modules.memory.application.dto import FactCreateRequest
        from mindweave.modules.memory.application.service import MemoryService
        from mindweave.shared.enums import FactType, Polarity
        from mindweave.shared.pii import mask_hard_pii

        try:
            local_today = to_user_local(self._container.clock.now(), ctx.timezone).date()
            ext_out, _pv, _mp = await gateway.extract_record(
                scope=ctx.scope.user_scope,
                payload=ExtractRecordInput(
                    text=mask_hard_pii(raw_message).masked_text,
                    current_date=local_today.isoformat(),
                    route_mode="current",
                    scoped_person_id=target_pid,
                    scoped_person_tier=target_tier,
                    input_source="chat",
                    known_persons=[
                        KnownPersonRef(
                            person_id=target_pid,
                            display_name=mask_hard_pii(target_pname).masked_text,
                            tier=target_tier,
                        )
                    ],
                ),
                session=None,
            )
            from mindweave.modules.companion.domain.tier_policy import (
                is_interrogative_writeback_text,
            )

            mem_svc = MemoryService(self._container)
            global_items: list[WritebackFactItemDto] = []
            for idx, ef in enumerate(ext_out.facts[:3]):
                clean_c = sanitize_text(ef.content, allow_empty=True).cleaned_text
                if not clean_c or is_interrogative_writeback_text(clean_c):
                    continue
                created_fact, _hit = await mem_svc.create_fact(
                    scope=ctx.scope.user_scope,
                    person_id=target_pid,
                    req=FactCreateRequest(
                        type=FactType(ef.fact_type),
                        polarity=Polarity(ef.polarity),
                        content=clean_c,
                    ),
                    idem_key=f"global-chat-wb:{user_msg_id}:{idx}",
                    route_path=f"/v1/persons/{target_pid}/facts",
                )
                if created_fact is not None:
                    global_items.append(
                        WritebackFactItemDto(
                            id=created_fact.id,
                            person_id=target_pid,
                            person_name=target_pname,
                            content=created_fact.content,
                            kind=created_fact.type.value,
                            status=created_fact.status.value,
                        )
                    )
            return global_items
        except Exception as exc:
            logger.warning("companion.global_writeback.inline_failed", error=str(exc))
            return []

    async def _finalize_and_persist_assistant_turn(
        self,
        *,
        prepared: _PreparedChatTurn,
        raw_message: str,
        output: CompanionChatOutput,
        citations: Sequence[VerifiedCitation],
        prompt_version: str | None,
        allowed_record_ids: AbstractSet[UUID] | None = None,
        record_catalog: Mapping[UUID, CitationRecordMeta] | None = None,
        commentary_steps: Sequence[str] = (),
        proposed_cards: Sequence[ProposedActionCardDto] = (),
        blocked_reason_codes: Sequence[str] = (),
    ) -> ChatTurnResponse:
        assert prepared.context is not None
        assert prepared.user_msg_dto is not None
        assert prepared.thread_id is not None
        assert prepared.session_decision is not None
        assert prepared.safety_decision is not None

        ctx = prepared.context
        scope = ctx.scope
        effective_allowed_ids = (
            set(allowed_record_ids)
            if allowed_record_ids is not None
            else set(ctx.allowed_record_ids)
        )
        effective_catalog = (
            dict(record_catalog) if record_catalog is not None else dict(ctx.record_catalog)
        )

        # Apply deterministic 3-tier Cupid policy + anti-dependency/anti-jargon guardrails
        policed = apply_tier_policy(
            output,
            tier=ctx.tier,
            user_message=raw_message,
            safety_category=prepared.safety_decision.category,
        )
        sanitized, _report = sanitize_companion_output(policed, tier=ctx.tier)

        # Append SOP late-night rest care whisper if continuous session threshold met
        final_whisper = append_late_night_whisper(
            sanitized.whisper_note,
            prepared.session_decision.care_whisper,
        )
        if final_whisper:
            final_whisper = sanitize_text(final_whisper, allow_empty=True).cleaned_text or None

        final_perspectives = (
            list(sanitized.alternative_perspectives)
            if (ctx.tier is Tier.GOLD and not ctx.is_global)
            else []
        )
        final_suggestions = list(sanitized.actionable_suggestions)
        clean_commentary = [step.strip() for step in commentary_steps if step and step.strip()]

        # Keep only citations whose record_id exists in this turn's scope catalog
        valid_citations = [
            c
            for c in citations
            if c.record_id in effective_allowed_ids and c.record_id in effective_catalog
        ]
        hydrated_cits = self._hydrate_citations(valid_citations, effective_catalog)
        should_wb = should_writeback_chat_message(raw_message, sanitized.safety_flag)

        assistant_msg_id = new_id()
        final_cards: list[ProposedActionCardDto] = []
        if prepared.safety_decision.category is not SafetyCategory.ILLEGAL_INTENT:
            final_cards = [
                c.model_copy(update={"message_id": assistant_msg_id}) for c in proposed_cards
            ]
        serialized_cards = [c.model_dump(mode="json", by_alias=True) for c in final_cards]

        async with self._container.db.user_session(scope.user_scope) as session:
            dek = await self._container.load_user_dek(session, scope.user_scope)
            now = self._container.clock.now()
            thread = await self._repo.get_or_create_thread_for_update(
                session,
                scope,
                now=now,
                allow_global_anchor=ctx.is_global,
            )

            assistant_row = await self._repo.insert_message(
                session,
                scope=scope,
                dek=dek,
                thread_id=thread.id,
                role=ChatRole.ASSISTANT,
                content=sanitized.reply_text,
                tier_snapshot=ctx.tier,
                now=now,
                message_id=assistant_msg_id,
                whisper_note=final_whisper,
                perspectives=final_perspectives,
                suggestions=final_suggestions,
                proposed_cards=serialized_cards,
                referenced_record_ids=[c.record_id for c in valid_citations],
                safety_category=sanitized.safety_flag,
                has_unrecorded_gap=sanitized.has_unrecorded_gap,
                prompt_version=prompt_version,
            )
            await self._repo.insert_citations(
                session,
                scope=scope,
                message_id=assistant_row.id,
                citations=valid_citations,
                now=now,
            )

            prev_total = prepared.prev_message_count
            new_total = max(thread.message_count + 1, prev_total + 2)
            thread.message_count = new_total
            thread.updated_at = now

            # Zero-PII telemetry (`ask_replied` per PRD §8)
            session.add(
                TelemetryEventRow(
                    id=new_id(),
                    user_id=scope.user_id,
                    event_name="ask_replied",
                    metadata_json={
                        "citedCount": len(valid_citations),
                        "hasGap": bool(sanitized.has_unrecorded_gap),
                        "tier": ctx.tier.value,
                    },
                    occurred_at=now,
                    created_at=now,
                )
            )

            # Zero-PII Sentinel block telemetry (`sentinel_blocked`)
            for reason_code in dict.fromkeys(blocked_reason_codes):
                clean_code = str(reason_code).strip()
                if not clean_code:
                    continue
                session.add(
                    TelemetryEventRow(
                        id=new_id(),
                        user_id=scope.user_id,
                        event_name="sentinel_blocked",
                        metadata_json={
                            "reasonCode": clean_code,
                            "mode": "global" if ctx.is_global else "person",
                            "tier": ctx.tier.value,
                        },
                        occurred_at=now,
                        created_at=now,
                    )
                )

            pending_bg_jobs: list[tuple[str, dict[str, Any], str]] = []
            # Enqueue async fact write-back on single-person turns (worker handler is idempotent!)
            if should_wb and not ctx.is_global:
                pending_bg_jobs.append(
                    (
                        TASK_WRITEBACK_CHAT_FACTS,
                        {
                            "user_id": str(scope.user_id),
                            "person_id": str(scope.person_id),
                            "message_id": str(prepared.user_msg_dto.id),
                        },
                        f"chat-writeback:{prepared.user_msg_dto.id}",
                    )
                )

            # Enqueue rolling thread summarization every 12 messages on single-person threads
            if not ctx.is_global and (prev_total // 12) < (new_total // 12):
                bucket = new_total // 12
                pending_bg_jobs.append(
                    (
                        TASK_SUMMARIZE_THREAD,
                        {
                            "user_id": str(scope.user_id),
                            "person_id": str(scope.person_id),
                            "thread_id": str(thread.id),
                            "bucket": bucket,
                        },
                        f"chat-summarize:{thread.id}:{bucket}",
                    )
                )

            asst_hydrated = self._repo.decrypt_message_row(
                assistant_row,
                scope=scope,
                dek=dek,
                citations=hydrated_cits,
            )
            asst_dto = ChatMessageDto.from_hydrated(asst_hydrated).model_copy(
                update={
                    "commentary_steps": clean_commentary,
                    "proposed_cards": final_cards,
                }
            )

        for job_task, job_payload, job_idem in pending_bg_jobs:
            await self._enqueue_job(
                scope=scope,
                task_name=job_task,
                payload=job_payload,
                idempotency_key=job_idem,
            )

        writeback_items: list[WritebackFactItemDto] = []
        if should_wb and self._should_execute_inline_writeback():
            writeback_items = await self._execute_inline_writeback(
                ctx=ctx,
                raw_message=raw_message,
                user_msg_id=prepared.user_msg_dto.id,
            )

        turn_resp = ChatTurnResponse(
            message_id=asst_dto.id,
            user_message=prepared.user_msg_dto,
            assistant_message=asst_dto,
            tier_snapshot=ctx.tier,
            has_unrecorded_gap=asst_dto.has_unrecorded_gap,
            cited_material_ids=asst_dto.cited_material_ids,
            commentary_steps=clean_commentary,
            proposed_cards=final_cards,
            crisis_card=None,
            writeback_facts=writeback_items,
        )

        if prepared.idem_row_id is not None:
            async with self._container.db.user_session(scope.user_scope) as idem_sess:
                idem_row = await idem_sess.get(IdempotencyKeyRow, prepared.idem_row_id)
                if idem_row is not None:
                    await self._container.idempotency.complete(
                        idem_sess,
                        idem_row,
                        status_code=200,
                        response_body=turn_resp.to_idempotency_payload(),
                    )

        return turn_resp

    async def _release_failed_idempotency(
        self,
        scope: PersonScope,
        idem_row_id: UUID | None,
        *,
        idem_key: str | None = None,
        idem_path: str = "",
        user_message_id: UUID | None = None,
        thread_id: UUID | None = None,
    ) -> None:
        if idem_key is None and idem_row_id is None and user_message_id is None:
            return

        async def _do_release() -> None:
            async with self._container.db.user_session(scope.user_scope) as sess:
                if idem_key is not None and idem_path:
                    await self._container.idempotency.release(
                        sess,
                        scope=scope.user_scope,
                        idem_key=idem_key,
                        method="POST",
                        path=idem_path,
                    )
                elif idem_row_id is not None:
                    await sess.execute(
                        delete(IdempotencyKeyRow).where(
                            IdempotencyKeyRow.user_id == scope.user_id,
                            IdempotencyKeyRow.id == idem_row_id,
                            IdempotencyKeyRow.status == "in_progress",
                        )
                    )

                if user_message_id is not None:
                    thread_row: ChatThreadRow | None = None
                    if thread_id is not None:
                        thread_row = await sess.scalar(
                            select(ChatThreadRow)
                            .where(
                                ChatThreadRow.user_id == scope.user_id,
                                ChatThreadRow.id == thread_id,
                            )
                            .with_for_update()
                        )
                    orphan_user_msg = await sess.scalar(
                        select(ChatMessageRow).where(
                            ChatMessageRow.user_id == scope.user_id,
                            ChatMessageRow.id == user_message_id,
                            ChatMessageRow.role == ChatRole.USER.value,
                        )
                    )
                    if orphan_user_msg is not None:
                        has_assistant_after = await sess.scalar(
                            select(ChatMessageRow.id)
                            .where(
                                ChatMessageRow.user_id == scope.user_id,
                                ChatMessageRow.thread_id == orphan_user_msg.thread_id,
                                ChatMessageRow.role == ChatRole.ASSISTANT.value,
                                tuple_(ChatMessageRow.created_at, ChatMessageRow.id)
                                > (orphan_user_msg.created_at, orphan_user_msg.id),
                            )
                            .limit(1)
                        )
                        if has_assistant_after is None:
                            await sess.delete(orphan_user_msg)
                            if thread_row is not None:
                                thread_row.message_count = max(0, thread_row.message_count - 1)
                            await sess.flush()

        with anyio.CancelScope(shield=True):
            await asyncio.wait_for(_do_release(), timeout=5.0)

    async def _execute_json_turn(
        self,
        *,
        prepared: _PreparedChatTurn,
        message: str,
        idem_key: str,
        idem_path: str,
    ) -> ChatTurnResponse:
        if prepared.replayed_turn is not None:
            return prepared.replayed_turn
        if prepared.completed_crisis_turn is not None:
            return prepared.completed_crisis_turn

        assert prepared.context is not None
        assert prepared.safety_decision is not None
        ctx = prepared.context
        effective_scope = ctx.scope

        # Short-circuit public shaming/doxxing card requests without risking unsafe generation
        if is_public_shaming_request(message):
            shaming_out = CompanionChatOutput(
                safety_flag=SafetyCategory.BOUNDARY_REFUSAL,
                reply_text=PUBLIC_SHAMING_BOUNDARY_GUIDANCE,
                whisper_note="私密树洞只为你一个人守口如瓶，对外反击我们走最稳妥的合法留痕。",
                cited_record_ids=[],
                has_unrecorded_gap=False,
                alternative_perspectives=[],
                actionable_suggestions=[
                    "生成仅限自己私密查看的客观事实时间线清单",
                    "起草不落把柄的职场书面留痕回复草稿",
                ],
            )
            return await self._finalize_and_persist_assistant_turn(
                prepared=prepared,
                raw_message=message,
                output=shaming_out,
                citations=(),
                prompt_version="sop_boundary_v0.2",
            )

        gateway = self._resolve_gateway()
        meter_obj = getattr(gateway, "meter", None)
        pre_meter_ids: set[UUID] = (
            {r.id for r in meter_obj.recent_records}
            if meter_obj is not None and hasattr(meter_obj, "recent_records")
            else set()
        )
        call_exc: Exception | None = None
        raw_out: CompanionChatOutput | None = None
        prompt_ver: str | None = None
        active_allowed_ids: set[UUID] = set(ctx.allowed_record_ids)
        active_record_catalog: dict[UUID, CitationRecordMeta] = dict(ctx.record_catalog)
        turn_commentary_steps: list[str] = []
        turn_card_dtos: list[ProposedActionCardDto] = []
        minted_card_ids: dict[str, str] = {}

        # Execute LLM rounds with ZERO open DB transaction (`session=None`)
        try:
            agent_runner = getattr(gateway, "run_companion_agent_turn", None)
            if callable(agent_runner):
                agent_res: Any = await agent_runner(
                    scope=effective_scope.user_scope,
                    payload=ctx.chat_input,
                    sandbox=prepared.sandbox,
                    initial_allowed_record_ids=ctx.allowed_record_ids,
                    is_global_scope=ctx.is_global,
                    session=None,
                )
                raw_out = agent_res.output
                prompt_ver = agent_res.prompt_version
                for rid in agent_res.allowed_record_ids:
                    meta = prepared.sandbox_record_catalog.get(rid)
                    if meta is not None:
                        active_record_catalog[rid] = meta
                        active_allowed_ids.add(rid)
                turn_commentary_steps = list(agent_res.commentary_steps)
                turn_card_dtos = [
                    self._mint_turn_card_dto(c, minted_card_ids) for c in agent_res.proposed_cards
                ]
            else:
                raw_out, prompt_ver, _model_prof = await gateway.generate_companion_reply(
                    scope=effective_scope.user_scope,
                    payload=ctx.chat_input,
                    session=None,
                )
        except Exception as exc:
            call_exc = exc

        if (
            meter_obj is not None
            and hasattr(meter_obj, "recent_records")
            and hasattr(meter_obj, "persist_record")
        ):
            pending_meter = [
                r
                for r in meter_obj.recent_records
                if r.id not in pre_meter_ids and r.user_id == effective_scope.user_id
            ]
            if pending_meter:
                async with self._container.db.user_session(
                    effective_scope.user_scope
                ) as meter_sess:
                    for entry in pending_meter:
                        await meter_obj.persist_record(meter_sess, entry)

        if call_exc is not None:
            await self._release_failed_idempotency(
                effective_scope,
                prepared.idem_row_id,
                idem_key=idem_key,
                idem_path=idem_path,
                user_message_id=prepared.user_msg_dto.id if prepared.user_msg_dto else None,
                thread_id=prepared.thread_id,
            )
            raise call_exc
        assert raw_out is not None

        cit_summary = process_complete_citations(
            raw_out.reply_text,
            frozenset(active_allowed_ids),
            declared_cited_ids=raw_out.cited_record_ids,
        )
        cleaned_out = raw_out.model_copy(
            update={
                "reply_text": cit_summary.cleaned_text,
                "cited_record_ids": [c.record_id for c in cit_summary.citations],
            }
        )
        blocked_codes = (
            prepared.sandbox.sentinel.blocked_reason_codes if prepared.sandbox is not None else ()
        )
        return await self._finalize_and_persist_assistant_turn(
            prepared=prepared,
            raw_message=message,
            output=cleaned_out,
            citations=cit_summary.citations,
            prompt_version=prompt_ver,
            allowed_record_ids=active_allowed_ids,
            record_catalog=active_record_catalog,
            commentary_steps=turn_commentary_steps,
            proposed_cards=turn_card_dtos,
            blocked_reason_codes=blocked_codes,
        )

    async def send_message_json(
        self,
        *,
        scope: PersonScope,
        message: str,
        referenced_material_ids: Sequence[UUID] = (),
        client_message_id: str | None = None,
        idem_key: str,
        idem_path: str,
    ) -> ChatTurnResponse:
        prepared = await self._prepare_turn(
            scope=scope,
            message=message,
            referenced_material_ids=referenced_material_ids,
            client_message_id=client_message_id,
            idem_key=idem_key,
            idem_path=idem_path,
        )
        return await self._execute_json_turn(
            prepared=prepared,
            message=message,
            idem_key=idem_key,
            idem_path=idem_path,
        )

    async def send_global_message_json(
        self,
        *,
        user_scope: UserScope,
        message: str,
        referenced_material_ids: Sequence[UUID] = (),
        client_message_id: str | None = None,
        idem_key: str,
        idem_path: str,
    ) -> ChatTurnResponse:
        prepared = await self._prepare_turn(
            user_scope=user_scope,
            is_global=True,
            message=message,
            referenced_material_ids=referenced_material_ids,
            client_message_id=client_message_id,
            idem_key=idem_key,
            idem_path=idem_path,
        )
        return await self._execute_json_turn(
            prepared=prepared,
            message=message,
            idem_key=idem_key,
            idem_path=idem_path,
        )

    @staticmethod
    def _replay_turn_as_sse(turn: ChatTurnResponse) -> AsyncIterator[str]:
        async def _gen() -> AsyncIterator[str]:
            if turn.crisis_card is not None:
                yield format_sse_event(
                    "crisis",
                    turn.crisis_card.model_dump(mode="json", by_alias=True),
                )
                yield format_sse_event("done", _build_sse_done_payload(turn))
                return

            asst = turn.assistant_message
            for idx, comm_text in enumerate(
                turn.commentary_steps or asst.commentary_steps, start=1
            ):
                yield format_sse_event(
                    "commentary",
                    {"step": idx, "text": comm_text, "toolNames": []},
                )
            for card in turn.proposed_cards or asst.proposed_cards:
                yield format_sse_event(
                    "action_card",
                    card.model_dump(mode="json", by_alias=True),
                )
            if asst.content:
                yield format_sse_event("delta", {"text": asst.content})
            for cit in asst.citations:
                yield format_sse_event(
                    "citation",
                    {
                        "index": cit.index,
                        "materialId": str(cit.material_id),
                        "recordId": str(cit.record_id or cit.material_id),
                        "personId": str(cit.person_id) if cit.person_id else None,
                        "personName": cit.person_name,
                        "title": cit.title,
                        "snippet": cit.snippet,
                        "happenedOn": cit.happened_on,
                    },
                )
            if asst.whisper_note:
                yield format_sse_event("whisper", {"text": asst.whisper_note})
            if turn.tier_snapshot is Tier.GOLD and asst.perspectives:
                yield format_sse_event("perspective", {"items": asst.perspectives})
            if asst.suggestions:
                yield format_sse_event("suggestion", {"items": asst.suggestions})
            yield format_sse_event("done", _build_sse_done_payload(turn))

        return _gen()

    async def prepare_sse_stream(
        self,
        *,
        scope: PersonScope,
        message: str,
        referenced_material_ids: Sequence[UUID] = (),
        client_message_id: str | None = None,
        idem_key: str | None = None,
        idem_path: str,
    ) -> AsyncIterator[str]:
        """Validate & prepare chat turn synchronously, then return async SSE frame iterator."""
        sse_started = time.perf_counter()
        prepared = await self._prepare_turn(
            scope=scope,
            message=message,
            referenced_material_ids=referenced_material_ids,
            client_message_id=client_message_id,
            idem_key=idem_key,
            idem_path=idem_path,
        )
        return await self._build_sse_stream_from_prepared(
            prepared=prepared,
            sse_started=sse_started,
            message=message,
            idem_key=idem_key,
            idem_path=idem_path,
        )

    async def prepare_global_sse_stream(
        self,
        *,
        user_scope: UserScope,
        message: str,
        referenced_material_ids: Sequence[UUID] = (),
        client_message_id: str | None = None,
        idem_key: str | None = None,
        idem_path: str,
    ) -> AsyncIterator[str]:
        """Validate & prepare global cross-friend chat turn, then return async SSE frame iterator."""
        sse_started = time.perf_counter()
        prepared = await self._prepare_turn(
            user_scope=user_scope,
            is_global=True,
            message=message,
            referenced_material_ids=referenced_material_ids,
            client_message_id=client_message_id,
            idem_key=idem_key,
            idem_path=idem_path,
        )
        return await self._build_sse_stream_from_prepared(
            prepared=prepared,
            sse_started=sse_started,
            message=message,
            idem_key=idem_key,
            idem_path=idem_path,
        )

    async def _build_sse_stream_from_prepared(
        self,
        *,
        prepared: _PreparedChatTurn,
        sse_started: float,
        message: str,
        idem_key: str | None,
        idem_path: str,
    ) -> AsyncIterator[str]:
        prepare_ms = round((time.perf_counter() - sse_started) * 1000.0, 2)
        logger.info(
            "companion.sse.prepared",
            prepare_ms=prepare_ms,
            replayed=prepared.replayed_turn is not None,
            crisis=prepared.completed_crisis_turn is not None,
        )
        if prepared.replayed_turn is not None:
            return self._replay_turn_as_sse(prepared.replayed_turn)
        if prepared.completed_crisis_turn is not None:
            return self._replay_turn_as_sse(prepared.completed_crisis_turn)

        # Deterministic public shaming/doxxing refusal (Crisis SOP §1.2 Boundary 1)
        if is_public_shaming_request(message):
            shaming_out = CompanionChatOutput(
                safety_flag=SafetyCategory.BOUNDARY_REFUSAL,
                reply_text=PUBLIC_SHAMING_BOUNDARY_GUIDANCE,
                whisper_note="私密树洞只为你一个人守口如瓶，对外反击我们走最稳妥的合法留痕。",
                cited_record_ids=[],
                has_unrecorded_gap=False,
                alternative_perspectives=[],
                actionable_suggestions=[
                    "生成仅限自己私密查看的客观事实时间线清单",
                    "起草不落把柄的职场书面留痕回复草稿",
                ],
            )
            turn = await self._finalize_and_persist_assistant_turn(
                prepared=prepared,
                raw_message=message,
                output=shaming_out,
                citations=(),
                prompt_version="sop_boundary_v0.2",
            )
            return self._replay_turn_as_sse(turn)

        gateway = self._resolve_gateway()

        async def _stream_gen() -> AsyncIterator[str]:
            assert prepared.context is not None
            assert prepared.safety_decision is not None
            ctx = prepared.context
            effective_scope = ctx.scope

            active_allowed_ids: set[UUID] = set(ctx.allowed_record_ids)
            active_record_catalog: dict[UUID, CitationRecordMeta] = dict(ctx.record_catalog)
            turn_commentary_steps: list[str] = []
            turn_card_dtos: list[ProposedActionCardDto] = []
            minted_card_ids: dict[str, str] = {}

            reply_extractor = StreamingReplyExtractor()
            citation_proc = StreamingCitationProcessor(ctx.allowed_record_ids)
            sentence_guard = SentenceBufferedStreamGuard(tier=ctx.tier)
            emitted_chunks: list[str] = []
            buffered_cit_frames: list[str] = []
            is_illegal_intent = prepared.safety_decision.category is SafetyCategory.ILLEGAL_INTENT
            reply_stream_finalized = False
            already_extracted_stream = False
            stream_completed = False
            stream_released = False
            prompt_ver: str | None = f"{ctx.prompt_id}_stream"
            sidecar_output: CompanionChatOutput | None = None

            def _citation_sse(cit: VerifiedCitation) -> str | None:
                meta = active_record_catalog.get(cit.record_id)
                if meta is None:
                    return None
                return format_sse_event(
                    "citation",
                    {
                        "index": cit.index,
                        "materialId": str(cit.record_id),
                        "recordId": str(cit.record_id),
                        "personId": str(meta.person_id) if meta.person_id else None,
                        "personName": meta.person_name,
                        "title": meta.title,
                        "snippet": meta.snippet,
                        "happenedOn": meta.happened_on,
                    },
                )

            try:
                stream_exc: Exception | None = None
                meter_obj = getattr(gateway, "meter", None)
                pre_meter_ids: set[UUID] = (
                    {r.id for r in meter_obj.recent_records}
                    if meter_obj is not None and hasattr(meter_obj, "recent_records")
                    else set()
                )
                try:
                    agent_streamer = getattr(gateway, "stream_companion_agent_turn", None)
                    if callable(agent_streamer):
                        already_extracted_stream = True
                        agent_iter: Any = agent_streamer(
                            scope=effective_scope.user_scope,
                            payload=ctx.chat_input,
                            sandbox=prepared.sandbox,
                            initial_allowed_record_ids=ctx.allowed_record_ids,
                            is_global_scope=ctx.is_global,
                            session=None,
                        )
                        async for ev in agent_iter:
                            if ev.kind == "commentary" and ev.text:
                                turn_commentary_steps.append(ev.text)
                                yield format_sse_event(
                                    "commentary",
                                    {
                                        "step": ev.step,
                                        "text": ev.text,
                                        "toolNames": list(ev.tool_names),
                                    },
                                )
                            elif ev.kind == "discovered_records":
                                for rid in ev.discovered_record_ids:
                                    meta = prepared.sandbox_record_catalog.get(rid)
                                    if meta is not None:
                                        active_record_catalog[rid] = meta
                                        active_allowed_ids.add(rid)
                                citation_proc.allow_record_ids(active_allowed_ids)
                            elif ev.kind == "action_card" and ev.card is not None:
                                card_dto = self._mint_turn_card_dto(ev.card, minted_card_ids)
                                turn_card_dtos.append(card_dto)
                                if not is_illegal_intent:
                                    yield format_sse_event(
                                        "action_card",
                                        card_dto.model_dump(mode="json", by_alias=True),
                                    )
                            elif ev.kind == "user_delta" and ev.text:
                                step = citation_proc.feed(ev.text)
                                safe_delta = sentence_guard.feed(step.delta_text)
                                if safe_delta:
                                    emitted_chunks.append(safe_delta)
                                    if not is_illegal_intent:
                                        yield format_sse_event("delta", {"text": safe_delta})
                                for cit in step.new_citations:
                                    cit_frame = _citation_sse(cit)
                                    if cit_frame is not None:
                                        if is_illegal_intent:
                                            buffered_cit_frames.append(cit_frame)
                                        else:
                                            yield cit_frame

                        turn_res = getattr(agent_iter, "turn_result", None)
                        if turn_res is not None:
                            sidecar_output = turn_res.output
                            prompt_ver = turn_res.prompt_version
                            for rid in turn_res.allowed_record_ids:
                                meta = prepared.sandbox_record_catalog.get(rid)
                                if meta is not None:
                                    active_record_catalog[rid] = meta
                                    active_allowed_ids.add(rid)
                            citation_proc.allow_record_ids(active_allowed_ids)
                            if not turn_commentary_steps and turn_res.commentary_steps:
                                turn_commentary_steps = list(turn_res.commentary_steps)
                            if not turn_card_dtos and turn_res.proposed_cards:
                                turn_card_dtos = [
                                    self._mint_turn_card_dto(c, minted_card_ids)
                                    for c in turn_res.proposed_cards
                                ]
                    else:
                        maybe_iter: Any = gateway.stream_companion_reply(
                            scope=effective_scope.user_scope,
                            payload=ctx.chat_input,
                            session=None,
                        )
                        stream_iter: AsyncIterator[str] = (
                            await maybe_iter if inspect.isawaitable(maybe_iter) else maybe_iter
                        )
                        # `ModelGateway.stream_companion_reply` returns `CompanionStreamIterator`
                        # (with `.companion_output`), which has ALREADY decoded JSON at the gateway boundary.
                        # Never run a second JSON extractor on an already-decoded stream!
                        already_extracted_stream = hasattr(stream_iter, "companion_output")

                        async for raw_chunk in stream_iter:
                            if not raw_chunk:
                                continue

                            decoded_body = (
                                raw_chunk
                                if already_extracted_stream
                                else reply_extractor.feed(raw_chunk)
                            )
                            if decoded_body:
                                step = citation_proc.feed(decoded_body)
                                safe_delta = sentence_guard.feed(step.delta_text)
                                if safe_delta:
                                    emitted_chunks.append(safe_delta)
                                    if not is_illegal_intent:
                                        yield format_sse_event("delta", {"text": safe_delta})

                                for cit in step.new_citations:
                                    cit_frame = _citation_sse(cit)
                                    if cit_frame is not None:
                                        if is_illegal_intent:
                                            buffered_cit_frames.append(cit_frame)
                                        else:
                                            yield cit_frame

                            if (
                                not already_extracted_stream
                                and reply_extractor.reply_closed
                                and not reply_stream_finalized
                            ):
                                reply_stream_finalized = True
                                fin_cit = citation_proc.finalize()
                                tail_safe = (
                                    sentence_guard.feed(fin_cit.delta_text)
                                    + sentence_guard.finalize()
                                )
                                if tail_safe:
                                    emitted_chunks.append(tail_safe)
                                    if not is_illegal_intent:
                                        yield format_sse_event("delta", {"text": tail_safe})
                                for cit in fin_cit.new_citations:
                                    cit_frame = _citation_sse(cit)
                                    if cit_frame is not None:
                                        if is_illegal_intent:
                                            buffered_cit_frames.append(cit_frame)
                                        else:
                                            yield cit_frame

                        sidecar_output = getattr(stream_iter, "companion_output", None) or getattr(
                            gateway, "last_companion_output", None
                        )
                except NotImplementedError:
                    gen_out, prompt_ver, _m = await gateway.generate_companion_reply(
                        scope=effective_scope.user_scope,
                        payload=ctx.chat_input,
                        session=None,
                    )
                    sidecar_output = gen_out
                    step = citation_proc.feed(gen_out.reply_text)
                    safe_delta = sentence_guard.feed(step.delta_text)
                    if safe_delta:
                        emitted_chunks.append(safe_delta)
                        if not is_illegal_intent:
                            yield format_sse_event("delta", {"text": safe_delta})
                    for cit in step.new_citations:
                        cit_frame = _citation_sse(cit)
                        if cit_frame is not None:
                            if is_illegal_intent:
                                buffered_cit_frames.append(cit_frame)
                            else:
                                yield cit_frame
                except Exception as exc:
                    stream_exc = exc

                # Persist any newly recorded zero-PII AiCallRow entries in a short committed transaction
                # AFTER streaming yields finish (never holding an asyncpg transaction open across yields!).
                if (
                    meter_obj is not None
                    and hasattr(meter_obj, "recent_records")
                    and hasattr(meter_obj, "persist_record")
                ):
                    pending_meter = [
                        r
                        for r in meter_obj.recent_records
                        if r.id not in pre_meter_ids and r.user_id == effective_scope.user_id
                    ]
                    if pending_meter:
                        with anyio.CancelScope(shield=True):
                            async with self._container.db.user_session(
                                effective_scope.user_scope
                            ) as meter_sess:
                                for entry in pending_meter:
                                    await meter_obj.persist_record(meter_sess, entry)

                if stream_exc is not None:
                    raise stream_exc

                if not reply_stream_finalized:
                    reply_stream_finalized = True
                    rem_body = "" if already_extracted_stream else reply_extractor.finalize()
                    step_rem = citation_proc.feed(rem_body)
                    fin_step = citation_proc.finalize()
                    tail_delta = (
                        sentence_guard.feed(step_rem.delta_text + fin_step.delta_text)
                        + sentence_guard.finalize()
                    )
                    if tail_delta:
                        emitted_chunks.append(tail_delta)
                        if not is_illegal_intent:
                            yield format_sse_event("delta", {"text": tail_delta})

                    for cit in (*step_rem.new_citations, *fin_step.new_citations):
                        cit_frame = _citation_sse(cit)
                        if cit_frame is not None:
                            if is_illegal_intent:
                                buffered_cit_frames.append(cit_frame)
                            else:
                                yield cit_frame

                assembled_reply = "".join(emitted_chunks).strip()
                if is_illegal_intent:
                    # Emit exactly ONE calm protective pullback paragraph (never doubled!)
                    if not assembled_reply:
                        assembled_reply = ILLEGAL_INTENT_ALLY_PULLBACK
                    elif not has_illegal_intent_pullback(assembled_reply):
                        assembled_reply = f"{ILLEGAL_INTENT_ALLY_PULLBACK}\n\n{assembled_reply}"
                    yield format_sse_event("delta", {"text": assembled_reply})
                    for cit_frame in buffered_cit_frames:
                        yield cit_frame
                elif not assembled_reply:
                    assembled_reply = (
                        SILVER_LOYAL_FALLBACK_REPLY
                        if ctx.tier is Tier.SILVER
                        else FALLBACK_SAFE_REPLY
                    )
                    yield format_sse_event("delta", {"text": assembled_reply})

                if (
                    sidecar_output is None
                    and not already_extracted_stream
                    and (reply_extractor.used_json or reply_extractor.used_xml_tags)
                ):
                    parsed_sidecar = reply_extractor.parse_structured_output(
                        default_safety=prepared.safety_decision.category,
                        fallback_reply=assembled_reply,
                    )
                    if parsed_sidecar is not None:
                        if reply_extractor.used_xml_tags and not parsed_sidecar.has_unrecorded_gap:
                            parsed_sidecar = parsed_sidecar.model_copy(
                                update={
                                    "has_unrecorded_gap": not bool(
                                        ctx.chat_input.confirmed_facts
                                        or ctx.chat_input.referenced_materials
                                        or ctx.short_memo
                                        or ctx.context_sub
                                        or ctx.active_reminders
                                        or ctx.chat_input.recent_turns
                                    )
                                }
                            )
                        sidecar_output = parsed_sidecar

                if isinstance(sidecar_output, CompanionChatOutput):
                    extra_cits = citation_proc.merge_declared_citations(
                        sidecar_output.cited_record_ids
                    )
                    for cit in extra_cits:
                        cit_frame = _citation_sse(cit)
                        if cit_frame is not None:
                            yield cit_frame
                    candidate_output = sidecar_output.model_copy(
                        update={
                            "reply_text": assembled_reply,
                            "cited_record_ids": citation_proc.verified_record_ids,
                        }
                    )
                else:
                    candidate_output = derive_stream_supplements(
                        ctx.chat_input,
                        cleaned_reply=assembled_reply,
                        verified_record_ids=citation_proc.verified_record_ids,
                        safety_category=prepared.safety_decision.category,
                    )

                blocked_codes = (
                    prepared.sandbox.sentinel.blocked_reason_codes
                    if prepared.sandbox is not None
                    else ()
                )
                with anyio.CancelScope(shield=True):
                    persisted_turn = await self._finalize_and_persist_assistant_turn(
                        prepared=prepared,
                        raw_message=message,
                        output=candidate_output,
                        citations=citation_proc.verified_citations,
                        prompt_version=prompt_ver,
                        allowed_record_ids=active_allowed_ids,
                        record_catalog=active_record_catalog,
                        commentary_steps=turn_commentary_steps,
                        proposed_cards=turn_card_dtos,
                        blocked_reason_codes=blocked_codes,
                    )
                    stream_completed = True

                asst = persisted_turn.assistant_message
                if asst.whisper_note:
                    yield format_sse_event("whisper", {"text": asst.whisper_note})

                # ONLY emit `event: perspective` when tier == "gold" AND non-empty!
                if persisted_turn.tier_snapshot is Tier.GOLD and asst.perspectives:
                    yield format_sse_event("perspective", {"items": asst.perspectives})

                if asst.suggestions:
                    yield format_sse_event("suggestion", {"items": asst.suggestions})

                logger.info(
                    "companion.sse.completed",
                    total_ms=round((time.perf_counter() - sse_started) * 1000.0, 2),
                    delta_chunks=len(emitted_chunks),
                )
                yield format_sse_event("done", _build_sse_done_payload(persisted_turn))
            except AppError as exc:
                await self._release_failed_idempotency(
                    effective_scope,
                    prepared.idem_row_id,
                    idem_key=idem_key,
                    idem_path=idem_path,
                    user_message_id=prepared.user_msg_dto.id if prepared.user_msg_dto else None,
                    thread_id=prepared.thread_id,
                )
                stream_released = True
                yield format_sse_event(
                    "error",
                    {"code": exc.error_code, "detail": exc.detail},
                )
            except Exception:
                await self._release_failed_idempotency(
                    effective_scope,
                    prepared.idem_row_id,
                    idem_key=idem_key,
                    idem_path=idem_path,
                    user_message_id=prepared.user_msg_dto.id if prepared.user_msg_dto else None,
                    thread_id=prepared.thread_id,
                )
                stream_released = True
                yield format_sse_event(
                    "error",
                    {
                        "code": "ai_upstream_error",
                        "detail": "Companion stream interrupted; please retry.",
                    },
                )
            finally:
                if not stream_completed and not stream_released:
                    await self._release_failed_idempotency(
                        effective_scope,
                        prepared.idem_row_id,
                        idem_key=idem_key,
                        idem_path=idem_path,
                        user_message_id=(
                            prepared.user_msg_dto.id if prepared.user_msg_dto else None
                        ),
                        thread_id=prepared.thread_id,
                    )
                    stream_released = True

        return _stream_gen()
