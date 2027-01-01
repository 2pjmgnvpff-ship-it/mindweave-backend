"""Frozen Pydantic v2 schemas for Phase A/B Multimodal Pre-Archive VLM-LoRA data & verification."""

from __future__ import annotations

import os
import re
import tempfile
from pathlib import Path
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from mindweave.ai.schemas.contracts import (
    ConsolidateMemoryOutput,
    ExtractRecordOutput,
    ImageKindLiteral,
    KnownPersonRef,
    SafetyClassifyOutput,
    ScreenshotBubble,
    ScreenshotParseOutput,
)
from mindweave.shared.enums import Tier

DEFAULT_RAW_SEEDS_DIR = Path(
    os.environ.get(
        "MW_PREARCHIVE_RAW_DIR",
        str(Path(tempfile.gettempdir()) / "mw_prearchive_phase_a" / "raw_seeds"),
    )
)

LicenseTierLiteral = Literal["permissive", "research_nc"]
SplitLiteral = Literal["train", "val", "holdout"]

TaskFamilyLiteral = Literal[
    "V1_chat_screenshot",
    "V2_lifestyle_photo",
    "V3_receipt_ticket",
    "T1_noisy_voice_asr",
    "T2_chat_pragmatics",
    "T3_slot_consolidation",
    "T4_safety_classify",
    "T5_summarize_thread",
    "T6_multiperson_colloquial_journal",
]

TargetTaskLiteral = Literal[
    "parse_screenshot",
    "extract_record",
    "consolidate_memory",
    "safety_classify",
    "summarize_thread",
]

SeedModalityLiteral = Literal[
    "dialogue",
    "persona_memory",
    "memory_update",
    "lifestyle_note",
    "pragmatics",
    "speech_transcript",
    "safety_prompt",
    "lifestyle_image",
    "receipt_texture",
]

GateNameLiteral = Literal[
    "gate1_schema",
    "gate2_render_gt",
    "gate3_right_bubble",
    "gate4_person_whitelist",
    "gate5_source_grounding",
    "gate6_pleasantry_and_bounds",
    "gate7_ngram_dedup",
    "gate8_v2_journal_and_recurrence",
]

_INDEXED_FACT_LINE_RE = re.compile(r"^\s*\[(\d+)\]\s*\S+", re.MULTILINE)

_DEFAULT_TASK_BY_FAMILY: dict[TaskFamilyLiteral, TargetTaskLiteral] = {
    "V1_chat_screenshot": "parse_screenshot",
    "V2_lifestyle_photo": "extract_record",
    "V3_receipt_ticket": "extract_record",
    "T1_noisy_voice_asr": "extract_record",
    "T2_chat_pragmatics": "extract_record",
    "T3_slot_consolidation": "consolidate_memory",
    "T4_safety_classify": "safety_classify",
    "T5_summarize_thread": "summarize_thread",
    "T6_multiperson_colloquial_journal": "extract_record",
}


class RenderGroundTruth(BaseModel):
    """Deterministic rendering metadata for synthetic chat screenshots and documentary receipts."""

    model_config = ConfigDict(extra="forbid")

    amount_cny: float | None = None
    amount: float | int | str | None = None
    date: str | None = None
    payee: str | None = None
    payer: str | None = None
    counterparty: str | None = None
    merchant: str | None = None
    location: str | None = None
    allergy_keywords: list[str] = Field(default_factory=list)
    is_group_chat: bool | None = None
    bubbles: list[ScreenshotBubble] = Field(default_factory=list)
    expected_image_kind: ImageKindLiteral | None = None


class PreArchiveCandidate(BaseModel):
    """Single multimodal or text pre-archive candidate passed to teacher labeling & 7-gate check."""

    model_config = ConfigDict(extra="forbid")

    candidate_id: str
    origin_id: str
    split: SplitLiteral = "train"
    task_family: TaskFamilyLiteral
    target_task: TargetTaskLiteral | None = None
    source_dataset: str = "mindweave/prearchive"
    license_tier: LicenseTierLiteral = "permissive"

    input_text: str = ""
    caption_text: str = ""
    ocr_ground_truth_text: str = ""
    image_rel_path: str | None = None

    current_date: str = "2026-11-15"
    route_mode: Literal["global", "current"] = "global"
    scoped_person_id: UUID | None = None
    scoped_person_tier: Tier | None = None
    known_persons: list[KnownPersonRef] = Field(default_factory=list)

    render_ground_truth: RenderGroundTruth | ScreenshotParseOutput | dict[str, Any] | None = None
    requires_disambiguation_hint: bool = False
    is_pleasantry: bool = False
    existing_facts_count: int | None = None
    requires_dietary_conflict_hold: bool = False

    clean_speech_script: str | None = None
    deterministic_output_json: str | None = None
    extra_meta: dict[str, Any] = Field(default_factory=dict)

    def resolved_target_task(self) -> TargetTaskLiteral:
        if self.target_task is not None:
            return self.target_task
        return _DEFAULT_TASK_BY_FAMILY[self.task_family]

    def all_grounding_text(self) -> str:
        parts = [
            self.input_text.strip(),
            self.caption_text.strip(),
            self.ocr_ground_truth_text.strip(),
        ]
        if isinstance(self.render_ground_truth, RenderGroundTruth):
            for val in (
                self.render_ground_truth.payee,
                self.render_ground_truth.payer,
                self.render_ground_truth.counterparty,
                self.render_ground_truth.merchant,
                self.render_ground_truth.location,
                self.render_ground_truth.date,
                str(self.render_ground_truth.amount_cny)
                if self.render_ground_truth.amount_cny is not None
                else None,
                str(self.render_ground_truth.amount)
                if self.render_ground_truth.amount is not None
                else None,
            ):
                if val:
                    parts.append(str(val))
            parts.extend(self.render_ground_truth.allergy_keywords)
            parts.extend(b.text for b in self.render_ground_truth.bubbles if b.text)
        elif isinstance(self.render_ground_truth, ScreenshotParseOutput):
            parts.extend(
                [
                    self.render_ground_truth.formatted_transcript,
                    self.render_ground_truth.visual_summary,
                    self.render_ground_truth.ocr_text,
                    self.render_ground_truth.detected_date or "",
                    self.render_ground_truth.detected_location or "",
                ]
            )
            parts.extend(b.text for b in self.render_ground_truth.bubbles if b.text)
        elif isinstance(self.render_ground_truth, dict):
            for k in (
                "payee",
                "payer",
                "counterparty",
                "merchant",
                "location",
                "venue",
                "date",
                "detected_date",
                "amount",
                "amount_cny",
                "allergy_note",
            ):
                raw_v = self.render_ground_truth.get(k)
                if raw_v is not None:
                    parts.append(str(raw_v))
            bubbles_raw = self.render_ground_truth.get("bubbles")
            if isinstance(bubbles_raw, list):
                for item in bubbles_raw:
                    if isinstance(item, dict) and item.get("text"):
                        parts.append(str(item["text"]))
        return "\n".join(p for p in parts if p)

    def dedup_text(self) -> str:
        parts = [
            self.input_text.strip(),
            self.caption_text.strip(),
            self.ocr_ground_truth_text.strip(),
        ]
        return "\n".join(p for p in parts if p)

    def resolve_existing_facts_count(self) -> int:
        if self.existing_facts_count is not None:
            return max(0, self.existing_facts_count)
        indices = [int(m.group(1)) for m in _INDEXED_FACT_LINE_RE.finditer(self.input_text)]
        if not indices:
            return 0
        return max(indices) + 1


class GateVerdict(BaseModel):
    """Deterministic outcome from `verify_labeled_sample` across Gates 1..7."""

    model_config = ConfigDict(extra="forbid")

    passed: bool
    failed_gate: GateNameLiteral | None = None
    failed_gate_index: int | None = None
    reasons: list[str] = Field(default_factory=list)
    max_ngram_jaccard: float = 0.0
    parsed_payload: (
        ScreenshotParseOutput
        | ExtractRecordOutput
        | ConsolidateMemoryOutput
        | SafetyClassifyOutput
        | str
        | None
    ) = None


class SourceRegistryEntry(BaseModel):
    """Metadata descriptor for one of the 9 Spec Section-4.1 verified public source groups."""

    model_config = ConfigDict(extra="forbid")

    source_group: str
    datasets: tuple[str, ...]
    license_tier: LicenseTierLiteral
    spdx_or_terms: str
    description: str


class NormalizedSeedRecord(BaseModel):
    """Upstream public seed normalized and deterministically assigned to train / val / holdout."""

    model_config = ConfigDict(extra="forbid")

    seed_id: str
    origin_id: str
    split: SplitLiteral
    source_group: str
    source_dataset: str
    license_tier: LicenseTierLiteral
    spdx_or_terms: str
    modality_kind: SeedModalityLiteral
    recommended_families: list[TaskFamilyLiteral] = Field(default_factory=list)
    text: str = ""
    turns: list[str] = Field(default_factory=list)
    image_rel_path: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)


class SeedIngestionManifest(BaseModel):
    """Summary manifest emitted by `ml/prearchive/download_sources.py`."""

    model_config = ConfigDict(extra="forbid")

    generated_at_utc: str
    out_dir: str
    total_records: int
    blocked_benchmark_overlaps: int
    blocked_forbidden_sources: int = 0
    counts_by_split: dict[SplitLiteral, int]
    counts_by_source_group: dict[str, int]
    counts_by_license_tier: dict[LicenseTierLiteral, int]
    image_counts: dict[str, dict[SplitLiteral, int]]
    zero_origin_overlap_verified: bool
