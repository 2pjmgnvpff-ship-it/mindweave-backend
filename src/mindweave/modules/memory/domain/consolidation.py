"""4-timestamp bi-temporal semantic consolidation & `0..K-1` integer index mapping (pure domain).

Clean-room synthesis adapted from:
- `getzep/graphiti` (`Apache-2.0`): 4-timestamp bi-temporal edge invalidation
  (`valid_at`, `invalid_at` on world-validity axis; `created_at`, `expired_at` on ledger axis).
- `mem0ai/mem0` (`Apache-2.0`): contiguous integer index (`0..K-1`) candidate mapping
  so small/fast LLMs output integer indices instead of hallucinating UUID strings.
- `memodb-io/memobase` (`Apache-2.0`): deterministic single-valued slot exclusivity
  (`career::employer`, `location::city`) and dietary safety conflict override.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from uuid import UUID

from mindweave.modules.memory.domain.bitemporal import (
    ExistingFactSnapshot,
    FactSupersessionPatch,
    NewFactCandidate,
    find_facts_to_supersede,
)
from mindweave.modules.memory.domain.profile_slots import (
    ProfileSlotKey,
    classify_fact_profile_slot,
    has_dietary_contraindication_conflict,
)
from mindweave.shared.enums import FactType, Polarity, TimeStatus


class ConsolidationAction(StrEnum):
    """Outcome action of 4-timestamp semantic slot consolidation."""

    ADD = "add"
    SUPERSEDE = "supersede"
    CONFLICT_HOLD = "conflict_hold"
    NOOP_DUPLICATE = "noop_duplicate"
    EXPIRE = "expire"


@dataclass(frozen=True, slots=True)
class IndexedFactCandidate:
    """Contiguous `0..K-1` integer-indexed active fact snapshot (zero UUID exposure to LLM)."""

    index: int
    fact_id: UUID
    fact_type: FactType
    polarity: Polarity
    slot_key: str | None
    content: str
    valid_at: datetime | None = None
    created_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class BiTemporalConsolidationPatch:
    """4-timestamp Graphiti-style bi-temporal supersession instruction."""

    superseded_fact_id: UUID
    superseded_by_id: UUID
    time_status: TimeStatus
    valid_at: datetime | None
    invalid_at: datetime
    created_at: datetime | None
    expired_at: datetime
    slot_key: str | None = None
    reason: str = "semantic_consolidation"

    def to_supersession_patch(self) -> FactSupersessionPatch:
        return FactSupersessionPatch(
            superseded_fact_id=self.superseded_fact_id,
            invalid_at=self.invalid_at,
            time_status=self.time_status,
            superseded_by_id=self.superseded_by_id,
        )


@dataclass(frozen=True, slots=True)
class SemanticConsolidationPlan:
    """Complete consolidation decision combining deterministic slot rules & integer-index patches."""

    action: ConsolidationAction
    slot_key: str | None
    patches: tuple[BiTemporalConsolidationPatch, ...]
    dietary_safety_conflicts: tuple[UUID, ...]
    indexed_candidates: tuple[IndexedFactCandidate, ...]
    prompt_candidates_block: str


def build_indexed_fact_candidates(
    existing_facts: Sequence[ExistingFactSnapshot],
    *,
    person_id: UUID | None = None,
    valid_at_map: Mapping[UUID, datetime] | None = None,
    created_at_map: Mapping[UUID, datetime] | None = None,
) -> list[IndexedFactCandidate]:
    """Assign contiguous `0..K-1` integer indices to active confirmed facts for a person."""
    candidates: list[IndexedFactCandidate] = []
    for snap in existing_facts:
        if not snap.is_active_confirmed:
            continue
        if person_id is not None and snap.person_id != person_id:
            continue
        slot_spec = classify_fact_profile_slot(
            snap.content,
            fact_type=snap.fact_type,
            polarity=snap.polarity,
        )
        candidates.append(
            IndexedFactCandidate(
                index=len(candidates),
                fact_id=snap.id,
                fact_type=snap.fact_type,
                polarity=snap.polarity,
                slot_key=slot_spec.slot_key if slot_spec is not None else None,
                content=snap.content.strip(),
                valid_at=valid_at_map.get(snap.id) if valid_at_map is not None else None,
                created_at=created_at_map.get(snap.id) if created_at_map is not None else None,
            )
        )
    return candidates


def format_indexed_candidates_for_prompt(candidates: Sequence[IndexedFactCandidate]) -> str:
    """Format `0..K-1` indexed candidates for LLM prompt input with ZERO raw UUID exposure."""
    if not candidates:
        return "(无既有激活事实)"
    lines: list[str] = []
    for cand in candidates:
        slot_label = cand.slot_key or cand.fact_type.value
        lines.append(f"[{cand.index}] ({slot_label}) {cand.content}")
    return "\n".join(lines)


def resolve_integer_supersession_patches(
    superseded_indices: Sequence[int],
    candidates: Sequence[IndexedFactCandidate] | Mapping[int, UUID],
    *,
    new_fact_id: UUID,
    now: datetime,
    effective_valid_at: datetime | None = None,
    reason: str = "llm_integer_index_supersession",
) -> list[BiTemporalConsolidationPatch]:
    """Resolve `0..K-1` integer indices back to verified `UUID` bi-temporal patches.

    Out-of-bounds, negative, boolean, or duplicate integer indices are safely ignored
    so small LLMs can never hallucinate or corrupt foreign UUIDs.
    """
    invalid_ts = effective_valid_at if effective_valid_at is not None else now
    cand_by_idx: dict[int, IndexedFactCandidate | UUID]
    if isinstance(candidates, Mapping):
        cand_by_idx = dict(candidates)
    else:
        cand_by_idx = {c.index: c for c in candidates}

    seen_fact_ids: set[UUID] = set()
    patches: list[BiTemporalConsolidationPatch] = []
    for raw_idx in superseded_indices:
        if isinstance(raw_idx, bool) or not isinstance(raw_idx, int):
            continue
        target = cand_by_idx.get(raw_idx)
        if target is None:
            continue
        if isinstance(target, UUID):
            fact_id = target
            valid_at = None
            created_at = None
            slot_key = None
        else:
            fact_id = target.fact_id
            valid_at = target.valid_at
            created_at = target.created_at
            slot_key = target.slot_key

        if fact_id == new_fact_id or fact_id in seen_fact_ids:
            continue
        seen_fact_ids.add(fact_id)
        patches.append(
            BiTemporalConsolidationPatch(
                superseded_fact_id=fact_id,
                superseded_by_id=new_fact_id,
                time_status=TimeStatus.PAST,
                valid_at=valid_at,
                invalid_at=invalid_ts,
                created_at=created_at,
                expired_at=now,
                slot_key=slot_key,
                reason=reason,
            )
        )
    return patches


def evaluate_consolidation_plan(
    existing_active: Sequence[ExistingFactSnapshot],
    candidate: NewFactCandidate,
    *,
    now: datetime,
    llm_superseded_indices: Sequence[int] = (),
    effective_valid_at: datetime | None = None,
    existing_valid_at_map: Mapping[UUID, datetime] | None = None,
    existing_created_at_map: Mapping[UUID, datetime] | None = None,
) -> SemanticConsolidationPlan:
    """Evaluate 4-timestamp semantic consolidation combining deterministic slot & medical rules with `0..K-1` LLM indices."""
    if candidate.new_fact_id is None:
        raise ValueError("NewFactCandidate.new_fact_id is required for semantic consolidation.")

    invalid_ts = effective_valid_at if effective_valid_at is not None else now
    cand_slot = classify_fact_profile_slot(
        candidate.content,
        fact_type=candidate.fact_type,
        polarity=candidate.polarity,
    )
    cand_slot_key = cand_slot.slot_key if cand_slot is not None else None

    indexed = build_indexed_fact_candidates(
        existing_active,
        person_id=candidate.person_id,
        valid_at_map=existing_valid_at_map,
        created_at_map=existing_created_at_map,
    )
    prompt_block = format_indexed_candidates_for_prompt(indexed)
    indexed_by_id = {item.fact_id: item for item in indexed}

    # Check exact normalized duplicate first
    norm_cand = "".join(candidate.content.strip().lower().split())
    for item in indexed:
        if (
            "".join(item.content.lower().split()) == norm_cand
            and item.fact_type == candidate.fact_type
            and item.polarity == candidate.polarity
        ):
            return SemanticConsolidationPlan(
                action=ConsolidationAction.NOOP_DUPLICATE,
                slot_key=cand_slot_key,
                patches=(),
                dietary_safety_conflicts=(),
                indexed_candidates=tuple(indexed),
                prompt_candidates_block=prompt_block,
            )

    patches_by_id: dict[UUID, BiTemporalConsolidationPatch] = {}
    dietary_conflicts: list[UUID] = []

    # 1. Medical / dietary contraindication check (e.g., "爱吃生腌海鲜" + "查出痛风禁高嘌呤")
    is_dietary_restriction = (
        cand_slot_key == ProfileSlotKey.DIETARY_ALLERGY.value
        or candidate.fact_type is FactType.TABOO
    )
    if is_dietary_restriction:
        for item in indexed:
            if item.fact_id == candidate.new_fact_id:
                continue
            if has_dietary_contraindication_conflict(item.content, candidate.content):
                dietary_conflicts.append(item.fact_id)
                patches_by_id[item.fact_id] = BiTemporalConsolidationPatch(
                    superseded_fact_id=item.fact_id,
                    superseded_by_id=candidate.new_fact_id,
                    time_status=TimeStatus.PAST,
                    valid_at=item.valid_at,
                    invalid_at=invalid_ts,
                    created_at=item.created_at,
                    expired_at=now,
                    slot_key=item.slot_key or ProfileSlotKey.DIETARY_PREFERENCE.value,
                    reason="dietary_contraindication_supersession",
                )

    # 2. Deterministic single-valued slot exclusivity & bi-temporal polarity/topic rules
    bt_patches = find_facts_to_supersede(existing_active, candidate, now=invalid_ts)
    for bt in bt_patches:
        if bt.superseded_fact_id in patches_by_id:
            continue
        meta = indexed_by_id.get(bt.superseded_fact_id)
        slot_reason = (
            "exclusive_slot_supersession"
            if (cand_slot is not None and cand_slot.is_single_valued_exclusive)
            else "bitemporal_topic_or_polarity_supersession"
        )
        patches_by_id[bt.superseded_fact_id] = BiTemporalConsolidationPatch(
            superseded_fact_id=bt.superseded_fact_id,
            superseded_by_id=candidate.new_fact_id,
            time_status=TimeStatus.PAST,
            valid_at=meta.valid_at if meta is not None else None,
            invalid_at=invalid_ts,
            created_at=meta.created_at if meta is not None else None,
            expired_at=now,
            slot_key=(meta.slot_key if meta is not None else None) or cand_slot_key,
            reason=slot_reason,
        )

    # 3. Merge validated 0..K-1 integer index patches from Organ-1 LLM
    if llm_superseded_indices:
        llm_patches = resolve_integer_supersession_patches(
            llm_superseded_indices,
            indexed,
            new_fact_id=candidate.new_fact_id,
            now=now,
            effective_valid_at=invalid_ts,
        )
        for lp in llm_patches:
            patches_by_id.setdefault(lp.superseded_fact_id, lp)

    ordered_patches = tuple(patches_by_id.values())
    action = ConsolidationAction.SUPERSEDE if ordered_patches else ConsolidationAction.ADD
    return SemanticConsolidationPlan(
        action=action,
        slot_key=cand_slot_key,
        patches=ordered_patches,
        dietary_safety_conflicts=tuple(dietary_conflicts),
        indexed_candidates=tuple(indexed),
        prompt_candidates_block=prompt_block,
    )


def plan_semantic_consolidation(
    existing_active: Sequence[ExistingFactSnapshot],
    candidate: NewFactCandidate,
    *,
    now: datetime,
    llm_superseded_indices: Sequence[int] = (),
    effective_valid_at: datetime | None = None,
    existing_valid_at_map: Mapping[UUID, datetime] | None = None,
    existing_created_at_map: Mapping[UUID, datetime] | None = None,
) -> list[BiTemporalConsolidationPatch]:
    """Return 4-timestamp bi-temporal supersession patches for `candidate`."""
    plan = evaluate_consolidation_plan(
        existing_active,
        candidate,
        now=now,
        llm_superseded_indices=llm_superseded_indices,
        effective_valid_at=effective_valid_at,
        existing_valid_at_map=existing_valid_at_map,
        existing_created_at_map=existing_created_at_map,
    )
    return list(plan.patches)
