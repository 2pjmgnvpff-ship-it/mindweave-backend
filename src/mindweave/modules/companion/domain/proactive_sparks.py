"""Low-interruption `ProactiveSpark` utility scorer & adaptive interruption bar (pure domain).

Adapted clean-room from Meta `Muse` `Ideas` feed & `HugoXK/lares` (`Apache-2.0`) `Hearth` utility
gate, paired with MindWeave's strict anti-memo-obsession & `Tier.SILVER` non-nagging vetoes.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

from mindweave.shared.enums import Tier

SparkKindLiteral = Literal["story_followup", "circle_reunion", "warm_milestone"]

_ALLOWED_SPARK_KINDS: frozenset[str] = frozenset(
    {"story_followup", "circle_reunion", "warm_milestone"}
)
_MIN_INTERRUPTION_BAR = 0.35
_MAX_INTERRUPTION_BAR = 0.90
_FEEDBACK_DELTAS: dict[str, float] = {
    "dismiss": 0.08,
    "engage": -0.04,
    "snooze": 0.02,
}


@dataclass(frozen=True, slots=True)
class SparkCandidate:
    """Candidate low-interruption relationship spark evaluated before persistence."""

    kind: SparkKindLiteral
    person_id: str | None
    circle_id: str | None
    tier: Tier
    is_pure_dietary_or_taboo_memo: bool
    relationship_gain: float
    story_continuity: float
    interruption_cost: float
    title: str
    body: str
    source_record_ids: tuple[str, ...]


def score_spark_utility(candidate: SparkCandidate) -> float:
    """Compute spark utility score; mathematically vetoes dietary nagging and `Tier.SILVER`."""
    if candidate.is_pure_dietary_or_taboo_memo or candidate.tier is Tier.SILVER:
        return 0.0
    if candidate.kind not in _ALLOWED_SPARK_KINDS:
        return 0.0
    raw = (
        0.55 * float(candidate.relationship_gain)
        + 0.45 * float(candidate.story_continuity)
        - 1.50 * float(candidate.interruption_cost)
    )
    return round(max(0.0, raw), 6)


def _is_in_quiet_hours(
    local_hour: int,
    *,
    quiet_start_hour: int,
    quiet_end_hour: int,
) -> bool:
    if not 0 <= local_hour <= 23:
        raise ValueError(f"local_hour must be in 0..23 (got {local_hour}).")
    start = quiet_start_hour % 24
    end = quiet_end_hour % 24
    if start == end:
        return False
    if start < end:
        return start <= local_hour < end
    return local_hour >= start or local_hour < end


def select_eligible_sparks(
    candidates: Sequence[SparkCandidate],
    *,
    user_bar: float = 0.55,
    local_hour: int,
    quiet_start_hour: int = 23,
    quiet_end_hour: int = 8,
    existing_open_today: int = 0,
    daily_cap: int = 2,
) -> list[tuple[SparkCandidate, float]]:
    """Select high-utility sparks outside quiet hours within the user's daily cap."""
    if _is_in_quiet_hours(
        local_hour,
        quiet_start_hour=quiet_start_hour,
        quiet_end_hour=quiet_end_hour,
    ):
        return []

    remaining_slots = max(0, int(daily_cap) - max(0, int(existing_open_today)))
    if remaining_slots == 0:
        return []

    scored: list[tuple[SparkCandidate, float]] = []
    for cand in candidates:
        if not cand.title.strip() or not cand.body.strip():
            continue
        utility = score_spark_utility(cand)
        if utility > 0.0 and utility >= user_bar:
            scored.append((cand, utility))

    scored.sort(key=lambda item: -item[1])
    return scored[:remaining_slots]


def adapt_interruption_bar(
    current_bar: float,
    feedback: Literal["engage", "dismiss", "snooze"],
) -> float:
    """Adjust `proactive_interruption_bar` from user feedback, clamped to `[0.35, 0.90]`."""
    if feedback not in _FEEDBACK_DELTAS:
        raise ValueError(f"Unsupported spark feedback action: {feedback!r}")
    updated = float(current_bar) + _FEEDBACK_DELTAS[feedback]
    clamped = min(_MAX_INTERRUPTION_BAR, max(_MIN_INTERRUPTION_BAR, updated))
    return round(clamped, 4)
