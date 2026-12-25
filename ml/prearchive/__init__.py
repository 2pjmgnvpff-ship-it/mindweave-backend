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
    from ml.prearchive.a100_bridge_client import (
        DEFAULT_BRIDGE_CHUNK_BYTES,
        A100BridgeClient,
        BridgeBgJobStatus,
        BridgeClientError,
        BridgeExecResponse,
        BridgeHealthResponse,
        BridgeHttpError,
        BridgeIntegrityError,
        BridgeTransferReceipt,
    )
    from ml.prearchive.acoustic_asr_roundtrip import (
        ACOUSTIC_ENVIRONMENTS,
        MANDARIN_TTS_VOICES,
        AcousticRoundtripSummary,
        FasterWhisperZeroHotwordTranscriber,
        fallback_phonetic_asr_degrade,
        mix_ambient_noise_and_reverb,
        run_acoustic_asr_roundtrip,
    )
    from ml.prearchive.download_sources import SOURCE_REGISTRY, ingest_all_sources
    from ml.prearchive.evaluate_holdout import (
        DEFAULT_HOLDOUT_CASES_PATH,
        DEFAULT_HOLDOUT_REPORT_PATH,
        HOLDOUT_240_QUOTAS,
        HoldoutEvalReport,
        HoldoutGateResults,
        HoldoutMetrics,
        evaluate_holdout_suite,
        render_holdout_comparison_markdown,
        stratify_and_save_holdout_240,
    )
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
    from ml.prearchive.teacher_label_and_verify import (
        SPEC_TRAIN_VAL_QUOTAS,
        FactDistributionAudit,
        LabelingManifest,
        audit_fact_type_distribution,
        label_and_export_sft_corpora,
        render_production_prompt,
    )

__all__ = [
    "ACOUSTIC_ENVIRONMENTS",
    "CHAT_SKINS",
    "DEFAULT_BRIDGE_CHUNK_BYTES",
    "DEFAULT_HOLDOUT_CASES_PATH",
    "DEFAULT_HOLDOUT_REPORT_PATH",
    "DEFAULT_RAW_BUNDLE_ARCHIVE",
    "DEFAULT_RAW_SEEDS_DIR",
    "DEFAULT_RENDERED_ASSETS_DIR",
    "HOLDOUT_240_QUOTAS",
    "MANDARIN_TTS_VOICES",
    "MAX_IMAGE_PIXELS",
    "MIN_IMAGE_PIXELS",
    "RECEIPT_KINDS",
    "SOURCE_REGISTRY",
    "SPEC_TRAIN_VAL_QUOTAS",
    "A100BridgeClient",
    "AcousticRoundtripSummary",
    "BenchmarkLeakageBlocker",
    "BridgeBgJobStatus",
    "BridgeClientError",
    "BridgeExecResponse",
    "BridgeHealthResponse",
    "BridgeHttpError",
    "BridgeIntegrityError",
    "BridgeTransferReceipt",
    "BundleManifest",
    "FactDistributionAudit",
    "FasterWhisperZeroHotwordTranscriber",
    "GateNameLiteral",
    "GateVerdict",
    "HoldoutEvalReport",
    "HoldoutGateResults",
    "HoldoutMetrics",
    "LabelingManifest",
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
    "audit_fact_type_distribution",
    "build_prearchive_raw_bundle",
    "canonicalize_origin_id",
    "compute_3gram_jaccard",
    "evaluate_holdout_suite",
    "fallback_phonetic_asr_degrade",
    "ingest_all_sources",
    "label_and_export_sft_corpora",
    "mix_ambient_noise_and_reverb",
    "pair_lifestyle_photos_batch",
    "plan_chat_screenshot_scenarios",
    "plan_documentary_receipt_scenarios",
    "plan_lifestyle_photo_scenarios",
    "render_all_multimodal_assets",
    "render_chat_screenshot_batch",
    "render_documentary_receipt_batch",
    "render_holdout_comparison_markdown",
    "render_production_prompt",
    "run_acoustic_asr_roundtrip",
    "stratify_and_save_holdout_240",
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
_ACOUSTIC_EXPORTS = frozenset(
    {
        "ACOUSTIC_ENVIRONMENTS",
        "MANDARIN_TTS_VOICES",
        "AcousticRoundtripSummary",
        "FasterWhisperZeroHotwordTranscriber",
        "fallback_phonetic_asr_degrade",
        "mix_ambient_noise_and_reverb",
        "run_acoustic_asr_roundtrip",
    }
)
_TEACHER_EXPORTS = frozenset(
    {
        "SPEC_TRAIN_VAL_QUOTAS",
        "FactDistributionAudit",
        "LabelingManifest",
        "audit_fact_type_distribution",
        "label_and_export_sft_corpora",
        "render_production_prompt",
    }
)
_EVAL_EXPORTS = frozenset(
    {
        "DEFAULT_HOLDOUT_CASES_PATH",
        "DEFAULT_HOLDOUT_REPORT_PATH",
        "HOLDOUT_240_QUOTAS",
        "HoldoutEvalReport",
        "HoldoutGateResults",
        "HoldoutMetrics",
        "evaluate_holdout_suite",
        "render_holdout_comparison_markdown",
        "stratify_and_save_holdout_240",
    }
)
_BRIDGE_EXPORTS = frozenset(
    {
        "DEFAULT_BRIDGE_CHUNK_BYTES",
        "A100BridgeClient",
        "BridgeBgJobStatus",
        "BridgeClientError",
        "BridgeExecResponse",
        "BridgeHealthResponse",
        "BridgeHttpError",
        "BridgeIntegrityError",
        "BridgeTransferReceipt",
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
    if name in _ACOUSTIC_EXPORTS:
        from ml.prearchive import acoustic_asr_roundtrip

        return getattr(acoustic_asr_roundtrip, name)
    if name in _TEACHER_EXPORTS:
        from ml.prearchive import teacher_label_and_verify

        return getattr(teacher_label_and_verify, name)
    if name in _EVAL_EXPORTS:
        from ml.prearchive import evaluate_holdout

        return getattr(evaluate_holdout, name)
    if name in _BRIDGE_EXPORTS:
        from ml.prearchive import a100_bridge_client

        return getattr(a100_bridge_client, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
