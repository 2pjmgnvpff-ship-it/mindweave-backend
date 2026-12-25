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
    from ml.prearchive.pack_raw_bundle import (
        DEFAULT_RAW_BUNDLE_ARCHIVE,
        BundleManifest,
        LifeRecordingStats,
        build_prearchive_raw_bundle,
    )
    from ml.prearchive.render_multimodal_assets import (
        CHAT_SKINS,
        DEFAULT_RENDERED_ASSETS_DIR,
        MAX_IMAGE_PIXELS,
        MIN_IMAGE_PIXELS,
        RECEIPT_KINDS,
        PlaywrightRenderPool,
        RenderedAssetsManifest,
        pair_lifestyle_photos_batch,
        plan_chat_screenshot_scenarios,
        plan_documentary_receipt_scenarios,
        plan_lifestyle_photo_scenarios,
        render_all_multimodal_assets,
        render_chat_screenshot_batch,
        render_documentary_receipt_batch,
        verify_cjk_fonts_available,
    )

__all__ = [
    "CHAT_SKINS",
    "DEFAULT_RAW_BUNDLE_ARCHIVE",
    "DEFAULT_RAW_SEEDS_DIR",
    "DEFAULT_RENDERED_ASSETS_DIR",
    "MAX_IMAGE_PIXELS",
    "MIN_IMAGE_PIXELS",
    "RECEIPT_KINDS",
    "SOURCE_REGISTRY",
    "BenchmarkLeakageBlocker",
    "BundleManifest",
    "GateNameLiteral",
    "GateVerdict",
    "LicenseTierLiteral",
    "LifeRecordingStats",
    "NgramDeduplicator",
    "NormalizedSeedRecord",
    "PlaywrightRenderPool",
    "PreArchiveCandidate",
    "RenderGroundTruth",
    "RenderedAssetsManifest",
    "SeedIngestionManifest",
    "SeedModalityLiteral",
    "SourceRegistryEntry",
    "SplitLiteral",
    "TargetTaskLiteral",
    "TaskFamilyLiteral",
    "assign_split_by_origin_id",
    "build_prearchive_raw_bundle",
    "canonicalize_origin_id",
    "compute_3gram_jaccard",
    "ingest_all_sources",
    "pair_lifestyle_photos_batch",
    "plan_chat_screenshot_scenarios",
    "plan_documentary_receipt_scenarios",
    "plan_lifestyle_photo_scenarios",
    "render_all_multimodal_assets",
    "render_chat_screenshot_batch",
    "render_documentary_receipt_batch",
    "validate_prearchive_source_provenance",
    "verify_cjk_fonts_available",
    "verify_labeled_sample",
]

_RENDER_EXPORTS = frozenset(
    {
        "CHAT_SKINS",
        "DEFAULT_RENDERED_ASSETS_DIR",
        "MAX_IMAGE_PIXELS",
        "MIN_IMAGE_PIXELS",
        "RECEIPT_KINDS",
        "PlaywrightRenderPool",
        "RenderedAssetsManifest",
        "pair_lifestyle_photos_batch",
        "plan_chat_screenshot_scenarios",
        "plan_documentary_receipt_scenarios",
        "plan_lifestyle_photo_scenarios",
        "render_all_multimodal_assets",
        "render_chat_screenshot_batch",
        "render_documentary_receipt_batch",
        "verify_cjk_fonts_available",
    }
)
_PACK_EXPORTS = frozenset(
    {
        "DEFAULT_RAW_BUNDLE_ARCHIVE",
        "BundleManifest",
        "LifeRecordingStats",
        "build_prearchive_raw_bundle",
    }
)


def __getattr__(name: str) -> Any:
    if name in ("SOURCE_REGISTRY", "ingest_all_sources"):
        from ml.prearchive import download_sources

        return getattr(download_sources, name)
    if name in _RENDER_EXPORTS:
        from ml.prearchive import render_multimodal_assets

        return getattr(render_multimodal_assets, name)
    if name in _PACK_EXPORTS:
        from ml.prearchive import pack_raw_bundle

        return getattr(pack_raw_bundle, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
