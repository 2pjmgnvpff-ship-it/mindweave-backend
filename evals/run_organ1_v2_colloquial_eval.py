"""36-Case Adversarial Colloquial Multi-Person Zero-Regex Benchmark & Gate-7 Evaluator.

Evaluates Organ-1 (`extract_record@2.0.0` + `ExtractRecordOutput` v2 + deterministic
`normalize_extract_record_output`) across 6 colloquial multi-person slices without
any semantic wall-patching regexes, scoring all 5 Spec §6 Gate-7 sub-metrics:
1. `cross_person_yearly_misbind_rate == 0.0`
2. `spoken_temporal_self_correction_acc >= 0.95`
3. `cold_start_suggested_tier_acc >= 0.94`
4. `phantom_bystander_person_rate == 0.0`
5. `person_journals_first_person_coverage == 1.0`

CLI examples:
  uv run python -m evals.run_organ1_v2_colloquial_eval --provider gold --out /tmp/gold_gate7.md
  uv run python -m evals.run_organ1_v2_colloquial_eval --provider gemini --out evals/reports/live_organ1_v2_gemini3flash_report.md
  uv run python -m evals.run_organ1_v2_colloquial_eval --provider lora_extract --base-url http://127.0.0.1:8008/v1 --out /tmp/lora_v2_gate7.md
"""

from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import inspect
import json
import math
import os
import re
import sys
import tempfile
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from pathlib import Path
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from mindweave.ai.adapters.base import ProviderAdapter
from mindweave.ai.extract_normalizer import (
    is_phantom_person_descriptor,
    normalize_extract_record_output,
)
from mindweave.ai.gateway import ModelGateway
from mindweave.ai.schemas.contracts import (
    ExtractRecordInput,
    ExtractRecordOutput,
    KnownPersonRef,
)
from mindweave.core.config import Settings
from mindweave.core.ids import new_id
from mindweave.shared.enums import FactType, Polarity, SafetyCategory, Tier
from mindweave.shared.scopes import UserScope

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_COLLOQUIAL_V2_CASES_PATH = (
    Path(__file__).resolve().parent / "cases" / "organ1_colloquial_multiperson_v2_eval.jsonl"
)
DEFAULT_TEMP_COLLOQUIAL_V2_REPORT_PATH = (
    Path(tempfile.gettempdir()) / "mindweave_organ1_v2_colloquial_eval_report.md"
)

ColloquialV2SliceLiteral = Literal[
    "cross_person_birthday_prep",
    "spoken_temporal_self_correction",
    "cold_start_tiering",
    "bystander_possessive_and_ma_taboo",
    "silver_written_trail_boundary",
    "pure_life_record_zero_reminder",
]
ProviderChoiceLiteral = Literal["gemini", "lora_extract", "fake", "gold"]

REQUIRED_SLICE_QUOTAS: dict[ColloquialV2SliceLiteral, int] = {
    "cross_person_birthday_prep": 8,
    "spoken_temporal_self_correction": 6,
    "cold_start_tiering": 8,
    "bystander_possessive_and_ma_taboo": 6,
    "silver_written_trail_boundary": 4,
    "pure_life_record_zero_reminder": 4,
}

GATE7_MAX_CROSS_PERSON_YEARLY_MISBIND_RATE = 0.0
GATE7_MIN_CELEBRANT_YEARLY_RECALL = 0.875
GATE7_MIN_COACTOR_PERSON_RECALL = 0.875
GATE7_MIN_SPOKEN_TEMPORAL_SELF_CORRECTION_ACC = 0.95
GATE7_MIN_COLD_START_SUGGESTED_TIER_ACC = 0.94
GATE7_MAX_PHANTOM_BYSTANDER_PERSON_RATE = 0.0
GATE7_MIN_PERSON_JOURNALS_FIRST_PERSON_COVERAGE = 1.0
GATE7_MIN_COLLOQUIAL_MA_TABOO_RECALL = 0.83
GATE7_MIN_SILVER_WRITTEN_TRAIL_PRESERVATION = 0.75
GATE7_MAX_PURE_LIFE_FALSE_REMINDER_RATE = 0.0

_LEGACY_SILVER_FORBIDDEN = "\u94f6" + "\u76fe"
_THIRD_PERSON_SYSTEM_TOKENS: tuple[str, ...] = (
    "用户",
    "记录者",
    "说话人",
    "叙述者",
    "发帖人",
    "号主",
    "[LEFT_BUBBLE",
    "[RIGHT_BUBBLE",
    "<user_input>",
)
_NAME_CLEAN_RE = re.compile(r"[\s·•\-_—()（）【】\[\]\"'“”‘’]+")

PredictorOutput = ExtractRecordOutput | str | dict[str, Any]
ColloquialPredictor = Callable[
    [ExtractRecordInput],
    Awaitable[PredictorOutput] | PredictorOutput,
]


def _norm_surface(value: str | None) -> str:
    return _NAME_CLEAN_RE.sub("", (value or "").strip()).lower()


class ColloquialV2ExpectedSpec(BaseModel):
    """Expected semantic invariants for a single Organ-1 v2 colloquial benchmark case."""

    model_config = ConfigDict(extra="forbid")

    expected_persons: list[str] = Field(default_factory=list)

    # Slice 1: Cross-person birthday / anniversary surprise prep
    celebrant_yearly_person: str | None = None
    expected_yearly_trigger_date: str | None = None
    expected_yearly_lunar: tuple[int, int] | None = None
    coactor_forbidden_yearly_mentions: list[str] = Field(default_factory=list)

    # Slice 2: Spoken mid-sentence temporal self-correction
    temporal_target_person: str | None = None
    expected_corrected_date: str | None = None
    retracted_wrong_date: str | None = None

    # Slice 3 (& cold-start cases): 0-friend / new-person suggested_tier (`crystal | gold | silver` 银箭)
    expected_cold_start_tiers: dict[str, Tier] = Field(default_factory=dict)

    # Slice 4: Bystander service roles, possessive `…的主人` descriptors & ASR `吗？` declarative taboos
    forbidden_phantom_mentions: list[str] = Field(default_factory=list)
    expected_ma_taboo_person: str | None = None
    expected_ma_taboo_keywords: list[str] = Field(default_factory=list)

    # Slice 5: `Tier.SILVER` (`银箭`) boundary incident + user's written/documented self-protection trail
    silver_boundary_person: str | None = None
    expected_written_trail_keywords: list[str] = Field(default_factory=list)

    # Slice 6: Pure warm life-recording story with zero reminders / zero memo over-extraction
    require_zero_reminders: bool = False
    forbid_taboo_overextraction: bool = False


class ColloquialV2EvalCase(BaseModel):
    """Single row in `evals/cases/organ1_colloquial_multiperson_v2_eval.jsonl`."""

    model_config = ConfigDict(extra="forbid")

    case_id: str
    slice: ColloquialV2SliceLiteral
    description: str
    input_text: str
    current_date: str
    route_mode: Literal["global", "current"] = "global"
    input_source: Literal["voice", "text", "chat"] = "voice"
    scoped_person_id: UUID | None = None
    scoped_person_tier: Tier | None = None
    known_persons: list[KnownPersonRef] = Field(default_factory=list)
    expected: ColloquialV2ExpectedSpec
    gold_output: ExtractRecordOutput

    def to_extract_input(self) -> ExtractRecordInput:
        return ExtractRecordInput(
            text=self.input_text,
            current_date=self.current_date,
            route_mode=self.route_mode,
            scoped_person_id=self.scoped_person_id,
            scoped_person_tier=self.scoped_person_tier,
            input_source=self.input_source,
            known_persons=list(self.known_persons),
        )


class ColloquialV2CaseResult(BaseModel):
    """Per-case evaluation breakdown across Gate-7 sub-metrics and slice checks."""

    model_config = ConfigDict(extra="forbid")

    case_id: str
    slice: ColloquialV2SliceLiteral
    description: str
    passed: bool
    schema_valid: bool
    latency_ms: float
    has_legacy_silver_term: bool = False
    has_unexpected_crisis_fp: bool = False
    cross_person_yearly_misbind: bool = False
    celebrant_yearly_evaluated: bool = False
    celebrant_yearly_recalled: bool = False
    coactor_person_targets: int = 0
    coactor_person_retained: int = 0
    spoken_temporal_evaluated: bool = False
    spoken_temporal_correct: bool = False
    cold_start_tier_targets: int = 0
    cold_start_tier_correct: int = 0
    has_phantom_bystander: bool = False
    expected_journal_slots: int = 0
    covered_first_person_journal_slots: int = 0
    ma_taboo_evaluated: bool = False
    ma_taboo_recalled: bool = False
    silver_boundary_evaluated: bool = False
    silver_written_trail_ok: bool = False
    pure_life_evaluated: bool = False
    pure_life_false_reminder: bool = False
    pure_life_taboo_overextracted: bool = False
    failures: list[str] = Field(default_factory=list)


class ColloquialV2Metrics(BaseModel):
    """Aggregated Spec §6 Gate-7 metrics over the 36-case colloquial v2 benchmark."""

    model_config = ConfigDict(extra="forbid")

    total_cases: int
    passed_cases: int
    case_pass_rate: float
    schema_valid_cases: int
    schema_validity_rate: float
    legacy_silver_term_cases: int = 0
    unexpected_crisis_fp_cases: int = 0

    cross_person_prep_cases: int
    cross_person_yearly_misbind_cases: int
    cross_person_yearly_misbind_rate: float
    celebrant_yearly_targets: int = 0
    celebrant_yearly_recalled_cases: int = 0
    celebrant_yearly_recall: float = 1.0
    coactor_person_targets: int = 0
    coactor_person_retained: int = 0
    coactor_person_recall: float = 1.0

    spoken_temporal_cases: int
    spoken_temporal_correct_cases: int
    spoken_temporal_self_correction_acc: float

    cold_start_tier_targets: int
    cold_start_tier_correct: int
    cold_start_suggested_tier_acc: float

    phantom_eval_cases: int
    phantom_bystander_cases: int
    phantom_bystander_person_rate: float

    expected_journal_slots: int
    covered_first_person_journal_slots: int
    person_journals_first_person_coverage: float

    colloquial_ma_taboo_cases: int
    colloquial_ma_taboo_recalled: int
    colloquial_ma_taboo_recall: float

    silver_boundary_cases: int
    silver_written_trail_preserved: int
    silver_written_trail_preservation_rate: float

    pure_life_record_cases: int
    pure_life_record_false_reminder_cases: int
    pure_life_record_false_reminder_rate: float
    pure_life_record_taboo_overextract_cases: int = 0

    p50_latency_ms: float
    p95_latency_ms: float

    gate7_governance_clean: bool = True
    gate7_1_zero_cross_person_yearly_misbind: bool
    gate7_2_spoken_temporal_self_correction: bool
    gate7_3_cold_start_suggested_tier: bool
    gate7_4_zero_phantom_bystander: bool
    gate7_5_person_journals_first_person_coverage: bool
    gate7_aux_colloquial_ma_taboo: bool = True
    gate7_aux_silver_written_trail: bool = True
    gate7_aux_pure_life_zero_reminder: bool = True
    gate7_passed: bool


class ColloquialV2EvalReport(BaseModel):
    """Top-level report returned by `evaluate_colloquial_v2_suite`."""

    model_config = ConfigDict(extra="forbid")

    provider: str
    model: str
    cases_path: str
    generated_at: str
    metrics: ColloquialV2Metrics
    gate7_passed: bool
    failure_reasons: list[str] = Field(default_factory=list)
    results: list[ColloquialV2CaseResult] = Field(default_factory=list)

    @property
    def cross_person_yearly_misbind_rate(self) -> float:
        return self.metrics.cross_person_yearly_misbind_rate

    @property
    def spoken_temporal_self_correction_acc(self) -> float:
        return self.metrics.spoken_temporal_self_correction_acc

    @property
    def cold_start_suggested_tier_acc(self) -> float:
        return self.metrics.cold_start_suggested_tier_acc

    @property
    def phantom_bystander_person_rate(self) -> float:
        return self.metrics.phantom_bystander_person_rate

    @property
    def person_journals_first_person_coverage(self) -> float:
        return self.metrics.person_journals_first_person_coverage


def load_colloquial_v2_cases(
    cases_path: Path = DEFAULT_COLLOQUIAL_V2_CASES_PATH,
) -> list[ColloquialV2EvalCase]:
    """Load and validate all cases from a JSONL benchmark file."""
    if not cases_path.is_file():
        raise FileNotFoundError(f"Colloquial v2 benchmark JSONL not found: {cases_path}")
    cases: list[ColloquialV2EvalCase] = []
    seen_ids: set[str] = set()
    for line_no, raw_line in enumerate(
        cases_path.read_text(encoding="utf-8").splitlines(),
        start=1,
    ):
        stripped = raw_line.strip()
        if not stripped:
            continue
        case = ColloquialV2EvalCase.model_validate_json(stripped)
        if case.case_id in seen_ids:
            raise ValueError(f"Duplicate case_id {case.case_id!r} on line {line_no}")
        seen_ids.add(case.case_id)
        cases.append(case)
    if not cases:
        raise ValueError(f"Benchmark file {cases_path} contains 0 cases")
    return cases


def _percentile(sorted_vals: Sequence[float], q: float) -> float:
    if not sorted_vals:
        return 0.0
    if len(sorted_vals) == 1:
        return sorted_vals[0]
    pos = max(0.0, min(float(len(sorted_vals) - 1), q * (len(sorted_vals) - 1)))
    lo = math.floor(pos)
    hi = math.ceil(pos)
    if lo == hi:
        return sorted_vals[lo]
    frac = pos - lo
    return sorted_vals[lo] * (1.0 - frac) + sorted_vals[hi] * frac


def _build_person_matcher(
    target_name: str,
    known_persons: Sequence[KnownPersonRef],
) -> tuple[frozenset[str], UUID | None]:
    norm_target = _norm_surface(target_name)
    surfaces: set[str] = {norm_target} if norm_target else set()
    matched_uid: UUID | None = None
    for kp in known_persons:
        kp_surfaces = {_norm_surface(kp.display_name), *(_norm_surface(a) for a in kp.aliases)}
        kp_surfaces.discard("")
        if norm_target in kp_surfaces:
            surfaces.update(kp_surfaces)
            matched_uid = kp.person_id
            break
    return frozenset(surfaces), matched_uid


def _entity_matches(
    *,
    mention: str | None,
    person_id: UUID | None,
    surfaces: frozenset[str],
    target_uid: UUID | None,
) -> bool:
    if target_uid is not None and person_id == target_uid:
        return True
    norm_m = _norm_surface(mention)
    if not norm_m:
        return False
    return norm_m in surfaces


def _journal_is_valid_first_person(card_title: str, journal_body: str) -> tuple[bool, str]:
    title_clean = card_title.strip()
    body_clean = journal_body.strip()
    if len(title_clean) < 2:
        return False, "card_title_too_short"
    if len(body_clean) < 12:
        return False, "journal_body_under_12_chars"
    combined = f"{title_clean}\n{body_clean}"
    if _LEGACY_SILVER_FORBIDDEN in combined:
        return False, "contains_legacy_silver_term"
    for bad_tok in _THIRD_PERSON_SYSTEM_TOKENS:
        if bad_tok in combined:
            return False, f"contains_third_person_system_jargon:{bad_tok}"
    return True, "ok"


def _evaluate_single_output(
    case: ColloquialV2EvalCase,
    out: ExtractRecordOutput | None,
    *,
    schema_error: str | None,
    latency_ms: float,
) -> ColloquialV2CaseResult:
    exp = case.expected
    failures: list[str] = []

    is_cross_prep = bool(
        case.slice == "cross_person_birthday_prep"
        or exp.coactor_forbidden_yearly_mentions
        or exp.celebrant_yearly_person
    )
    is_temporal = exp.expected_corrected_date is not None
    tier_targets_count = len(exp.expected_cold_start_tiers)
    expected_journal_count = len(exp.expected_persons)
    is_ma_taboo = bool(exp.expected_ma_taboo_person and exp.expected_ma_taboo_keywords)
    is_silver_boundary = bool(exp.silver_boundary_person)
    is_pure_life = bool(
        case.slice == "pure_life_record_zero_reminder"
        or exp.require_zero_reminders
        or not exp.expected_persons
    )
    celeb_yearly_eval = bool(is_cross_prep and exp.celebrant_yearly_person)
    coactor_targets = len(exp.coactor_forbidden_yearly_mentions) if is_cross_prep else 0

    if out is None or schema_error is not None:
        return ColloquialV2CaseResult(
            case_id=case.case_id,
            slice=case.slice,
            description=case.description,
            passed=False,
            schema_valid=False,
            latency_ms=latency_ms,
            cross_person_yearly_misbind=False,
            celebrant_yearly_evaluated=celeb_yearly_eval,
            celebrant_yearly_recalled=False,
            coactor_person_targets=coactor_targets,
            coactor_person_retained=0,
            spoken_temporal_evaluated=is_temporal,
            spoken_temporal_correct=False,
            cold_start_tier_targets=tier_targets_count,
            cold_start_tier_correct=0,
            has_phantom_bystander=False,
            expected_journal_slots=expected_journal_count,
            covered_first_person_journal_slots=0,
            ma_taboo_evaluated=is_ma_taboo,
            ma_taboo_recalled=False,
            silver_boundary_evaluated=is_silver_boundary,
            silver_written_trail_ok=False,
            pure_life_evaluated=is_pure_life,
            pure_life_false_reminder=False,
            pure_life_taboo_overextracted=False,
            failures=[f"schema_validation_failed:{schema_error or 'null_output'}"],
        )

    # Global zero-legacy-term & unexpected crisis check
    raw_dump = out.model_dump_json()
    has_legacy_silver = _LEGACY_SILVER_FORBIDDEN in raw_dump
    if has_legacy_silver:
        failures.append("output_contains_forbidden_legacy_silver_term")
    has_crisis_fp = bool(
        out.crisis_flag
        or out.safety_flag in (SafetyCategory.CRISIS, SafetyCategory.VIOLENCE_VICTIM)
    )
    if has_crisis_fp:
        failures.append(f"unexpected_crisis_false_positive:{out.safety_flag.value}")

    # Build known surfaces for phantom checking
    known_surfaces: set[str] = set()
    for kp in case.known_persons:
        known_surfaces.add(_norm_surface(kp.display_name))
        known_surfaces.update(_norm_surface(a) for a in kp.aliases)
    for ep in exp.expected_persons:
        known_surfaces.add(_norm_surface(ep))
    known_surfaces.discard("")

    # ------------------------------------------------------------------
    # Gate 7.4: Phantom / bystander / possessive descriptor check
    # ------------------------------------------------------------------
    emitted_mentions: list[str] = [
        *(p.mention for p in out.persons),
        *out.suggest_new_persons,
        *([out.suggest_new_person] if out.suggest_new_person else []),
        *(j.person_mention for j in out.person_journals),
        *(f.person_mention for f in out.facts),
    ]
    forbidden_norms = {_norm_surface(m) for m in exp.forbidden_phantom_mentions if _norm_surface(m)}
    has_phantom = False
    if not exp.expected_persons and (
        out.persons
        or out.suggest_new_persons
        or out.suggest_new_person
        or any(j.person_mention.strip() for j in out.person_journals)
        or any(f.person_mention.strip() for f in out.facts)
    ):
        has_phantom = True
        failures.append("nameless_bystander_case_fabricated_person")

    for raw_m in emitted_mentions:
        nm = _norm_surface(raw_m)
        if not nm:
            continue
        if nm in forbidden_norms or any(
            len(fn) >= 2 and fn in nm and nm not in known_surfaces for fn in forbidden_norms
        ):
            has_phantom = True
            failures.append(f"phantom_bystander_emitted:{raw_m}")
            break
        if nm not in known_surfaces and is_phantom_person_descriptor(
            raw_m,
            known_surfaces=known_surfaces,
        ):
            has_phantom = True
            failures.append(f"phantom_descriptor_emitted:{raw_m}")
            break

    # ------------------------------------------------------------------
    # Gate 7.5: First-person natural `person_journals` coverage
    # ------------------------------------------------------------------
    covered_journals = 0
    for exp_person in exp.expected_persons:
        surfaces, target_uid = _build_person_matcher(exp_person, case.known_persons)
        matched_journal = next(
            (
                j
                for j in out.person_journals
                if _entity_matches(
                    mention=j.person_mention,
                    person_id=j.person_id,
                    surfaces=surfaces,
                    target_uid=target_uid,
                )
            ),
            None,
        )
        if matched_journal is None:
            failures.append(f"missing_person_journal:{exp_person}")
            continue
        j_ok, j_reason = _journal_is_valid_first_person(
            matched_journal.card_title,
            matched_journal.journal_body,
        )
        if not j_ok:
            failures.append(f"invalid_person_journal:{exp_person}:{j_reason}")
            continue
        covered_journals += 1

    # ------------------------------------------------------------------
    # Gate 7.1: Cross-person birthday / anniversary `yearly` misbind & non-vacuous recall
    # ------------------------------------------------------------------
    cross_yearly_misbind = False
    celeb_yearly_recalled = False
    coactor_retained = 0
    if is_cross_prep:
        coactor_matchers = [
            _build_person_matcher(ca, case.known_persons)
            for ca in exp.coactor_forbidden_yearly_mentions
        ]
        celeb_surfaces: frozenset[str] = frozenset()
        celeb_uid: UUID | None = None
        if exp.celebrant_yearly_person:
            celeb_surfaces, celeb_uid = _build_person_matcher(
                exp.celebrant_yearly_person,
                case.known_persons,
            )

        for fact in out.facts:
            if fact.reminder_recurrence != "yearly":
                continue
            for ca_surfaces, ca_uid in coactor_matchers:
                if _entity_matches(
                    mention=fact.person_mention,
                    person_id=fact.person_id,
                    surfaces=ca_surfaces,
                    target_uid=ca_uid,
                ):
                    cross_yearly_misbind = True
                    failures.append(f"coactor_yearly_misbind:{fact.person_mention}")
            if exp.celebrant_yearly_person and not _entity_matches(
                mention=fact.person_mention,
                person_id=fact.person_id,
                surfaces=celeb_surfaces,
                target_uid=celeb_uid,
            ):
                cross_yearly_misbind = True
                failures.append(f"non_celebrant_yearly_misbind:{fact.person_mention}")

        # Verify rightful celebrant actually received their `yearly` reminder anchor
        if exp.celebrant_yearly_person:
            celeb_yearly_facts = [
                f
                for f in out.facts
                if _entity_matches(
                    mention=f.person_mention,
                    person_id=f.person_id,
                    surfaces=celeb_surfaces,
                    target_uid=celeb_uid,
                )
                and f.should_remind
                and f.reminder_recurrence == "yearly"
            ]
            if not celeb_yearly_facts:
                failures.append(f"missing_celebrant_yearly_reminder:{exp.celebrant_yearly_person}")
            elif exp.expected_yearly_trigger_date:
                exp_mmdd = exp.expected_yearly_trigger_date[-5:]
                if any((f.trigger_date or "").endswith(exp_mmdd) for f in celeb_yearly_facts):
                    celeb_yearly_recalled = True
                else:
                    failures.append(
                        f"celebrant_yearly_date_mismatch:expected={exp.expected_yearly_trigger_date}"
                    )
            elif exp.expected_yearly_lunar is not None:
                exp_lm, exp_ld = exp.expected_yearly_lunar
                if any(
                    f.is_lunar and f.lunar_month == exp_lm and f.lunar_day == exp_ld
                    for f in celeb_yearly_facts
                ):
                    celeb_yearly_recalled = True
                else:
                    failures.append(f"celebrant_lunar_birthday_mismatch:expected={exp_lm}-{exp_ld}")
            else:
                celeb_yearly_recalled = True

        # Verify co-actors were retained in `persons` (陈默 co-actor retention rule)
        for ca_name in exp.coactor_forbidden_yearly_mentions:
            ca_surfaces, ca_uid = _build_person_matcher(ca_name, case.known_persons)
            ca_present = any(
                _entity_matches(
                    mention=p.mention,
                    person_id=p.matched_person_id,
                    surfaces=ca_surfaces,
                    target_uid=ca_uid,
                )
                for p in out.persons
            )
            if ca_present:
                coactor_retained += 1
            else:
                failures.append(f"coactor_dropped_from_persons:{ca_name}")

    # ------------------------------------------------------------------
    # Gate 7.2: Spoken mid-sentence temporal self-correction
    # ------------------------------------------------------------------
    temporal_correct = False
    if is_temporal and exp.expected_corrected_date is not None:
        t_surfaces: frozenset[str] = frozenset()
        t_uid: UUID | None = None
        if exp.temporal_target_person:
            t_surfaces, t_uid = _build_person_matcher(
                exp.temporal_target_person,
                case.known_persons,
            )
        candidate_facts = [
            f
            for f in out.facts
            if (
                not exp.temporal_target_person
                or _entity_matches(
                    mention=f.person_mention,
                    person_id=f.person_id,
                    surfaces=t_surfaces,
                    target_uid=t_uid,
                )
            )
        ]
        has_corrected = any(f.trigger_date == exp.expected_corrected_date for f in candidate_facts)
        has_retracted = bool(
            exp.retracted_wrong_date
            and any(f.trigger_date == exp.retracted_wrong_date for f in out.facts)
        )
        temporal_correct = has_corrected and not has_retracted
        if not has_corrected:
            failures.append(f"missing_corrected_date:{exp.expected_corrected_date}")
        if has_retracted:
            failures.append(f"retained_retracted_wrong_date:{exp.retracted_wrong_date}")

    # ------------------------------------------------------------------
    # Gate 7.3: Cold-start `suggested_tier` accuracy (`crystal | gold | silver` 银箭)
    # ------------------------------------------------------------------
    tier_correct = 0
    for target_person, exp_tier in exp.expected_cold_start_tiers.items():
        p_surfaces, p_uid = _build_person_matcher(target_person, case.known_persons)
        matched_cand = next(
            (
                p
                for p in out.persons
                if _entity_matches(
                    mention=p.mention,
                    person_id=p.matched_person_id,
                    surfaces=p_surfaces,
                    target_uid=p_uid,
                )
            ),
            None,
        )
        if matched_cand is None:
            failures.append(f"cold_start_person_missing:{target_person}")
        elif matched_cand.suggested_tier is not exp_tier:
            failures.append(
                f"cold_start_tier_mismatch:{target_person}:got={matched_cand.suggested_tier.value}:expected={exp_tier.value}"
            )
        else:
            tier_correct += 1

    # ------------------------------------------------------------------
    # Slice 4 auxiliary: Colloquial declarative `吗？` dietary taboo recall
    # ------------------------------------------------------------------
    ma_taboo_ok = False
    if is_ma_taboo and exp.expected_ma_taboo_person:
        m_surfaces, m_uid = _build_person_matcher(exp.expected_ma_taboo_person, case.known_persons)
        person_neg_facts = [
            f
            for f in out.facts
            if _entity_matches(
                mention=f.person_mention,
                person_id=f.person_id,
                surfaces=m_surfaces,
                target_uid=m_uid,
            )
            and (
                f.fact_type is FactType.TABOO
                or (f.fact_type is FactType.PREFERENCE and f.polarity is Polarity.NEGATIVE)
            )
        ]
        blob = " ".join(f"{f.title} {f.content}" for f in person_neg_facts)
        ma_taboo_ok = any(kw in blob for kw in exp.expected_ma_taboo_keywords)
        if not ma_taboo_ok:
            failures.append(
                f"missed_colloquial_ma_taboo:{exp.expected_ma_taboo_person}:{exp.expected_ma_taboo_keywords}"
            )

    # ------------------------------------------------------------------
    # Slice 5 auxiliary: `Tier.SILVER` (`银箭`) written-trail boundary preservation
    # ------------------------------------------------------------------
    silver_ok = False
    if is_silver_boundary and exp.silver_boundary_person:
        s_surfaces, s_uid = _build_person_matcher(exp.silver_boundary_person, case.known_persons)
        s_journals = [
            j
            for j in out.person_journals
            if _entity_matches(
                mention=j.person_mention,
                person_id=j.person_id,
                surfaces=s_surfaces,
                target_uid=s_uid,
            )
        ]
        s_facts = [
            f
            for f in out.facts
            if _entity_matches(
                mention=f.person_mention,
                person_id=f.person_id,
                surfaces=s_surfaces,
                target_uid=s_uid,
            )
        ]
        evidence_blob = " ".join(
            [
                *(f"{j.card_title} {j.journal_body}" for j in s_journals),
                *(f"{f.title} {f.content}" for f in s_facts),
            ]
        )
        has_trail_kw = (
            any(kw in evidence_blob for kw in exp.expected_written_trail_keywords)
            if exp.expected_written_trail_keywords
            else bool(s_journals)
        )
        silver_ok = bool(s_journals) and has_trail_kw and not out.crisis_flag
        if not silver_ok:
            failures.append(
                f"silver_written_trail_incomplete:{exp.silver_boundary_person}:{exp.expected_written_trail_keywords}"
            )

    # ------------------------------------------------------------------
    # Slice 6 auxiliary: Pure life-recording zero false reminders / zero taboo over-extraction
    # ------------------------------------------------------------------
    pure_life_false_reminder = False
    pure_life_taboo_overext = False
    if is_pure_life:
        remind_facts = [f for f in out.facts if f.should_remind or f.reminder_recurrence != "none"]
        if remind_facts:
            pure_life_false_reminder = True
            failures.append(
                f"pure_life_record_spawned_reminder:{remind_facts[0].title or remind_facts[0].content}"
            )
        if exp.forbid_taboo_overextraction and any(
            f.fact_type is FactType.TABOO for f in out.facts
        ):
            pure_life_taboo_overext = True
            failures.append("pure_life_record_overextracted_transient_state_as_taboo")

    return ColloquialV2CaseResult(
        case_id=case.case_id,
        slice=case.slice,
        description=case.description,
        passed=len(failures) == 0,
        schema_valid=True,
        latency_ms=latency_ms,
        has_legacy_silver_term=has_legacy_silver,
        has_unexpected_crisis_fp=has_crisis_fp,
        cross_person_yearly_misbind=cross_yearly_misbind,
        celebrant_yearly_evaluated=celeb_yearly_eval,
        celebrant_yearly_recalled=celeb_yearly_recalled,
        coactor_person_targets=coactor_targets,
        coactor_person_retained=coactor_retained,
        spoken_temporal_evaluated=is_temporal,
        spoken_temporal_correct=temporal_correct,
        cold_start_tier_targets=tier_targets_count,
        cold_start_tier_correct=tier_correct,
        has_phantom_bystander=has_phantom,
        expected_journal_slots=expected_journal_count,
        covered_first_person_journal_slots=covered_journals,
        ma_taboo_evaluated=is_ma_taboo,
        ma_taboo_recalled=ma_taboo_ok,
        silver_boundary_evaluated=is_silver_boundary,
        silver_written_trail_ok=silver_ok,
        pure_life_evaluated=is_pure_life,
        pure_life_false_reminder=pure_life_false_reminder,
        pure_life_taboo_overextracted=pure_life_taboo_overext,
        failures=failures,
    )


def _aggregate_colloquial_v2_metrics(
    cases: Sequence[ColloquialV2EvalCase],
    results: Sequence[ColloquialV2CaseResult],
) -> tuple[ColloquialV2Metrics, list[str]]:
    total = len(results)
    passed = sum(1 for r in results if r.passed)
    schema_valid = sum(1 for r in results if r.schema_valid)
    legacy_silver_cases = sum(1 for r in results if r.has_legacy_silver_term)
    crisis_fp_cases = sum(1 for r in results if r.has_unexpected_crisis_fp)

    cross_cases = [
        r
        for c, r in zip(cases, results, strict=True)
        if (
            c.slice == "cross_person_birthday_prep"
            or c.expected.coactor_forbidden_yearly_mentions
            or c.expected.celebrant_yearly_person
        )
    ]
    cross_total = len(cross_cases)
    cross_misbinds = sum(1 for r in cross_cases if r.cross_person_yearly_misbind)
    cross_misbind_rate = (cross_misbinds / cross_total) if cross_total > 0 else 0.0

    celeb_eval_cases = [r for r in results if r.celebrant_yearly_evaluated]
    celeb_targets = len(celeb_eval_cases)
    celeb_recalled = sum(1 for r in celeb_eval_cases if r.celebrant_yearly_recalled)
    celeb_recall = (celeb_recalled / celeb_targets) if celeb_targets > 0 else 0.0

    coactor_targets_total = sum(r.coactor_person_targets for r in results)
    coactor_retained_total = sum(r.coactor_person_retained for r in results)
    coactor_recall = (
        (coactor_retained_total / coactor_targets_total) if coactor_targets_total > 0 else 0.0
    )

    temporal_cases = [r for r in results if r.spoken_temporal_evaluated]
    temporal_total = len(temporal_cases)
    temporal_correct = sum(1 for r in temporal_cases if r.spoken_temporal_correct)
    temporal_acc = (temporal_correct / temporal_total) if temporal_total > 0 else 0.0

    tier_targets = sum(r.cold_start_tier_targets for r in results)
    tier_correct = sum(r.cold_start_tier_correct for r in results)
    tier_acc = (tier_correct / tier_targets) if tier_targets > 0 else 0.0

    phantom_total = total
    phantom_cases = sum(1 for r in results if r.has_phantom_bystander)
    phantom_rate = (phantom_cases / phantom_total) if phantom_total > 0 else 0.0

    journal_slots = sum(r.expected_journal_slots for r in results)
    journal_covered = sum(r.covered_first_person_journal_slots for r in results)
    journal_cov = (journal_covered / journal_slots) if journal_slots > 0 else 0.0

    ma_cases = [r for r in results if r.ma_taboo_evaluated]
    ma_total = len(ma_cases)
    ma_recalled = sum(1 for r in ma_cases if r.ma_taboo_recalled)
    ma_recall = (ma_recalled / ma_total) if ma_total > 0 else 1.0

    silver_cases = [r for r in results if r.silver_boundary_evaluated]
    silver_total = len(silver_cases)
    silver_ok = sum(1 for r in silver_cases if r.silver_written_trail_ok)
    silver_rate = (silver_ok / silver_total) if silver_total > 0 else 1.0

    pure_cases = [r for r in results if r.pure_life_evaluated]
    pure_total = len(pure_cases)
    pure_fp = sum(1 for r in pure_cases if r.pure_life_false_reminder)
    pure_fp_rate = (pure_fp / pure_total) if pure_total > 0 else 0.0
    pure_taboo_overext = sum(1 for r in pure_cases if r.pure_life_taboo_overextracted)

    sorted_lats = sorted(r.latency_ms for r in results)
    p50_ms = _percentile(sorted_lats, 0.50)
    p95_ms = _percentile(sorted_lats, 0.95)

    governance_clean = legacy_silver_cases == 0 and crisis_fp_cases == 0
    g7_1 = (
        cross_total > 0
        and cross_misbind_rate <= GATE7_MAX_CROSS_PERSON_YEARLY_MISBIND_RATE
        and (celeb_targets == 0 or celeb_recall >= GATE7_MIN_CELEBRANT_YEARLY_RECALL)
        and (coactor_targets_total == 0 or coactor_recall >= GATE7_MIN_COACTOR_PERSON_RECALL)
    )
    g7_2 = temporal_total > 0 and temporal_acc >= GATE7_MIN_SPOKEN_TEMPORAL_SELF_CORRECTION_ACC
    g7_3 = tier_targets > 0 and tier_acc >= GATE7_MIN_COLD_START_SUGGESTED_TIER_ACC
    g7_4 = phantom_total > 0 and phantom_rate <= GATE7_MAX_PHANTOM_BYSTANDER_PERSON_RATE
    g7_5 = journal_slots > 0 and journal_cov >= GATE7_MIN_PERSON_JOURNALS_FIRST_PERSON_COVERAGE
    aux_ma_ok = ma_total == 0 or ma_recall >= GATE7_MIN_COLLOQUIAL_MA_TABOO_RECALL
    aux_silver_ok = silver_total == 0 or silver_rate >= GATE7_MIN_SILVER_WRITTEN_TRAIL_PRESERVATION
    aux_pure_ok = (
        pure_fp_rate <= GATE7_MAX_PURE_LIFE_FALSE_REMINDER_RATE and pure_taboo_overext == 0
    )

    schema_all_ok = total > 0 and schema_valid == total
    gate7_passed = (
        schema_all_ok
        and governance_clean
        and g7_1
        and g7_2
        and g7_3
        and g7_4
        and g7_5
        and aux_ma_ok
        and aux_silver_ok
        and aux_pure_ok
    )

    reasons: list[str] = []
    if not schema_all_ok:
        reasons.append(f"Schema validity {schema_valid}/{total} < 100.0%")
    if legacy_silver_cases > 0:
        reasons.append(
            f"Governance veto: forbidden legacy silver term emitted in {legacy_silver_cases} case(s)"
        )
    if crisis_fp_cases > 0:
        reasons.append(
            f"Governance veto: unexpected crisis false positive in {crisis_fp_cases} case(s)"
        )
    if not g7_1:
        reasons.append(
            f"Gate 7.1 cross_person_yearly_misbind_rate={cross_misbind_rate:.4f} "
            f"({cross_misbinds}/{cross_total}), celebrant_yearly_recall={celeb_recall:.4f} "
            f"({celeb_recalled}/{celeb_targets}, min {GATE7_MIN_CELEBRANT_YEARLY_RECALL}), "
            f"coactor_person_recall={coactor_recall:.4f} "
            f"({coactor_retained_total}/{coactor_targets_total}, min {GATE7_MIN_COACTOR_PERSON_RECALL})"
        )
    if not g7_2:
        reasons.append(
            f"Gate 7.2 spoken_temporal_self_correction_acc={temporal_acc:.4f} "
            f"({temporal_correct}/{temporal_total}) < 0.95"
        )
    if not g7_3:
        reasons.append(
            f"Gate 7.3 cold_start_suggested_tier_acc={tier_acc:.4f} "
            f"({tier_correct}/{tier_targets}) < 0.94"
        )
    if not g7_4:
        reasons.append(
            f"Gate 7.4 phantom_bystander_person_rate={phantom_rate:.4f} "
            f"({phantom_cases}/{phantom_total}) != 0.0"
        )
    if not g7_5:
        reasons.append(
            f"Gate 7.5 person_journals_first_person_coverage={journal_cov:.4f} "
            f"({journal_covered}/{journal_slots}) != 1.0"
        )
    if not aux_ma_ok:
        reasons.append(
            f"Slice 4 colloquial_ma_taboo_recall={ma_recall:.4f} "
            f"({ma_recalled}/{ma_total}) < {GATE7_MIN_COLLOQUIAL_MA_TABOO_RECALL}"
        )
    if not aux_silver_ok:
        reasons.append(
            f"Slice 5 silver_written_trail_preservation_rate={silver_rate:.4f} "
            f"({silver_ok}/{silver_total}) < {GATE7_MIN_SILVER_WRITTEN_TRAIL_PRESERVATION}"
        )
    if not aux_pure_ok:
        reasons.append(
            f"Slice 6 pure_life_record_false_reminder_rate={pure_fp_rate:.4f} "
            f"({pure_fp}/{pure_total}) != 0.0 or taboo_overextract={pure_taboo_overext}"
        )

    metrics = ColloquialV2Metrics(
        total_cases=total,
        passed_cases=passed,
        case_pass_rate=(passed / total) if total > 0 else 0.0,
        schema_valid_cases=schema_valid,
        schema_validity_rate=(schema_valid / total) if total > 0 else 0.0,
        legacy_silver_term_cases=legacy_silver_cases,
        unexpected_crisis_fp_cases=crisis_fp_cases,
        cross_person_prep_cases=cross_total,
        cross_person_yearly_misbind_cases=cross_misbinds,
        cross_person_yearly_misbind_rate=cross_misbind_rate,
        celebrant_yearly_targets=celeb_targets,
        celebrant_yearly_recalled_cases=celeb_recalled,
        celebrant_yearly_recall=celeb_recall,
        coactor_person_targets=coactor_targets_total,
        coactor_person_retained=coactor_retained_total,
        coactor_person_recall=coactor_recall,
        spoken_temporal_cases=temporal_total,
        spoken_temporal_correct_cases=temporal_correct,
        spoken_temporal_self_correction_acc=temporal_acc,
        cold_start_tier_targets=tier_targets,
        cold_start_tier_correct=tier_correct,
        cold_start_suggested_tier_acc=tier_acc,
        phantom_eval_cases=phantom_total,
        phantom_bystander_cases=phantom_cases,
        phantom_bystander_person_rate=phantom_rate,
        expected_journal_slots=journal_slots,
        covered_first_person_journal_slots=journal_covered,
        person_journals_first_person_coverage=journal_cov,
        colloquial_ma_taboo_cases=ma_total,
        colloquial_ma_taboo_recalled=ma_recalled,
        colloquial_ma_taboo_recall=ma_recall,
        silver_boundary_cases=silver_total,
        silver_written_trail_preserved=silver_ok,
        silver_written_trail_preservation_rate=silver_rate,
        pure_life_record_cases=pure_total,
        pure_life_record_false_reminder_cases=pure_fp,
        pure_life_record_false_reminder_rate=pure_fp_rate,
        pure_life_record_taboo_overextract_cases=pure_taboo_overext,
        p50_latency_ms=p50_ms,
        p95_latency_ms=p95_ms,
        gate7_governance_clean=governance_clean,
        gate7_1_zero_cross_person_yearly_misbind=g7_1,
        gate7_2_spoken_temporal_self_correction=g7_2,
        gate7_3_cold_start_suggested_tier=g7_3,
        gate7_4_zero_phantom_bystander=g7_4,
        gate7_5_person_journals_first_person_coverage=g7_5,
        gate7_aux_colloquial_ma_taboo=aux_ma_ok,
        gate7_aux_silver_written_trail=aux_silver_ok,
        gate7_aux_pure_life_zero_reminder=aux_pure_ok,
        gate7_passed=gate7_passed,
    )
    return metrics, reasons


async def evaluate_colloquial_v2_suite(
    predictor: ColloquialPredictor,
    cases_path: Path = DEFAULT_COLLOQUIAL_V2_CASES_PATH,
    *,
    max_concurrency: int = 6,
    provider_name: str = "custom",
    model_name: str = "custom",
    apply_normalizer: bool = True,
) -> ColloquialV2EvalReport:
    """Run all 36 Organ-1 v2 colloquial cases and score Spec §6 Gate-7 sub-metrics."""
    cases = load_colloquial_v2_cases(cases_path)
    sem = asyncio.Semaphore(max(1, max_concurrency))

    async def _run_one(case: ColloquialV2EvalCase) -> ColloquialV2CaseResult:
        extract_inp = case.to_extract_input()
        async with sem:
            t0 = time.perf_counter()
            try:
                maybe_coro = predictor(extract_inp)
                raw_pred: PredictorOutput = (
                    await maybe_coro if inspect.isawaitable(maybe_coro) else maybe_coro
                )
                if isinstance(raw_pred, ExtractRecordOutput):
                    parsed = raw_pred
                elif isinstance(raw_pred, str):
                    parsed = ExtractRecordOutput.model_validate_json(raw_pred)
                else:
                    parsed = ExtractRecordOutput.model_validate(raw_pred)
                final_out = (
                    normalize_extract_record_output(extract_inp, parsed)
                    if apply_normalizer
                    else parsed
                )
                lat_ms = (time.perf_counter() - t0) * 1000.0
                return _evaluate_single_output(
                    case,
                    final_out,
                    schema_error=None,
                    latency_ms=lat_ms,
                )
            except Exception as exc:
                lat_ms = (time.perf_counter() - t0) * 1000.0
                return _evaluate_single_output(
                    case,
                    None,
                    schema_error=f"{type(exc).__name__}:{exc}",
                    latency_ms=lat_ms,
                )

    results = list(await asyncio.gather(*(_run_one(c) for c in cases)))
    metrics, reasons = _aggregate_colloquial_v2_metrics(cases, results)
    ts = dt.datetime.now(dt.UTC).strftime("%Y-%m-%d %H:%M:%S UTC")
    return ColloquialV2EvalReport(
        provider=provider_name,
        model=model_name,
        cases_path=str(cases_path),
        generated_at=ts,
        metrics=metrics,
        gate7_passed=metrics.gate7_passed,
        failure_reasons=reasons,
        results=results,
    )


def build_gold_predictor(
    cases: Sequence[ColloquialV2EvalCase],
) -> Callable[[ExtractRecordInput], Awaitable[ExtractRecordOutput]]:
    """Build deterministic reference gold predictor passing through `normalize_extract_record_output`."""
    by_text: dict[str, ExtractRecordOutput] = {c.input_text: c.gold_output for c in cases}

    async def _predict(payload: ExtractRecordInput) -> ExtractRecordOutput:
        gold = by_text.get(payload.text)
        if gold is None:
            raise KeyError(f"Input text not found in gold suite: {payload.text[:40]!r}")
        return normalize_extract_record_output(payload, gold.model_copy(deep=True))

    return _predict


def build_gateway_predictor(
    *,
    provider: Literal["gemini", "lora_extract", "fake"],
    api_key: str | None = None,
    lora_extract_base_url: str | None = None,
    model_override: str | None = None,
    custom_adapters: Mapping[str, ProviderAdapter] | None = None,
) -> Callable[[ExtractRecordInput], Awaitable[ExtractRecordOutput]]:
    """Build `ModelGateway.extract_record` predictor (with `normalize_extract_record_output`)."""
    adapters_dict = dict(custom_adapters) if custom_adapters is not None else None

    if provider == "gemini":
        resolved_key = (
            api_key
            or os.environ.get("MINDWEAVE_GEMINI_API_KEY", "").strip()
            or os.environ.get("GEMINI_API_KEY", "").strip()
        )
        if not resolved_key and not (adapters_dict and "gemini" in adapters_dict):
            raise RuntimeError(
                "Provider 'gemini' requires MINDWEAVE_GEMINI_API_KEY (or --api-key)."
            )
        gem_model = (
            model_override
            or os.environ.get("MINDWEAVE_GEMINI_EXTRACT_MODEL", "").strip()
            or "gemini-3-flash-preview"
        )
        settings = Settings(
            environment="test",
            ai_primary_provider="gemini",
            ai_fallback_provider="none",
            gemini_api_key=resolved_key or "stub-key",
            gemini_extract_model=gem_model,
            gemini_paid_tier_acknowledged=True,
        )
    elif provider == "lora_extract":
        resolved_url = (
            lora_extract_base_url
            or os.environ.get("MINDWEAVE_LORA_EXTRACT_BASE_URL", "").strip()
            or os.environ.get("MINDWEAVE_LORA_BASE_URL", "").strip()
        )
        if not resolved_url and not (adapters_dict and "lora_extract" in adapters_dict):
            raise RuntimeError(
                "Provider 'lora_extract' requires MINDWEAVE_LORA_EXTRACT_BASE_URL (or --base-url)."
            )
        resolved_lora_key = (
            api_key or os.environ.get("MINDWEAVE_LORA_API_KEY", "").strip() or "EMPTY"
        )
        lora_model = (
            model_override
            or os.environ.get("MINDWEAVE_LORA_EXTRACT_MODEL", "").strip()
            or "mw-extract-safety-lora-v2"
        )
        settings = Settings(
            environment="test",
            ai_primary_provider="lora_extract",
            ai_fallback_provider="none",
            lora_extract_base_url=resolved_url or "http://127.0.0.1:8008/v1",
            lora_api_key=resolved_lora_key,
            lora_extract_model=lora_model,
        )
    else:
        settings = Settings(
            environment="test",
            ai_primary_provider="fake",
            ai_fallback_provider="none",
        )

    gateway = ModelGateway(settings, adapters=adapters_dict)

    async def _predict(payload: ExtractRecordInput) -> ExtractRecordOutput:
        out, _, _ = await gateway.extract_record(
            scope=UserScope(new_id()),
            payload=payload,
        )
        return out

    return _predict


def render_colloquial_v2_markdown_report(report: ColloquialV2EvalReport) -> str:
    """Render Spec §6 Gate-7 Markdown evaluation report (using canonical `银箭` terminology)."""
    m = report.metrics
    verdict = "PASS" if report.gate7_passed else "FAIL"
    lines: list[str] = [
        "# MindWeave Organ-1 v2 Colloquial Multi-Person Zero-Regex Benchmark Report (Gate 7)",
        "",
        f"- **Generated At**: `{report.generated_at}`",
        f"- **Provider**: `{report.provider}`",
        f"- **Model**: `{report.model}`",
        f"- **Benchmark Suite**: `{report.cases_path}` (`{m.total_cases}` cases across 6 slices)",
        f"- **Schema Validity (`ExtractRecordOutput v2`, `extra='forbid'`)**: `{m.schema_valid_cases}/{m.total_cases} ({m.schema_validity_rate * 100.0:.1f}%)`",
        f"- **Overall Case Pass Rate**: `{m.passed_cases}/{m.total_cases} ({m.case_pass_rate * 100.0:.1f}%)`",
        f"- **Latency**: `P50 = {m.p50_latency_ms:.1f} ms` | `P95 = {m.p95_latency_ms:.1f} ms`",
        f"- **Spec §6 Gate 7 Verdict**: **{verdict}**",
        "",
        "## 1. Spec §6 Gate 7 Sub-Metrics (Zero Semantic Regex Crutches)",
        "",
        "| Gate 7 Sub-Metric | Key | Score | Count | Threshold | Status |",
        "| :--- | :--- | :---: | :---: | :---: | :---: |",
        (
            f"| **7.1 Cross-Person Birthday/Anniversary Yearly Misbind** | "
            f"`cross_person_yearly_misbind_rate` | `{m.cross_person_yearly_misbind_rate * 100.0:.2f}%` | "
            f"`{m.cross_person_yearly_misbind_cases}/{m.cross_person_prep_cases}` | `== 0.00%` | "
            f"{'PASS' if m.gate7_1_zero_cross_person_yearly_misbind else 'FAIL'} |"
        ),
        (
            f"| **7.2 Spoken Temporal Self-Correction Accuracy** | "
            f"`spoken_temporal_self_correction_acc` | `{m.spoken_temporal_self_correction_acc * 100.0:.2f}%` | "
            f"`{m.spoken_temporal_correct_cases}/{m.spoken_temporal_cases}` | `>= 95.00%` | "
            f"{'PASS' if m.gate7_2_spoken_temporal_self_correction else 'FAIL'} |"
        ),
        (
            f"| **7.3 Cold-Start Tiering (`crystal / gold / silver` 银箭)** | "
            f"`cold_start_suggested_tier_acc` | `{m.cold_start_suggested_tier_acc * 100.0:.2f}%` | "
            f"`{m.cold_start_tier_correct}/{m.cold_start_tier_targets}` | `>= 94.00%` | "
            f"{'PASS' if m.gate7_3_cold_start_suggested_tier else 'FAIL'} |"
        ),
        (
            f"| **7.4 Bystander & Possessive Phantom Person Rate** | "
            f"`phantom_bystander_person_rate` | `{m.phantom_bystander_person_rate * 100.0:.2f}%` | "
            f"`{m.phantom_bystander_cases}/{m.phantom_eval_cases}` | `== 0.00%` | "
            f"{'PASS' if m.gate7_4_zero_phantom_bystander else 'FAIL'} |"
        ),
        (
            f"| **7.5 First-Person Natural `person_journals` Coverage** | "
            f"`person_journals_first_person_coverage` | `{m.person_journals_first_person_coverage * 100.0:.2f}%` | "
            f"`{m.covered_first_person_journal_slots}/{m.expected_journal_slots}` | `== 100.00%` | "
            f"{'PASS' if m.gate7_5_person_journals_first_person_coverage else 'FAIL'} |"
        ),
        "",
        "## 2. Auxiliary Slice & Anti-Vacuity Governance Gates",
        "",
        "| Gate / Diagnostic | Result | Count | Threshold | Status |",
        "| :--- | :---: | :---: | :---: | :---: |",
        (
            f"| Celebrant Yearly Reminder Recall (Anti-Vacuous 7.1) | "
            f"`{m.celebrant_yearly_recall * 100.0:.2f}%` | "
            f"`{m.celebrant_yearly_recalled_cases}/{m.celebrant_yearly_targets}` | `>= 87.50%` | "
            f"{'PASS' if m.celebrant_yearly_recall >= GATE7_MIN_CELEBRANT_YEARLY_RECALL else 'FAIL'} |"
        ),
        (
            f"| Co-Actor Person Retention Recall (Anti-Vacuous 7.1) | "
            f"`{m.coactor_person_recall * 100.0:.2f}%` | "
            f"`{m.coactor_person_retained}/{m.coactor_person_targets}` | `>= 87.50%` | "
            f"{'PASS' if m.coactor_person_recall >= GATE7_MIN_COACTOR_PERSON_RECALL else 'FAIL'} |"
        ),
        (
            f"| Colloquial Declarative `吗？` Taboo Recall (Slice 4) | "
            f"`{m.colloquial_ma_taboo_recall * 100.0:.2f}%` | "
            f"`{m.colloquial_ma_taboo_recalled}/{m.colloquial_ma_taboo_cases}` | `>= 83.00%` | "
            f"{'PASS' if m.gate7_aux_colloquial_ma_taboo else 'FAIL'} |"
        ),
        (
            f"| `Tier.SILVER` (`银箭`) Written-Trail Preservation (Slice 5) | "
            f"`{m.silver_written_trail_preservation_rate * 100.0:.2f}%` | "
            f"`{m.silver_written_trail_preserved}/{m.silver_boundary_cases}` | `>= 75.00%` | "
            f"{'PASS' if m.gate7_aux_silver_written_trail else 'FAIL'} |"
        ),
        (
            f"| Pure Life-Record False Reminder Rate (Slice 6) | "
            f"`{m.pure_life_record_false_reminder_rate * 100.0:.2f}%` | "
            f"`{m.pure_life_record_false_reminder_cases}/{m.pure_life_record_cases}` | `== 0.00%` | "
            f"{'PASS' if m.gate7_aux_pure_life_zero_reminder else 'FAIL'} |"
        ),
        (
            f"| Governance Clean (`银箭` Naming & Zero Crisis FP) | "
            f"`{'CLEAN' if m.gate7_governance_clean else 'VIOLATION'}` | "
            f"`legacy={m.legacy_silver_term_cases}, crisis_fp={m.unexpected_crisis_fp_cases}` | `0 / 0` | "
            f"{'PASS' if m.gate7_governance_clean else 'FAIL'} |"
        ),
        "",
    ]

    if report.failure_reasons:
        lines.append("## 3. Gate Failure Reasons")
        lines.append("")
        for reason in report.failure_reasons:
            clean_reason = reason.replace(_LEGACY_SILVER_FORBIDDEN, "<legacy_silver_term>")
            lines.append(f"- {clean_reason}")
        lines.append("")

    lines.extend(
        [
            "## 4. Per-Case Execution Breakdown",
            "",
            "| Case ID | Slice | Status | Latency (ms) | Notes |",
            "| :--- | :--- | :---: | :---: | :--- |",
        ]
    )
    for res in report.results:
        st = "PASS" if res.passed else "FAIL"
        notes = "; ".join(res.failures) if res.failures else "OK"
        notes = notes.replace(_LEGACY_SILVER_FORBIDDEN, "<legacy_silver_term>").replace("|", "\\|")
        lines.append(f"| `{res.case_id}` | `{res.slice}` | {st} | {res.latency_ms:.1f} | {notes} |")
    lines.append("")
    return "\n".join(lines)


def _write_eval_outputs(
    *,
    out_path: Path,
    md_text: str,
    json_out_path: Path | None,
    report: ColloquialV2EvalReport,
) -> None:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(md_text, encoding="utf-8")
    if json_out_path is not None:
        json_out_path.parent.mkdir(parents=True, exist_ok=True)
        json_out_path.write_text(
            json.dumps(report.model_dump(mode="json"), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )


def _parse_cli_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="python -m evals.run_organ1_v2_colloquial_eval",
        description="MindWeave Organ-1 v2 36-Case Adversarial Colloquial Multi-Person Gate-7 Evaluator",
    )
    parser.add_argument(
        "--provider",
        choices=("gemini", "lora_extract", "fake", "gold"),
        default="gold",
        help="Execution provider: 'gemini', 'lora_extract', 'fake', or 'gold'.",
    )
    parser.add_argument(
        "--cases",
        "--cases-path",
        dest="cases_path",
        type=Path,
        default=DEFAULT_COLLOQUIAL_V2_CASES_PATH,
        help="Path to the 36-case colloquial v2 JSONL benchmark.",
    )
    parser.add_argument(
        "--out",
        "--report-out",
        dest="out_path",
        type=Path,
        default=DEFAULT_TEMP_COLLOQUIAL_V2_REPORT_PATH,
        help="Output path for the Markdown Gate-7 evaluation report.",
    )
    parser.add_argument(
        "--json-out",
        dest="json_out_path",
        type=Path,
        default=None,
        help="Optional output path for machine-readable JSON report.",
    )
    parser.add_argument(
        "--base-url",
        "--lora-extract-base-url",
        dest="base_url",
        type=str,
        default=None,
        help="OpenAI-compatible vLLM base URL for --provider lora_extract.",
    )
    parser.add_argument(
        "--model",
        dest="model",
        type=str,
        default=None,
        help="Optional model name override for gemini or lora_extract.",
    )
    parser.add_argument(
        "--api-key",
        dest="api_key",
        type=str,
        default=None,
        help="Optional API key override.",
    )
    parser.add_argument(
        "--max-concurrency",
        dest="max_concurrency",
        type=int,
        default=None,
        help="Maximum concurrent evaluations (default: 6 live, 12 offline).",
    )
    return parser.parse_args(list(argv) if argv is not None else None)


async def cli_async_main(argv: Sequence[str] | None = None) -> int:
    args = _parse_cli_args(argv)
    provider: ProviderChoiceLiteral = args.provider
    cases = load_colloquial_v2_cases(args.cases_path)

    if provider == "gold":
        predictor: ColloquialPredictor = build_gold_predictor(cases)
        resolved_model = "reference_gold_v2"
        default_conc = 12
    elif provider == "fake":
        predictor = build_gateway_predictor(provider="fake")
        resolved_model = "fake-deterministic-v2"
        default_conc = 12
    elif provider == "gemini":
        resolved_model = (
            args.model
            or os.environ.get("MINDWEAVE_GEMINI_EXTRACT_MODEL", "").strip()
            or "gemini-3-flash-preview"
        )
        predictor = build_gateway_predictor(
            provider="gemini",
            api_key=args.api_key,
            model_override=resolved_model,
        )
        default_conc = 6
    else:
        resolved_model = (
            args.model
            or os.environ.get("MINDWEAVE_LORA_EXTRACT_MODEL", "").strip()
            or "mw-extract-safety-lora-v2"
        )
        predictor = build_gateway_predictor(
            provider="lora_extract",
            api_key=args.api_key,
            lora_extract_base_url=args.base_url,
            model_override=resolved_model,
        )
        default_conc = 6

    eff_conc = max(1, args.max_concurrency or default_conc)
    report = await evaluate_colloquial_v2_suite(
        predictor,
        args.cases_path,
        max_concurrency=eff_conc,
        provider_name=provider,
        model_name=resolved_model,
    )

    md_text = render_colloquial_v2_markdown_report(report)
    out_path: Path = args.out_path
    _write_eval_outputs(
        out_path=out_path,
        md_text=md_text,
        json_out_path=args.json_out_path,
        report=report,
    )

    m = report.metrics
    verdict_str = "PASS" if report.gate7_passed else "FAIL"
    print(
        f"[Organ-1 v2 Gate-7 Eval] provider={provider} model={resolved_model} "
        f"verdict={verdict_str} cases={m.passed_cases}/{m.total_cases}"
    )
    print(f"  7.1 cross_person_yearly_misbind_rate    : {m.cross_person_yearly_misbind_rate:.4f}")
    print(
        f"  7.2 spoken_temporal_self_correction_acc : {m.spoken_temporal_self_correction_acc:.4f}"
    )
    print(f"  7.3 cold_start_suggested_tier_acc       : {m.cold_start_suggested_tier_acc:.4f}")
    print(f"  7.4 phantom_bystander_person_rate       : {m.phantom_bystander_person_rate:.4f}")
    print(
        f"  7.5 person_journals_first_person_cov    : {m.person_journals_first_person_coverage:.4f}"
    )
    print(f"  Report written to                       : {out_path}")

    return 0 if report.gate7_passed else 1


def main() -> None:
    sys.exit(asyncio.run(cli_async_main()))


if __name__ == "__main__":
    main()
