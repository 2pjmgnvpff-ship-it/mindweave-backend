"""Multimodal Pre-Archive VLM-LoRA (`Qwen3-VL-8B`) Phase A/B dataset & 7-gate verification suite."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from ml.prearchive.schemas import (
    DEFAULT_RAW_SEEDS_DIR,
    GateNameLiteral,
    GateVerdict,
    LicenseTierLiteral,
    NormalizedSeedRecord,
    PreArchiveCandidate,
    RenderGroundTruth,
    SeedIngestionManifest,
    SeedModalityLiteral,
    SourceRegistryEntry,
    SplitLiteral,
    TargetTaskLiteral,
    TaskFamilyLiteral,
)
from ml.prearchive.verifiers import (
    BenchmarkLeakageBlocker,
    NgramDeduplicator,
    assign_split_by_origin_id,
    canonicalize_origin_id,
    compute_3gram_jaccard,
    validate_prearchive_source_provenance,
    verify_labeled_sample,
)

if TYPE_CHECKING:
    from ml.prearchive.download_sources import SOURCE_REGISTRY, ingest_all_sources

__all__ = [
    "DEFAULT_RAW_SEEDS_DIR",
    "SOURCE_REGISTRY",
    "BenchmarkLeakageBlocker",
    "GateNameLiteral",
    "GateVerdict",
    "LicenseTierLiteral",
    "NgramDeduplicator",
    "NormalizedSeedRecord",
    "PreArchiveCandidate",
    "RenderGroundTruth",
    "SeedIngestionManifest",
    "SeedModalityLiteral",
    "SourceRegistryEntry",
    "SplitLiteral",
    "TargetTaskLiteral",
    "TaskFamilyLiteral",
    "assign_split_by_origin_id",
    "canonicalize_origin_id",
    "compute_3gram_jaccard",
    "ingest_all_sources",
    "validate_prearchive_source_provenance",
    "verify_labeled_sample",
]


def __getattr__(name: str) -> Any:
    if name in ("SOURCE_REGISTRY", "ingest_all_sources"):
        from ml.prearchive import download_sources

        return getattr(download_sources, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
