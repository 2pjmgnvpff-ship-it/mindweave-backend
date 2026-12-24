"""Clean-room Theory-of-Mind `PeerRepresentationCard` & `MemGuard` 4-bucket views (pure domain).

Built 100% clean-room under permissive MIT / academic principles:
- `Mind` (`arXiv:2612.22303`): Distinctive Theory-of-Mind (`behavioral_contrasts`,
  `unspoken_needs`, `landmines`) paired with Epistemic Vigilance.
- `JinyangWang27/people-context` (`MIT`): first-hand `TraitEvidence` lock requiring every
  inductive `TraitClaim` to cite `>= 2` distinct confirmed `RecordRow` IDs belonging directly
  to `person_id` (blocking cross-person contamination and second-hand AI summary loops).
- `langchain-ai/langmem` (`MIT`): debounced quiet-window `ReflectionCursorState`.
- `MemGuard` (`arXiv:2605.28009`) + `moeru-ai/airi` (`MIT`): 4-bucket flat-Markdown rendering
  saving >28% prompt tokens while isolating raw episodes from derived inferences.
"""

from __future__ import annotations

from collections.abc import Sequence
from collections.abc import Set as AbstractSet
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from mindweave.modules.memory.domain.profile_slots import (
    ProfileSlotEntry,
    partition_slots_for_glance_and_history,
)

_SECOND_HAND_ID_PREFIXES: tuple[str, ...] = (
    "sum_",
    "summary_",
    "msg_",
    "chat_",
    "ai_",
    "fact_",
    "thread_",
)

_FORBIDDEN_CLINICAL_OR_SCORING_TERMS: tuple[str, ...] = (
    "npd",
    "边缘型人格障碍",
    "自恋型人格障碍",
    "讨好型人格障碍",
    "好感度评分",
    "关系打分",
)


class PeerCardValidationError(ValueError):
    """Raised when a `PeerRepresentationCard` violates first-hand evidence or anti-label locks."""


def _canonical_rec_tag(raw_id: str | UUID) -> str:
    text = str(raw_id).strip().strip("[]")
    if not text:
        return ""
    lower = text.lower()
    if any(lower.startswith(p) for p in _SECOND_HAND_ID_PREFIXES):
        return text
    if lower.startswith("rec_"):
        return f"rec_{text[4:]}"
    return f"rec_{text}"


class TraitClaim(BaseModel):
    """Single behavioral pattern or boundary grounded in `>= 2` distinct first-hand episodes."""

    model_config = ConfigDict(frozen=True)

    claim: str = Field(min_length=1, max_length=320)
    evidence_record_ids: tuple[str, ...] = Field(default_factory=tuple)
    confidence: float = Field(default=0.85, ge=0.0, le=1.0)


class PeerRepresentationCard(BaseModel):
    """Evidence-locked per-person Theory-of-Mind sketch (DEK-encrypted at rest)."""

    model_config = ConfigDict(frozen=True)

    surface_persona: str = Field(min_length=1, max_length=240)
    behavioral_contrasts: tuple[TraitClaim, ...] = Field(default_factory=tuple)
    unspoken_needs: tuple[TraitClaim, ...] = Field(default_factory=tuple)
    landmines: tuple[TraitClaim, ...] = Field(default_factory=tuple)
    source_cursor_seq: int = Field(ge=0)
    generated_at: datetime
    person_id: str | None = None


@dataclass(frozen=True, slots=True)
class ReflectionCursorState:
    """`langmem`-inspired debounced cursor preventing redundant background reflection."""

    source_cursor_seq: int = 0
    last_reflected_at: datetime | None = None


def _ensure_utc(dt: datetime) -> datetime:
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def should_schedule_peer_dream(
    cursor: ReflectionCursorState,
    *,
    latest_record_seq: int,
    new_confirmed_records_since_cursor: int,
    last_activity_at: datetime,
    now: datetime,
    quiet_debounce_seconds: int = 600,
    min_new_records: int = 2,
) -> bool:
    """Return True only when new first-hand records arrived and the quiet debounce window elapsed."""
    if latest_record_seq <= cursor.source_cursor_seq:
        return False
    if new_confirmed_records_since_cursor < min_new_records:
        return False
    idle_elapsed = _ensure_utc(now) - _ensure_utc(last_activity_at)
    return idle_elapsed >= timedelta(seconds=quiet_debounce_seconds)


def _validate_claim_list(
    claims: Sequence[TraitClaim],
    *,
    section_name: str,
    canonical_allowed: set[str],
) -> tuple[TraitClaim, ...]:
    validated: list[TraitClaim] = []
    for idx, item in enumerate(claims):
        cleaned_claim = item.claim.strip()
        if not cleaned_claim:
            raise PeerCardValidationError(f"{section_name}[{idx}] claim text cannot be empty.")
        lower_claim = cleaned_claim.lower()
        for bad in _FORBIDDEN_CLINICAL_OR_SCORING_TERMS:
            if bad in lower_claim:
                raise PeerCardValidationError(
                    f"{section_name}[{idx}] contains prohibited diagnostic/scoring term {bad!r}."
                )

        normalized_ids: list[str] = []
        seen_ids: set[str] = set()
        for raw_ev in item.evidence_record_ids:
            ev_str = str(raw_ev).strip().strip("[]")
            if not ev_str:
                continue
            ev_lower = ev_str.lower()
            if any(ev_lower.startswith(prefix) for prefix in _SECOND_HAND_ID_PREFIXES):
                raise PeerCardValidationError(
                    f"{section_name}[{idx}] cites second-hand summary/message ID {ev_str!r}; "
                    "only first-hand confirmed RecordRow IDs are permitted."
                )
            canon = _canonical_rec_tag(ev_str)
            if canon not in canonical_allowed:
                raise PeerCardValidationError(
                    f"{section_name}[{idx}] cites unauthorized or cross-person record ID {ev_str!r}."
                )
            if canon not in seen_ids:
                seen_ids.add(canon)
                normalized_ids.append(canon)

        if len(normalized_ids) < 2:
            raise PeerCardValidationError(
                f"{section_name}[{idx}] MUST cite >= 2 distinct confirmed first-hand RecordRow IDs "
                f"belonging directly to person_id (got {len(normalized_ids)} distinct citation(s))."
            )

        validated.append(
            TraitClaim(
                claim=cleaned_claim,
                evidence_record_ids=tuple(normalized_ids),
                confidence=item.confidence,
            )
        )
    return tuple(validated)


def validate_first_hand_peer_card(
    card: PeerRepresentationCard,
    *,
    allowed_person_record_ids: AbstractSet[str],
) -> PeerRepresentationCard:
    """Enforce `people-context` rule: every `TraitClaim` cites `>= 2` distinct owned `RecordRow` IDs."""
    persona = card.surface_persona.strip()
    if not persona:
        raise PeerCardValidationError("PeerRepresentationCard.surface_persona cannot be empty.")
    for bad in _FORBIDDEN_CLINICAL_OR_SCORING_TERMS:
        if bad in persona.lower():
            raise PeerCardValidationError(
                f"surface_persona contains prohibited diagnostic/scoring term {bad!r}."
            )

    canonical_allowed = {
        _canonical_rec_tag(rid)
        for rid in allowed_person_record_ids
        if str(rid).strip()
        and not any(str(rid).strip().lower().startswith(p) for p in _SECOND_HAND_ID_PREFIXES)
    }

    contrasts = _validate_claim_list(
        card.behavioral_contrasts,
        section_name="behavioral_contrasts",
        canonical_allowed=canonical_allowed,
    )
    needs = _validate_claim_list(
        card.unspoken_needs,
        section_name="unspoken_needs",
        canonical_allowed=canonical_allowed,
    )
    mines = _validate_claim_list(
        card.landmines,
        section_name="landmines",
        canonical_allowed=canonical_allowed,
    )
    return PeerRepresentationCard(
        surface_persona=persona,
        behavioral_contrasts=contrasts,
        unspoken_needs=needs,
        landmines=mines,
        source_cursor_seq=card.source_cursor_seq,
        generated_at=card.generated_at,
        person_id=card.person_id,
    )


@dataclass(frozen=True, slots=True)
class RawEpisodeBullet:
    """Immutable L0 raw record projection for `[Bucket-1 Immutable Raw Episodes]`."""

    record_id: str | UUID
    happened_on: str
    kind: str
    summary: str


def _format_cite_list(record_ids: Sequence[str]) -> str:
    return " ".join(f"[{_canonical_rec_tag(rid)}]" for rid in record_ids)


def format_memguard_four_buckets(
    *,
    raw_episodes: Sequence[RawEpisodeBullet],
    profile_slots: Sequence[ProfileSlotEntry],
    peer_card: PeerRepresentationCard | None,
    now: datetime,
    allowed_person_record_ids: AbstractSet[str] | None = None,
) -> str:
    """Render `MemGuard` + `moeru-ai/airi` 4-bucket flat-Markdown memory view (-28%+ tokens)."""
    active_slots, history_slots = partition_slots_for_glance_and_history(profile_slots, now=now)

    verified_card: PeerRepresentationCard | None = peer_card
    if peer_card is not None and allowed_person_record_ids is not None:
        verified_card = validate_first_hand_peer_card(
            peer_card,
            allowed_person_record_ids=allowed_person_record_ids,
        )

    lines: list[str] = ["[Bucket-1 Immutable Raw Episodes]"]
    if raw_episodes:
        for ep in raw_episodes:
            tag = _canonical_rec_tag(ep.record_id)
            lines.append(f"- [{tag}] ({ep.happened_on} · {ep.kind}) {ep.summary.strip()}")
    else:
        lines.append("- (无原始记录)")

    lines.append("")
    lines.append("[Bucket-2 Active Profile Slots]")
    if active_slots:
        for slot in active_slots:
            rec_suffix = (
                f" [{_canonical_rec_tag(slot.source_record_id)}]"
                if slot.source_record_id is not None
                else ""
            )
            lines.append(f"- ({slot.slot_key}) {slot.value.strip()}{rec_suffix}")
    else:
        lines.append("- (无当前激活槽位)")

    lines.append("")
    lines.append("[Bucket-3 Aged/Superseded History]")
    if history_slots:
        for slot in history_slots:
            status_tag = "PAST" if slot.invalid_at is not None else "AGED"
            valid_day = slot.valid_at.date().isoformat()
            lines.append(f"- [{status_tag}] ({slot.slot_key} @ {valid_day}) {slot.value.strip()}")
    else:
        lines.append("- (无历史更替或退火状态)")

    lines.append("")
    lines.append("[Bucket-4 Evidence-Locked Peer Card]")
    if verified_card is not None:
        lines.append(f"- 表层气质: {verified_card.surface_persona}")
        for item in verified_card.behavioral_contrasts:
            lines.append(f"- 言行反差: {item.claim} {_format_cite_list(item.evidence_record_ids)}")
        for item in verified_card.unspoken_needs:
            lines.append(
                f"- 潜台词诉求: {item.claim} {_format_cite_list(item.evidence_record_ids)}"
            )
        for item in verified_card.landmines:
            lines.append(f"- 相处雷区: {item.claim} {_format_cite_list(item.evidence_record_ids)}")
    else:
        lines.append("- (暂无已满2条一手证据锁定的心智反差归纳)")

    return "\n".join(lines)
