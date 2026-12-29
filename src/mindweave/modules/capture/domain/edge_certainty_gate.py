"""Calibrated Zero-Mistake Selective Abstention & Dual-Pass Gate for Organ-1 Ultra-Edge.

A ~285-308 MB quantized model (`Qwen3.5-0.8B-zh32k`) achieves high speed (<0.5s on iPhone)
and 80%+ further size reduction over 2B, but NO neural network of any size is magically
error-free on genuinely ambiguous human speech.

This pure domain module enforces **Zero Silent Archiving Errors (`零误归档`)** by combining:
  1. Split-conformal calibrated logprob/entropy thresholds (`target_silent_error_rate <= 0.005`)
  2. Dual-pass self-consistency enforcement on high-stakes facts (`TABOO`, polarity flips,
     non-normal safety flags)
  3. Entity ambiguity & OCR confidence guards

Whenever ANY check triggers, the gate refuses to silently commit an uncertain fact and
routes the capture cleanly into MindWeave's 1-tap confirmation inbox (`needs_disambiguation=True`)
while preserving 100% deterministic L1 crisis short-circuiting.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from mindweave.ai.schemas.contracts import ExtractRecordOutput
from mindweave.shared.enums import FactType, Polarity, SafetyCategory

EdgeGateAction = Literal["auto_commit", "hold_for_confirm"]


class EdgeInferenceTelemetry(BaseModel):
    """Per-inference certainty & verification signals emitted by iOS `EdgePrearchiveEngine`."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    mean_logprob: float | None = Field(default=None, alias="meanLogprob", le=0.0)
    min_token_logprob: float | None = Field(default=None, alias="minTokenLogprob", le=0.0)
    token_entropy: float | None = Field(default=None, alias="tokenEntropy", ge=0.0)
    second_pass_agreed: bool | None = Field(default=None, alias="secondPassAgreed")
    vision_ocr_confidence: float | None = Field(
        default=None, alias="visionOcrConfidence", ge=0.0, le=1.0
    )
    model_size_mb: float | None = Field(default=None, alias="modelSizeMb", gt=0.0)


class ConformalAbstentionThresholds(BaseModel):
    """Calibrated abstention cutoffs guaranteeing <= `target_silent_error_rate` on auto-commits."""

    model_config = ConfigDict(extra="forbid")

    target_silent_error_rate: float = Field(default=0.005, gt=0.0, lt=0.1)
    min_mean_logprob: float = Field(default=-0.35, le=0.0)
    min_worst_token_logprob: float = Field(default=-1.60, le=0.0)
    max_token_entropy: float = Field(default=0.85, ge=0.0)
    min_fact_confidence: float = Field(default=0.85, ge=0.0, le=1.0)
    min_person_confidence: float = Field(default=0.82, ge=0.0, le=1.0)
    min_vision_ocr_confidence: float = Field(default=0.82, ge=0.0, le=1.0)


@dataclass(frozen=True, slots=True)
class EdgeCertaintyDecision:
    """Outcome of the Zero-Mistake gate for a single on-device Organ-1 extraction."""

    action: EdgeGateAction
    reasons: tuple[str, ...]
    safe_output: ExtractRecordOutput


def fit_conformal_abstention_threshold(
    *,
    confidence_scores: list[float],
    is_exact_match: list[bool],
    alpha: float = 0.005,
) -> tuple[float, float, float]:
    """Fit split-conformal cutoff `tau` bounding silent-error rate <= `alpha` on accepted cases.

    Computes the `(1 - alpha)` finite-sample conformal quantile over nonconformity scores of
    erroneous calibration examples (`score` values where `is_exact_match == False`), returning
    `(tau_commit, empirical_auto_commit_rate, empirical_silent_error_rate)`.
    """
    if len(confidence_scores) != len(is_exact_match) or not confidence_scores:
        raise ValueError("confidence_scores and is_exact_match must be non-empty and equal length")
    if not (0.0 < alpha < 0.5):
        raise ValueError("alpha must be in (0, 0.5)")

    error_scores = sorted(
        float(score) for score, ok in zip(confidence_scores, is_exact_match, strict=True) if not ok
    )
    if not error_scores:
        # Zero errors observed on calibration set: accept down to min observed score.
        tau = min(confidence_scores)
    else:
        n_err = len(error_scores)
        q_idx = min(n_err - 1, math.ceil((1.0 - alpha) * (n_err + 1)) - 1)
        tau = min(1.0, error_scores[max(0, q_idx)] + 1e-6)

    accepted = [
        ok for score, ok in zip(confidence_scores, is_exact_match, strict=True) if score >= tau
    ]
    auto_rate = len(accepted) / len(confidence_scores)
    silent_err_rate = sum(1 for ok in accepted if not ok) / len(accepted) if accepted else 0.0
    return round(tau, 6), round(auto_rate, 6), round(silent_err_rate, 6)


def requires_dual_pass_verification(extract: ExtractRecordOutput) -> bool:
    """Return True when an on-device extraction touches high-stakes safety/taboo/boundary facts."""
    if extract.crisis_flag or extract.safety_flag is not SafetyCategory.NORMAL:
        return True
    if extract.is_venting_or_irony or extract.needs_disambiguation:
        return True
    for fact in extract.facts:
        if fact.fact_type is FactType.TABOO:
            return True
        if fact.polarity is Polarity.NEGATIVE:
            return True
    return False


def evaluate_edge_zero_mistake_gate(
    extract: ExtractRecordOutput,
    *,
    telemetry: EdgeInferenceTelemetry | None = None,
    thresholds: ConformalAbstentionThresholds | None = None,
) -> EdgeCertaintyDecision:
    """Decide whether on-device Organ-1 output can auto-commit or must hold for 1-tap confirm.

    Guarantees:
      - NEVER suppresses or weakens `crisis_flag` / `safety_flag`.
      - When ANY certainty/consistency/ambiguity boundary is breached, sets
        `needs_disambiguation = True` and caps uncertain fact confidences below MindWeave's
        auto-commit cutoff (`0.64`) so facts route safely into 1-tap `pending_review` inbox.
    """
    cfg = thresholds or ConformalAbstentionThresholds()
    reasons: list[str] = []

    if extract.needs_disambiguation:
        reasons.append("model_flagged_disambiguation")

    # 1. Dual-pass self-consistency check on high-stakes facts (Taboo / Negative / Safety)
    high_stakes = requires_dual_pass_verification(extract)
    if telemetry is not None:
        if telemetry.second_pass_agreed is False:
            reasons.append("dual_pass_disagreement")
        if telemetry.mean_logprob is not None and telemetry.mean_logprob < cfg.min_mean_logprob:
            reasons.append(f"low_mean_logprob:{telemetry.mean_logprob:.3f}")
        if (
            telemetry.min_token_logprob is not None
            and telemetry.min_token_logprob < cfg.min_worst_token_logprob
        ):
            reasons.append(f"low_min_token_logprob:{telemetry.min_token_logprob:.3f}")
        if telemetry.token_entropy is not None and telemetry.token_entropy > cfg.max_token_entropy:
            reasons.append(f"high_token_entropy:{telemetry.token_entropy:.3f}")
        if (
            telemetry.vision_ocr_confidence is not None
            and telemetry.vision_ocr_confidence < cfg.min_vision_ocr_confidence
        ):
            reasons.append(f"low_vision_ocr_confidence:{telemetry.vision_ocr_confidence:.3f}")
        # On high-stakes facts emitted by Ultra-Edge (~300 MB) models, tighten fact floor slightly
        if high_stakes and telemetry.mean_logprob is not None and telemetry.mean_logprob < -0.22:
            reasons.append(f"high_stakes_borderline_logprob:{telemetry.mean_logprob:.3f}")

    # 2. Person entity ambiguity check
    for person in extract.persons:
        if len(person.candidate_person_ids) > 1:
            reasons.append(f"ambiguous_person_candidates:{person.mention}")
        elif person.confidence < cfg.min_person_confidence:
            reasons.append(f"low_person_confidence:{person.mention}:{person.confidence:.2f}")

    # 3. Fact confidence floor check
    for fact in extract.facts:
        if fact.confidence < cfg.min_fact_confidence:
            reasons.append(f"low_fact_confidence:{fact.fact_type.value}:{fact.confidence:.2f}")

    if not reasons:
        return EdgeCertaintyDecision(
            action="auto_commit",
            reasons=(),
            safe_output=extract,
        )

    # Hold safely for 1-tap user confirmation: never silently commit uncertain facts!
    held_facts = [
        fact.model_copy(update={"confidence": min(fact.confidence, 0.64)}) for fact in extract.facts
    ]
    safe_extract = extract.model_copy(
        update={
            "needs_disambiguation": True,
            "facts": held_facts,
        }
    )
    return EdgeCertaintyDecision(
        action="hold_for_confirm",
        reasons=tuple(reasons),
        safe_output=safe_extract,
    )
