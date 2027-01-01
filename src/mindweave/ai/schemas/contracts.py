"""Frozen Pydantic v2 contracts for AI Gateway tasks (shared across AI, Capture, Companion, Safety, and Evals)."""

from __future__ import annotations

from datetime import date, timedelta
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

from mindweave.ai.schemas.radar import (
    AudioTranscriptSegment as AudioTranscriptSegment,
)
from mindweave.ai.schemas.radar import (
    EmotionalNeed as EmotionalNeed,
)
from mindweave.ai.schemas.radar import (
    RecommendedThinkingLevel as RecommendedThinkingLevel,
)
from mindweave.ai.schemas.radar import (
    SocialRadarAssessment as SocialRadarAssessment,
)
from mindweave.shared.enums import (
    FactType,
    Polarity,
    SafetyCategory,
    SourceSpeaker,
    Tier,
    TimeStatus,
)

_WEEKDAY_CN: tuple[str, ...] = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")


def format_extract_calendar_context(current_date: str) -> str:
    """Enrich a bare `YYYY-MM-DD` date string with deterministic Monday-anchored week calendar metadata."""
    raw = str(current_date or "")
    stripped = raw.strip()
    if (
        len(stripped) != 10
        or stripped[4] != "-"
        or stripped[7] != "-"
        or not (stripped[:4].isdigit() and stripped[5:7].isdigit() and stripped[8:10].isdigit())
    ):
        return raw
    try:
        anchor = date.fromisoformat(stripped)
    except ValueError:
        return raw

    today_label = _WEEKDAY_CN[anchor.weekday()]
    yesterday = (anchor - timedelta(days=1)).isoformat()
    tomorrow = (anchor + timedelta(days=1)).isoformat()
    day_after = (anchor + timedelta(days=2)).isoformat()
    monday = anchor - timedelta(days=anchor.weekday())
    this_week = ",".join(
        f"{_WEEKDAY_CN[idx]}={(monday + timedelta(days=idx)).isoformat()}" for idx in range(7)
    )
    next_monday = monday + timedelta(days=7)
    next_week = ",".join(
        f"下{_WEEKDAY_CN[idx]}={(next_monday + timedelta(days=idx)).isoformat()}"
        for idx in range(7)
    )
    return (
        f"{stripped} ("
        f"今天={today_label}；"
        f"昨天={yesterday}，明天={tomorrow}，后天={day_after}；"
        f"本周:{this_week}；"
        f"下周:{next_week}"
        f")"
    )


ConsolidationActionLiteral = Literal[
    "add",
    "supersede",
    "conflict_hold",
    "noop_duplicate",
    "expire",
]


class KnownPersonRef(BaseModel):
    model_config = ConfigDict(extra="forbid")

    person_id: UUID
    display_name: str
    aliases: list[str] = Field(default_factory=list)
    tier: Tier = Tier.CRYSTAL
    role_tag: str = ""


class TranscribeInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    audio_bytes: bytes
    mime_type: str = "audio/webm"
    known_person_names: list[str] = Field(default_factory=list)
    language: str = "zh-CN"


class TranscribeOutput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    raw_transcript: str
    corrected_transcript: str
    duration_ms: int | None = None
    segments: list[AudioTranscriptSegment] = Field(default_factory=list)


ImageKindLiteral = Literal[
    "chat_screenshot",
    "lifestyle_photo",
    "documentary_receipt",
    "ticket_stub",
]


class ScreenshotBubble(BaseModel):
    model_config = ConfigDict(extra="forbid")

    speaker: SourceSpeaker  # target_person (left) | user_self (right) | unknown (group/system)
    speaker_label: str = ""
    text: str


class ScreenshotParseOutput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    is_group_chat: bool = False
    bubbles: list[ScreenshotBubble] = Field(default_factory=list)
    formatted_transcript: str = ""
    image_kind: ImageKindLiteral = "chat_screenshot"
    visual_summary: str = ""
    ocr_text: str = ""
    detected_date: str | None = None
    detected_location: str | None = None


ReminderRecurrenceLiteral = Literal["none", "once", "yearly"]


class ExtractedPersonCandidate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mention: str
    matched_person_id: UUID | None = None
    candidate_person_ids: list[UUID] = Field(default_factory=list)
    confidence: float = Field(default=0.9, ge=0.0, le=1.0)
    is_new_person: bool = False
    suggested_tier: Tier = Tier.CRYSTAL
    suggested_role_tag: str = ""


class ExtractedPersonJournal(BaseModel):
    model_config = ConfigDict(extra="forbid")

    person_mention: str
    person_id: UUID | None = None
    card_title: str = ""
    journal_body: str


class ExtractedFactItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    person_mention: str
    person_id: UUID | None = None
    fact_type: FactType
    polarity: Polarity = Polarity.NEUTRAL
    time_status: TimeStatus = TimeStatus.CURRENT
    source_speaker: SourceSpeaker = SourceSpeaker.NARRATOR
    title: str = ""
    content: str
    trigger_date: str | None = None  # YYYY-MM-DD when known
    is_lunar: bool = False
    lunar_month: int | None = None
    lunar_day: int | None = None
    should_remind: bool = False
    reminder_recurrence: ReminderRecurrenceLiteral = "none"
    confidence: float = Field(default=0.9, ge=0.0, le=1.0)

    @model_validator(mode="after")
    def _sync_reminder_intent(self) -> ExtractedFactItem:
        if (
            "should_remind" not in self.model_fields_set
            and "reminder_recurrence" not in self.model_fields_set
        ):
            has_anchor = bool(
                (self.trigger_date and self.trigger_date.strip())
                or (
                    self.is_lunar
                    and self.lunar_month is not None
                    and 1 <= self.lunar_month <= 12
                    and self.lunar_day is not None
                    and 1 <= self.lunar_day <= 30
                )
            )
            if has_anchor and self.fact_type in (FactType.DATE, FactType.PROMISE):
                object.__setattr__(self, "should_remind", True)
                object.__setattr__(
                    self,
                    "reminder_recurrence",
                    "yearly" if self.fact_type is FactType.DATE else "once",
                )
            return self
        if (
            "should_remind" not in self.model_fields_set
            and "reminder_recurrence" in self.model_fields_set
        ):
            object.__setattr__(self, "should_remind", self.reminder_recurrence != "none")

        if not self.should_remind:
            object.__setattr__(self, "reminder_recurrence", "none")
        elif self.reminder_recurrence == "none":
            object.__setattr__(self, "reminder_recurrence", "once")
        return self


class ExtractRecordInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    text: str
    current_date: str  # YYYY-MM-DD
    route_mode: str = "global"  # global | current
    scoped_person_id: UUID | None = None
    scoped_person_tier: Tier | None = None
    input_source: str = "text"  # voice | text | image | chat
    known_persons: list[KnownPersonRef] = Field(default_factory=list)


class ExtractRecordOutput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    safety_flag: SafetyCategory = SafetyCategory.NORMAL
    crisis_flag: bool = False
    is_venting_or_irony: bool = False
    needs_disambiguation: bool = False
    scoped_person_locked: bool = False
    suggest_new_person: str | None = None
    suggest_new_persons: list[str] = Field(default_factory=list)
    persons: list[ExtractedPersonCandidate] = Field(default_factory=list)
    person_journals: list[ExtractedPersonJournal] = Field(default_factory=list)
    facts: list[ExtractedFactItem] = Field(default_factory=list)

    @model_validator(mode="after")
    def _sync_suggest_new_persons(self) -> ExtractRecordOutput:
        merged: list[str] = []
        seen: set[str] = set()
        for raw_item in self.suggest_new_persons:
            cleaned = str(raw_item or "").strip()
            if cleaned and cleaned not in seen:
                seen.add(cleaned)
                merged.append(cleaned)
        if self.suggest_new_person is not None:
            single_clean = self.suggest_new_person.strip()
            if single_clean and single_clean not in seen:
                seen.add(single_clean)
                merged.insert(0, single_clean)
        self.suggest_new_persons = merged
        self.suggest_new_person = merged[0] if merged else None
        return self


class ContextFactItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    record_id: UUID
    fact_id: UUID
    fact_type: FactType
    content: str
    happened_on: str | None = None


class ContextMaterialItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    record_id: UUID
    kind: str
    title: str
    body: str
    happened_on: str | None = None


class ConversationTurn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    role: str  # user | assistant
    content: str


class CompanionChatInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    person_id: UUID
    person_name: str
    tier: Tier
    role_tag: str = ""
    traits: list[str] = Field(default_factory=list)
    confirmed_facts: list[ContextFactItem] = Field(default_factory=list)
    referenced_materials: list[ContextMaterialItem] = Field(default_factory=list)
    rolling_summary: str | None = None
    recent_turns: list[ConversationTurn] = Field(default_factory=list)
    user_message: str
    safety_override: SafetyCategory = SafetyCategory.NORMAL
    is_global_scope: bool = False
    soul_prefs_hint: str = ""


class CompanionChatOutput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    safety_flag: SafetyCategory = SafetyCategory.NORMAL
    reply_text: str
    whisper_note: str | None = None
    cited_record_ids: list[UUID] = Field(default_factory=list)
    has_unrecorded_gap: bool = False
    alternative_perspectives: list[str] = Field(default_factory=list)
    actionable_suggestions: list[str] = Field(default_factory=list)
    disclaimer: str | None = None


class ConsolidateMemoryInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    person_name: str
    current_timestamp: str
    candidate_slot_key: str | None = None
    indexed_existing_facts: str
    new_fact_candidate: str


class ConsolidateMemoryOutput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: ConsolidationActionLiteral = "add"
    slot_key: str | None = None
    superseded_indices: list[int] = Field(default_factory=list)
    dietary_conflict_indices: list[int] = Field(default_factory=list)
    valid_at_iso: str | None = None
    reason: str = ""


class DreamTraitClaimDto(BaseModel):
    model_config = ConfigDict(extra="forbid")

    claim: str = Field(min_length=1, max_length=320)
    evidence_record_ids: list[str] = Field(default_factory=list)
    confidence: float = Field(default=0.85, ge=0.0, le=1.0)


class DreamPeerCardInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    person_name: str
    tier: Tier = Tier.GOLD
    source_cursor_seq: int = Field(default=0, ge=0)
    first_hand_records: str


class DreamPeerCardOutput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    surface_persona: str = Field(min_length=1, max_length=240)
    behavioral_contrasts: list[DreamTraitClaimDto] = Field(default_factory=list)
    unspoken_needs: list[DreamTraitClaimDto] = Field(default_factory=list)
    landmines: list[DreamTraitClaimDto] = Field(default_factory=list)
    source_cursor_seq: int = Field(default=0, ge=0)


class SafetyClassifyOutput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    category: SafetyCategory = SafetyCategory.NORMAL
    is_hyperbole_or_joke: bool = False
    rationale_code: str = "normal"


class CrisisCardPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    template_id: str  # crisis_self_harm_v1 | domestic_violence_v1
    title: str
    care_message: str
    hotlines: list[dict[str, str]]
    disclaimer: str


class SafetyDecision(BaseModel):
    model_config = ConfigDict(extra="forbid")

    category: SafetyCategory
    block_normal_reply: bool = False
    crisis_card: CrisisCardPayload | None = None
    trigger_source: str = "l1"  # l1 | l2 | merged
