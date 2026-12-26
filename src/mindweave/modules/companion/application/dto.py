"""CamelCase DTOs shared between Companion application & API layers."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from pydantic import AliasChoices, Field, ValidationError, model_validator

from mindweave.ai.schemas.contracts import CrisisCardPayload
from mindweave.core.dto import CamelModel, CursorPage
from mindweave.modules.companion.domain.tier_policy import crisis_card_for_category
from mindweave.modules.companion.infra.repository import HydratedChatMessage, HydratedCitation
from mindweave.modules.safety.domain.sentinel_taint import (
    ActionCardKindLiteral,
    ProposedActionCard,
)
from mindweave.modules.safety.domain.templates import (
    SafetyLevel,
    normalize_hotline_dict,
    safety_level_for,
)
from mindweave.shared.aigc_provenance import build_gb45438_aigc_envelope
from mindweave.shared.enums import ChatRole, SafetyCategory, Tier


class SendChatMessageRequest(CamelModel):
    """Request payload for sending a companion chat message."""

    message: str = Field(..., min_length=1, max_length=4000)
    referenced_material_ids: list[UUID] = Field(default_factory=list)
    client_message_id: str | None = Field(
        default=None,
        max_length=128,
        validation_alias=AliasChoices("clientMessageId", "clientMsgId", "client_message_id"),
    )


class StreamChatRequest(CamelModel):
    """Request payload for streaming a companion chat message."""

    message: str = Field(..., min_length=1, max_length=4000)
    referenced_material_ids: list[UUID] = Field(default_factory=list)
    client_message_id: str | None = Field(
        default=None,
        max_length=128,
        validation_alias=AliasChoices("clientMessageId", "clientMsgId", "client_message_id"),
    )


class ProposedActionCardDto(CamelModel):
    """User-approved in-app action proposal card."""

    card_id: str = Field(..., min_length=1, max_length=128)
    kind: ActionCardKindLiteral
    title: str = Field(..., min_length=1, max_length=200)
    preview_body: str = Field(..., min_length=1, max_length=4000)
    target_person_ids: list[str] = Field(default_factory=list)
    memory_fact_type: str | None = None
    memory_polarity: str | None = None
    status: Literal["proposed", "applied"] = "proposed"
    taint_verified: bool = True
    applied_at: datetime | None = None
    created_fact_id: UUID | None = None
    message_id: UUID | None = None

    @classmethod
    def from_domain(
        cls,
        card: ProposedActionCard,
        *,
        card_id_override: str | None = None,
        message_id: UUID | None = None,
    ) -> ProposedActionCardDto:
        return cls(
            card_id=card_id_override or card.card_id,
            kind=card.kind,
            title=card.title,
            preview_body=card.preview_body,
            target_person_ids=list(card.target_person_ids),
            memory_fact_type=card.memory_fact_type,
            memory_polarity=card.memory_polarity,
            status=card.status,
            taint_verified=card.taint_verified,
            message_id=message_id,
        )


class ApplyActionCardRequest(CamelModel):
    """Optional edits provided when confirming a proposed action card."""

    edited_body: str | None = Field(default=None, min_length=1, max_length=4000)


class ChatCitationDto(CamelModel):
    index: int
    material_id: UUID
    record_id: UUID | None = None
    person_id: UUID | None = None
    person_name: str | None = None
    title: str
    snippet: str
    happened_on: str | None = None

    @classmethod
    def from_hydrated(cls, item: HydratedCitation) -> ChatCitationDto:
        return cls(
            index=item.index,
            material_id=item.material_id,
            record_id=item.material_id,
            person_id=item.person_id,
            person_name=item.person_name,
            title=item.title,
            snippet=item.snippet,
            happened_on=item.happened_on,
        )


class WritebackFactItemDto(CamelModel):
    """Inline writeback receipt item returned synchronously on declarative chat turns."""

    id: UUID
    person_id: UUID
    person_name: str = ""
    content: str
    kind: str
    status: str = "confirmed"

    def to_wire_dict(self) -> dict[str, Any]:
        return {
            "id": str(self.id),
            "personId": str(self.person_id),
            "person_id": str(self.person_id),
            "personName": self.person_name,
            "content": self.content,
            "kind": self.kind,
            "status": self.status,
        }


class CrisisCardDto(CamelModel):
    template_id: str
    title: str
    care_message: str
    hotlines: list[dict[str, str]]
    disclaimer: str

    @classmethod
    def from_payload(cls, card: CrisisCardPayload) -> CrisisCardDto:
        return cls(
            template_id=card.template_id,
            title=card.title,
            care_message=card.care_message,
            hotlines=[normalize_hotline_dict(h) for h in card.hotlines],
            disclaimer=card.disclaimer,
        )


class ChatMessageDto(CamelModel):
    id: UUID
    person_id: UUID
    thread_id: UUID
    role: ChatRole
    content: str
    whisper_note: str | None = None
    perspectives: list[str] = Field(default_factory=list)
    suggestions: list[str] = Field(default_factory=list)
    commentary_steps: list[str] = Field(default_factory=list)
    proposed_cards: list[ProposedActionCardDto] = Field(default_factory=list)
    citations: list[ChatCitationDto] = Field(default_factory=list)
    referenced_material_ids: list[UUID] = Field(default_factory=list)
    cited_material_ids: list[UUID] = Field(default_factory=list)
    tier_snapshot: Tier
    safety_category: SafetyCategory = SafetyCategory.NORMAL
    safety_level: SafetyLevel = "normal"
    crisis_card: CrisisCardDto | None = None
    has_unrecorded_gap: bool = False
    client_message_id: str | None = None
    created_at: datetime
    aigc: dict[str, str] | None = Field(default=None, alias="AIGC")

    @model_validator(mode="after")
    def _ensure_assistant_aigc_envelope(self) -> ChatMessageDto:
        if self.role is ChatRole.ASSISTANT and self.aigc is None:
            self.aigc = build_gb45438_aigc_envelope(content_id=str(self.id))
        return self

    @classmethod
    def from_hydrated(cls, msg: HydratedChatMessage) -> ChatMessageDto:
        citation_dtos = [ChatCitationDto.from_hydrated(c) for c in msg.citations]
        resolved_card: CrisisCardPayload | None = msg.crisis_card
        if resolved_card is None and msg.role is ChatRole.ASSISTANT:
            resolved_card = crisis_card_for_category(msg.safety_category)
        crisis_dto = (
            CrisisCardDto.from_payload(resolved_card) if resolved_card is not None else None
        )
        is_crisis_assistant = crisis_dto is not None
        aigc_env = (
            build_gb45438_aigc_envelope(content_id=str(msg.id))
            if msg.role is ChatRole.ASSISTANT
            else None
        )
        parsed_cards: list[ProposedActionCardDto] = []
        if not is_crisis_assistant:
            for raw_card in msg.proposed_cards:
                validated_card: ProposedActionCardDto | None = None
                try:
                    validated_card = ProposedActionCardDto.model_validate(raw_card)
                except ValidationError:
                    validated_card = None
                if validated_card is not None:
                    parsed_cards.append(validated_card)
        return cls(
            id=msg.id,
            person_id=msg.person_id,
            thread_id=msg.thread_id,
            role=msg.role,
            content=msg.content,
            whisper_note=None if is_crisis_assistant else msg.whisper_note,
            perspectives=(
                []
                if is_crisis_assistant
                else (msg.perspectives if msg.tier_snapshot is Tier.GOLD else [])
            ),
            suggestions=[] if is_crisis_assistant else msg.suggestions,
            commentary_steps=[],
            proposed_cards=parsed_cards,
            citations=citation_dtos,
            referenced_material_ids=msg.referenced_material_ids,
            cited_material_ids=[c.material_id for c in citation_dtos],
            tier_snapshot=msg.tier_snapshot,
            safety_category=msg.safety_category,
            safety_level=safety_level_for(msg.safety_category),
            crisis_card=crisis_dto,
            has_unrecorded_gap=msg.has_unrecorded_gap,
            client_message_id=msg.client_message_id,
            created_at=msg.created_at,
            aigc=aigc_env,
        )


class ChatTurnResponse(CamelModel):
    """Non-streaming JSON response for a companion chat turn."""

    message_id: UUID
    user_message: ChatMessageDto
    assistant_message: ChatMessageDto
    tier_snapshot: Tier
    has_unrecorded_gap: bool = False
    cited_material_ids: list[UUID] = Field(default_factory=list)
    commentary_steps: list[str] = Field(default_factory=list)
    proposed_cards: list[ProposedActionCardDto] = Field(default_factory=list)
    crisis_card: CrisisCardDto | None = None
    writeback_facts: list[WritebackFactItemDto] = Field(default_factory=list)
    aigc: dict[str, str] = Field(default_factory=dict, alias="AIGC")

    @model_validator(mode="after")
    def _populate_turn_aigc_envelope(self) -> ChatTurnResponse:
        if not self.aigc:
            self.aigc = self.assistant_message.aigc or build_gb45438_aigc_envelope(
                content_id=str(self.message_id)
            )
        if not self.commentary_steps and self.assistant_message.commentary_steps:
            self.commentary_steps = list(self.assistant_message.commentary_steps)
        if not self.proposed_cards and self.assistant_message.proposed_cards:
            self.proposed_cards = list(self.assistant_message.proposed_cards)
        return self

    def to_idempotency_payload(self) -> dict[str, Any]:
        return self.model_dump(mode="json", by_alias=True)

    def to_wire_payload(self) -> dict[str, Any]:
        payload = self.model_dump(mode="json", by_alias=True)
        wire_wb = [item.to_wire_dict() for item in self.writeback_facts]
        payload["writebackFacts"] = wire_wb
        payload["writeback_facts"] = wire_wb
        payload["AIGC"] = self.aigc
        return payload


class ClearChatHistoryResponse(CamelModel):
    person_id: UUID
    deleted_count: int


ChatMessagePage = CursorPage[ChatMessageDto]


# ============================================================================
# Living Pages, Friend Circles, Proactive Sparks & Forget DTOs
# ============================================================================


class SharedMilestoneDto(CamelModel):
    """Dated shared memory bullet on a person or friend circle page."""

    record_id: str
    happened_on: str | None = None
    summary: str


class TraitClaimItemDto(CamelModel):
    """Evidence-backed interaction observation grounded in first-hand records."""

    claim: str
    evidence_record_ids: list[str] = Field(default_factory=list)
    confidence: float = 0.85


class PersonLivingPageDto(CamelModel):
    """Living relationship page for an individual contact."""

    person_id: UUID
    person_name: str
    tier: Tier
    relationship_arc: str
    shared_milestones: list[SharedMilestoneDto] = Field(default_factory=list)
    practical_notes: list[str] = Field(default_factory=list)
    epistemic_gaps: list[str] = Field(default_factory=list)
    user_pinned_overrides: list[str] = Field(default_factory=list)
    peer_card: dict[str, Any] | None = None
    markdown: str
    source_cursor_seq: int = 0
    version: int = 1
    updated_at: datetime


class PatchPersonLivingPageRequest(CamelModel):
    """User updates and pinned overrides for a person relationship page."""

    user_pinned_overrides: list[str] | None = Field(default=None, max_length=12)
    relationship_arc: str | None = Field(default=None, min_length=1, max_length=480)
    practical_notes: list[str] | None = Field(default=None, max_length=4)
    epistemic_gaps: list[str] | None = Field(default=None, max_length=8)


class CircleLivingPageDto(CamelModel):
    """Living relationship page for a multi-person friend circle."""

    circle_id: UUID
    slug: str
    display_name: str
    member_person_ids: list[UUID] = Field(default_factory=list)
    circle_vibe: str
    group_dynamics: list[TraitClaimItemDto] = Field(default_factory=list)
    shared_episodes: list[SharedMilestoneDto] = Field(default_factory=list)
    user_locked_fields: list[str] = Field(default_factory=list)
    markdown: str
    source_cursor_seq: int = 0
    version: int = 1
    updated_at: datetime


class CircleListResponse(CamelModel):
    """Collection of friend circles belonging to the current user."""

    items: list[CircleLivingPageDto] = Field(default_factory=list)


class CreateCircleRequest(CamelModel):
    """Payload to create a friend circle."""

    display_name: str = Field(..., min_length=1, max_length=80)
    slug: str | None = Field(default=None, max_length=64)
    member_person_ids: list[UUID] = Field(default_factory=list, max_length=16)
    circle_vibe: str | None = Field(default=None, min_length=1, max_length=400)


class PatchCircleRequest(CamelModel):
    """Payload to update a friend circle."""

    display_name: str | None = Field(default=None, min_length=1, max_length=80)
    member_person_ids: list[UUID] | None = Field(default=None, max_length=16)
    circle_vibe: str | None = Field(default=None, min_length=1, max_length=400)
    user_locked_fields: list[str] | None = Field(default=None, max_length=8)


class ProactiveSparkDto(CamelModel):
    """Low-interruption relationship follow-up idea."""

    id: UUID
    person_id: UUID | None = None
    circle_id: UUID | None = None
    kind: str
    status: str
    utility_score: float
    title: str
    body: str
    source_record_ids: list[UUID] = Field(default_factory=list)
    feedback_action: str | None = None
    expires_at: datetime | None = None
    resolved_at: datetime | None = None
    created_at: datetime


class SparkListResponse(CamelModel):
    """Active relationship follow-up ideas and current interruption threshold."""

    items: list[ProactiveSparkDto] = Field(default_factory=list)
    proactive_interruption_bar: float


class SparkFeedbackRequest(CamelModel):
    """User feedback on a relationship follow-up idea."""

    action: Literal["engage", "dismiss", "snooze"] = Field(
        ...,
        validation_alias=AliasChoices("action", "feedback"),
    )


class SparkFeedbackResponse(CamelModel):
    """Updated spark state and tuned interruption threshold."""

    spark_id: UUID
    status: str
    feedback_action: Literal["engage", "dismiss", "snooze"]
    previous_interruption_bar: float
    proactive_interruption_bar: float
    resolved_at: datetime


class CompanionForgetRequest(CamelModel):
    """Request to permanently forget specific records, facts, or topics."""

    person_id: UUID | None = None
    record_ids: list[UUID] = Field(default_factory=list)
    fact_ids: list[UUID] = Field(default_factory=list)
    topic_query: str | None = Field(default=None, max_length=240)
    delete_chat_messages: bool = False
    dry_run: bool = False


class ForgetReceiptDto(CamelModel):
    """Summary receipt of scrubbed memories, conversation context, and rebuilt pages."""

    dry_run: bool = False
    scrubbed_record_count: int
    scrubbed_fact_count: int
    excluded_chat_message_count: int
    deleted_chat_message_count: int = 0
    reset_thread_summary_count: int
    rebuilt_person_page_count: int
    rebuilt_circle_page_count: int
    purged_spark_count: int
    matched_record_ids: list[UUID] = Field(default_factory=list)
    matched_fact_ids: list[UUID] = Field(default_factory=list)
    matched_snippets: list[str] = Field(default_factory=list)
