"""CamelCase DTOs shared between Companion application & API layers."""

from __future__ import annotations

from datetime import datetime
from typing import Any
from uuid import UUID

from pydantic import AliasChoices, Field, model_validator

from mindweave.ai.schemas.contracts import CrisisCardPayload
from mindweave.core.dto import CamelModel, CursorPage
from mindweave.modules.companion.domain.tier_policy import crisis_card_for_category
from mindweave.modules.companion.infra.repository import HydratedChatMessage, HydratedCitation
from mindweave.modules.safety.domain.templates import (
    SafetyLevel,
    normalize_hotline_dict,
    safety_level_for,
)
from mindweave.shared.aigc_provenance import build_gb45438_aigc_envelope
from mindweave.shared.enums import ChatRole, SafetyCategory, Tier


class SendChatMessageRequest(CamelModel):
    """Request payload for `POST /persons/{person_id}/chat/messages`."""

    message: str = Field(..., min_length=1, max_length=4000)
    referenced_material_ids: list[UUID] = Field(default_factory=list)
    client_message_id: str | None = Field(
        default=None,
        max_length=128,
        validation_alias=AliasChoices("clientMessageId", "clientMsgId", "client_message_id"),
    )


class StreamChatRequest(CamelModel):
    """V10 frontend SSE compatibility payload for `POST /persons/{person_id}/chat/stream`."""

    message: str = Field(..., min_length=1, max_length=4000)
    referenced_material_ids: list[UUID] = Field(default_factory=list)
    client_message_id: str | None = Field(
        default=None,
        max_length=128,
        validation_alias=AliasChoices("clientMessageId", "clientMsgId", "client_message_id"),
    )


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
    """Non-streaming JSON response for `POST /persons/{person_id}/chat/messages?stream=false`."""

    message_id: UUID
    user_message: ChatMessageDto
    assistant_message: ChatMessageDto
    tier_snapshot: Tier
    has_unrecorded_gap: bool = False
    cited_material_ids: list[UUID] = Field(default_factory=list)
    crisis_card: CrisisCardDto | None = None
    writeback_facts: list[WritebackFactItemDto] = Field(default_factory=list)
    aigc: dict[str, str] = Field(default_factory=dict, alias="AIGC")

    @model_validator(mode="after")
    def _populate_turn_aigc_envelope(self) -> ChatTurnResponse:
        if not self.aigc:
            self.aigc = self.assistant_message.aigc or build_gb45438_aigc_envelope(
                content_id=str(self.message_id)
            )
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
