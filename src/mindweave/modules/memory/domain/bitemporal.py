"""Bi-temporal fact supersession and polarity-flip detection (pure domain, zero IO).

Enforces history preservation: when a newly confirmed fact contradicts or updates
an existing active `confirmed` fact on the same `(user_id, person_id, fact_type)`
(or across `preference` <-> `taboo` polarity reversal or single-valued exclusive
profile slots like `career::employer` / `location::city`), the old fact is NEVER
overwritten in place. Instead it receives:
- `invalid_at = now`
- `time_status = TimeStatus.PAST` ("past")
- `superseded_by_id = new_fact_id`

Uses a static read-only `rjieba.Jieba()` POS tagger (`tag()`) with ZERO global
dictionary mutation (`rjieba.add_word` is strictly forbidden to prevent tenant bleed).
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime
from typing import Final
from uuid import UUID

import rjieba

from mindweave.modules.memory.domain.profile_slots import (
    classify_fact_profile_slot,
    has_dietary_contraindication_conflict,
)
from mindweave.shared.enums import FactStatus, FactType, Polarity, TimeStatus

# Static read-only Rust Jieba instance: NEVER call `.add_word(...)` with tenant data!
_STATIC_TAGGER: Final[rjieba.Jieba] = rjieba.Jieba()

_MEANINGFUL_POS_PREFIXES: tuple[str, ...] = ("n", "vn", "eng")

# Compact carrier/auxiliary verbs & sentiment predicates excluded from topic noun tokens
_CARRIER_PREDICATES: frozenset[str] = frozenset(
    {
        "喜欢",
        "不喜欢",
        "偏爱",
        "超爱",
        "最爱",
        "讨厌",
        "最讨厌",
        "最恨",
        "厌恶",
        "反感",
        "害怕",
        "过敏",
        "忌口",
        "严禁",
        "禁止",
        "爱",
        "吃",
        "喝",
        "点",
        "碰",
        "闻",
        "沾",
        "爱吃",
        "爱喝",
        "不吃",
        "不喝",
        "不能",
        "能",
        "能吃",
        "能喝",
        "想",
        "要",
        "想要",
        "想吃",
        "想喝",
        "是",
        "有",
        "在",
        "去",
        "到",
        "做",
        "当",
        "改",
        "改喝",
        "改吃",
        "改成",
        "换",
        "换成",
        "戒",
        "戒了",
        "戒掉",
        "更正",
        "更新",
        "变",
        "变了",
        "查出",
        "禁高",
        "跳槽",
        "入职",
        "搬去",
        "搬到",
        "常驻",
        "定居",
    }
)

_CARRIER_PREFIXES: tuple[str, ...] = (
    "不喜欢吃",
    "不喜欢喝",
    "喜欢吃",
    "喜欢喝",
    "不爱吃",
    "不爱喝",
    "爱吃",
    "爱喝",
    "不吃",
    "不喝",
    "改吃",
    "改喝",
)

_EXPLICIT_UPDATE_MARKERS: tuple[str, ...] = (
    "不再",
    "戒掉",
    "戒了",
    "改喝",
    "改吃",
    "改成",
    "换成",
    "更正",
    "更新",
    "变了",
    "不喝",
    "不吃",
    "不用",
    "取消",
    "推迟",
    "改期",
    "改到",
    "跳槽",
    "搬去",
    "搬到",
)

_ASCII_WORD_RE: Final[re.Pattern[str]] = re.compile(r"[a-z][a-z0-9_]+")
_CJK_ONLY_RE: Final[re.Pattern[str]] = re.compile(r"^[\u4e00-\u9fff]+$")


@dataclass(frozen=True, slots=True)
class ExistingFactSnapshot:
    """Immutable view of an existing fact for pure bi-temporal evaluation."""

    id: UUID
    user_id: UUID
    person_id: UUID
    fact_type: FactType
    polarity: Polarity
    content: str
    status: FactStatus = FactStatus.CONFIRMED
    invalid_at: datetime | None = None
    trigger_date: date | None = None
    capture_id: UUID | None = None

    @property
    def is_active_confirmed(self) -> bool:
        return self.status is FactStatus.CONFIRMED and self.invalid_at is None


@dataclass(frozen=True, slots=True)
class NewFactCandidate:
    """Incoming fact being evaluated for polarity flip or bi-temporal supersession."""

    user_id: UUID
    person_id: UUID
    fact_type: FactType
    polarity: Polarity
    content: str
    new_fact_id: UUID | None = None
    trigger_date: date | None = None
    explicit_supersedes_id: UUID | None = None
    capture_id: UUID | None = None


@dataclass(frozen=True, slots=True)
class FactSupersessionPatch:
    """Deterministic mutation instructions for an invalidated historical fact."""

    superseded_fact_id: UUID
    invalid_at: datetime
    time_status: TimeStatus
    superseded_by_id: UUID


def _normalize_tagged_cjk_token(word: str, pos: str) -> str:
    if word in _CARRIER_PREDICATES:
        return ""
    is_meaningful = pos.startswith(_MEANINGFUL_POS_PREFIXES) or pos == "v"
    if not is_meaningful:
        return ""
    cleaned = word
    for prefix in _CARRIER_PREFIXES:
        if cleaned.startswith(prefix) and len(cleaned) > len(prefix):
            cleaned = cleaned[len(prefix) :]
            break
    if cleaned in _CARRIER_PREDICATES or not _CJK_ONLY_RE.match(cleaned):
        return ""
    return cleaned


def extract_topic_tokens(text: str) -> set[str]:
    """Extract meaningful topic tokens via GIL-free `rjieba` POS tagging (`n*`, `vn`, `nz`, `eng`, `v`)."""
    cleaned = text.strip().lower()
    if not cleaned:
        return set()

    tokens: set[str] = set(_ASCII_WORD_RE.findall(cleaned))
    single_cjk_buf: list[tuple[str, str]] = []
    fallback_single_nouns: set[str] = set()

    def _flush_single_buf() -> None:
        if not single_cjk_buf:
            return
        chars = [ch for ch, _ in single_cjk_buf]
        first_pos = single_cjk_buf[0][1]
        single_cjk_buf.clear()
        joined = "".join(chars)
        if joined in _CARRIER_PREDICATES:
            return
        if len(joined) == 1:
            if first_pos.startswith("n") and joined not in "哈啊呢吧呀嘛哦":
                fallback_single_nouns.add(joined)
        elif len(joined) == 2:
            tokens.add(joined)
        else:
            for idx in range(len(joined) - 1):
                bg = joined[idx : idx + 2]
                if bg not in _CARRIER_PREDICATES:
                    tokens.add(bg)

    for raw_word, pos in _STATIC_TAGGER.tag(cleaned):
        word = raw_word.strip()
        if not word:
            _flush_single_buf()
            continue
        if word.isascii():
            _flush_single_buf()
            if len(word) >= 2 and any(ch.isalpha() for ch in word):
                tokens.add(word)
            continue

        norm_cjk = _normalize_tagged_cjk_token(word, pos)
        if not norm_cjk:
            _flush_single_buf()
            continue

        if len(norm_cjk) == 1:
            single_cjk_buf.append((norm_cjk, pos))
        else:
            _flush_single_buf()
            tokens.add(norm_cjk)

    _flush_single_buf()
    if not tokens and fallback_single_nouns:
        return fallback_single_nouns
    return tokens


def has_explicit_update_marker(text: str) -> bool:
    return any(marker in text for marker in _EXPLICIT_UPDATE_MARKERS)


def _types_can_contradict(a: FactType, b: FactType) -> bool:
    if a == b:
        return True
    return {a, b} == {FactType.PREFERENCE, FactType.TABOO}


def _effective_polarity(fact_type: FactType, polarity: Polarity, content: str) -> Polarity:
    if fact_type is FactType.TABOO:
        return Polarity.NEGATIVE
    if polarity is not Polarity.NEUTRAL:
        return polarity
    neg_cues = (
        "不吃",
        "不喝",
        "不喜欢",
        "讨厌",
        "过敏",
        "痛风",
        "禁",
        "忌",
        "严禁",
        "最恨",
        "不再",
        "戒",
    )
    if any(cue in content for cue in neg_cues):
        return Polarity.NEGATIVE
    pos_cues = ("喜欢", "偏爱", "超爱", "最爱", "爱吃", "爱喝", "想要", "想吃")
    if any(cue in content for cue in pos_cues):
        return Polarity.POSITIVE
    return Polarity.NEUTRAL


def is_polar_opposite(
    existing: ExistingFactSnapshot,
    candidate: NewFactCandidate,
) -> bool:
    """Return True when candidate reverses sentiment/taboo polarity or triggers dietary contraindication."""
    if existing.user_id != candidate.user_id or existing.person_id != candidate.person_id:
        return False
    if not existing.is_active_confirmed:
        return False
    if existing.capture_id is not None and existing.capture_id == candidate.capture_id:
        return False
    if not _types_can_contradict(existing.fact_type, candidate.fact_type):
        return False

    pol_old = _effective_polarity(existing.fact_type, existing.polarity, existing.content)
    pol_new = _effective_polarity(candidate.fact_type, candidate.polarity, candidate.content)

    # Check zero-overlap medical/dietary contraindications (e.g., "爱吃生腌海鲜" -> "查出痛风禁高嘌呤")
    if pol_old is Polarity.POSITIVE and pol_new is Polarity.NEGATIVE:
        if has_dietary_contraindication_conflict(existing.content, candidate.content):
            return True

    tokens_old = extract_topic_tokens(existing.content)
    tokens_new = extract_topic_tokens(candidate.content)
    if not tokens_old or not tokens_new or tokens_old.isdisjoint(tokens_new):
        return False

    return (pol_old is Polarity.POSITIVE and pol_new is Polarity.NEGATIVE) or (
        pol_old is Polarity.NEGATIVE and pol_new is Polarity.POSITIVE
    )


def detect_polarity_flip(
    existing_facts: Sequence[ExistingFactSnapshot],
    candidate: NewFactCandidate,
) -> bool:
    """Check whether `candidate` flips polarity against any active confirmed fact."""
    return any(is_polar_opposite(existing, candidate) for existing in existing_facts)


def find_facts_to_supersede(
    existing_facts: Sequence[ExistingFactSnapshot],
    candidate: NewFactCandidate,
    *,
    now: datetime,
) -> list[FactSupersessionPatch]:
    """Identify active confirmed facts superseded by `candidate` and build patches."""
    if candidate.new_fact_id is None:
        raise ValueError("NewFactCandidate.new_fact_id is required to build supersession patches")

    tokens_new = extract_topic_tokens(candidate.content)
    explicit_update = has_explicit_update_marker(candidate.content)
    cand_slot = classify_fact_profile_slot(
        candidate.content,
        fact_type=candidate.fact_type,
        polarity=candidate.polarity,
    )
    patches: list[FactSupersessionPatch] = []

    for existing in existing_facts:
        if existing.id == candidate.new_fact_id:
            continue
        if existing.user_id != candidate.user_id or existing.person_id != candidate.person_id:
            continue
        if not existing.is_active_confirmed:
            continue
        if (
            candidate.explicit_supersedes_id is None
            and existing.capture_id is not None
            and existing.capture_id == candidate.capture_id
        ):
            continue

        should_supersede = False

        if candidate.explicit_supersedes_id is not None and (
            existing.id == candidate.explicit_supersedes_id
        ):
            should_supersede = True
        elif is_polar_opposite(existing, candidate):
            should_supersede = True
        elif cand_slot is not None and cand_slot.is_single_valued_exclusive:
            existing_slot = classify_fact_profile_slot(
                existing.content,
                fact_type=existing.fact_type,
                polarity=existing.polarity,
            )
            if (
                existing_slot is not None
                and existing_slot.slot_key == cand_slot.slot_key
                and existing.content.strip() != candidate.content.strip()
            ):
                should_supersede = True

        if not should_supersede and existing.fact_type == candidate.fact_type:
            tokens_old = extract_topic_tokens(existing.content)
            has_topic_overlap = bool(tokens_old and tokens_new and (tokens_old & tokens_new))
            if has_topic_overlap:
                if explicit_update:
                    should_supersede = True
                elif (
                    existing.fact_type is FactType.DATE
                    and existing.content.strip() != candidate.content.strip()
                ):
                    should_supersede = True
                elif (
                    existing.fact_type is FactType.DATE
                    and existing.trigger_date != candidate.trigger_date
                    and candidate.trigger_date is not None
                ):
                    should_supersede = True

        if should_supersede:
            patches.append(
                FactSupersessionPatch(
                    superseded_fact_id=existing.id,
                    invalid_at=now,
                    time_status=TimeStatus.PAST,
                    superseded_by_id=candidate.new_fact_id,
                )
            )

    return patches
