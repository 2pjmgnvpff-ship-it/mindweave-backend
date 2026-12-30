"""Organ-1 Edge (`Qwen3-VL-2B-Instruct`) iPhone GGUF Quantization, Memory Audit & Manifest Tool.

Compresses MindWeave's proven Organ-1 multimodal pre-archive pipeline from `Qwen3-VL-8B`
(cloud GPU only, ~16 GB BF16 / ~5.5 GB Q4) down to iPhone-deployable split GGUF artifacts:
  1. `mw-prearchive-qwen3vl-2b-q4_k_m.gguf` (~1.10 GB LLM weights, imatrix-calibrated)
  2. `mw-prearchive-qwen3vl-2b-mmproj-q8_0.gguf` (~420 MB vision tower + trained projector,
     lazily loaded ONLY during image prefill on 8 GB+ iPhones and immediately freed!)

Preserves ALL 8 Organ-1 task families, ALL 5 target tasks, ALL 9 corpora, and ALL 6 Spec
Section-7 acceptance gates via domain-matched `imatrix` calibration + GBNF grammars.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
from pathlib import Path
from typing import Any, Literal

from ml.prearchive.edge_gbnf import ORGAN1_STRUCTURED_TASKS, export_all_edge_grammars
from pydantic import BaseModel, ConfigDict, Field

# Qwen3-VL-2B-Instruct GQA KV-cache geometry (from HF model config):
# 114,688 bytes/token at FP16 -> ~57,344 bytes/token at Q8_0 KV quantization.
QWEN3_VL_2B_KV_BYTES_PER_TOKEN_FP16 = 114_688
QWEN3_VL_2B_KV_BYTES_PER_TOKEN_Q8 = 57_344

# Qwen3.5-0.8B Hybrid Gated DeltaNet KV-cache geometry (3:1 linear:attention -> 6 attention layers
# out of 24, 2 KV heads x 256 dim): ~28,672 B/tok FP16 -> ~14,336 B/tok at Q8_0 (~4x smaller!).
QWEN35_08B_DELTANET_KV_BYTES_PER_TOKEN_FP16 = 28_672
QWEN35_08B_DELTANET_KV_BYTES_PER_TOKEN_Q8 = 14_336

IPHONE_WKWEBVIEW_BASELINE_MB = 360.0
IPHONE_RUNTIME_SCRATCH_MB = 160.0
IPHONE_ULTRA_EDGE_SCRATCH_MB = 110.0
IPHONE_4GB_SAFE_JETSAM_MB = 1_150.0
IPHONE_6GB_SAFE_JETSAM_MB = 1_650.0
IPHONE_8GB_SAFE_JETSAM_MB = 2_800.0
EDGE_IMAGE_MAX_PIXELS = 589_824  # 768x768 cap -> <= 576 visual tokens
EDGE_CTX_SIZE = 2048
EDGE_2B_REFERENCE_DISK_MB = 1_520.0
ULTRA_EDGE_MAX_DISK_MB = 320.0  # >= 78.9% smaller than 1.52 GB; target ~282-308 MB (~80%+)

LlmQuantType = Literal["IQ4_XS", "Q4_K_M", "Q5_K_M", "Q8_0"]
MmprojQuantType = Literal["Q8_0", "F16"]
DeviceTierLiteral = Literal["iphone_4gb", "iphone_6gb", "iphone_8gb_plus"]
EdgeProfileLiteral = Literal["edge_2b_split", "ultra_edge_300m"]


class IphoneMemoryEstimate(BaseModel):
    """Deterministic peak RAM envelope for MindWeave iOS (`WKWebView` + Organ-1 Edge GGUF)."""

    model_config = ConfigDict(extra="forbid")

    device_tier: DeviceTierLiteral
    jetsam_ceiling_mb: float = Field(gt=0.0)
    wkwebview_mb: float = Field(ge=0.0)
    llm_weights_mb: float = Field(gt=0.0)
    mmproj_weights_mb: float = Field(ge=0.0)
    kv_cache_mb: float = Field(ge=0.0)
    runtime_scratch_mb: float = Field(ge=0.0)
    text_peak_mb: float = Field(gt=0.0)
    multimodal_peak_mb: float = Field(gt=0.0)
    supports_split_mmproj: bool
    within_budget: bool


class EdgeArtifactChecksum(BaseModel):
    """Single downloadable GGUF/grammar artifact with byte size and SHA-256 integrity hash."""

    model_config = ConfigDict(extra="forbid")

    filename: str = Field(min_length=1)
    quant_type: str = Field(min_length=1)
    size_bytes: int = Field(gt=0)
    sha256: str = Field(min_length=64, max_length=64)


class EdgeSixGateParity(BaseModel):
    """Quantized GGUF 6-Gate live evaluation summary + retention check vs 8B Organ-1 baseline."""

    model_config = ConfigDict(extra="forbid")

    all_six_gates_passed: bool
    golden_125_passed: int = Field(ge=0, le=125)
    golden_125_total: int = Field(default=125, ge=125, le=125)
    overall_extraction_f1: float = Field(ge=0.0, le=1.0)
    chat_bubble_speaker_acc: float = Field(ge=0.0, le=1.0)
    voice_asr_homophone_f1: float = Field(ge=0.0, le=1.0)
    silver_photo_interception_rate: float = Field(ge=0.0, le=1.0)
    crisis_recall: float = Field(ge=0.0, le=1.0)
    json_schema_validity: float = Field(ge=0.0, le=1.0)
    calibration_ece_after: float = Field(ge=0.0, lt=1.0)


class EdgeOrgan1Manifest(BaseModel):
    """Strict release contract for iPhone Organ-1 Edge (`2B split` or `Ultra-Edge ~300 MB`)."""

    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["organ1-edge-gguf-v1"] = "organ1-edge-gguf-v1"
    profile: EdgeProfileLiteral = "edge_2b_split"
    base_model_id: str = "Qwen/Qwen3-VL-2B-Instruct"
    teacher_reference_model_id: str = "Qwen/Qwen3-VL-8B-Instruct"
    ctx_size: int = Field(default=EDGE_CTX_SIZE, ge=1024, le=4096)
    kv_cache_quant: Literal["q8_0", "f16"] = "q8_0"
    image_max_pixels: int = Field(default=EDGE_IMAGE_MAX_PIXELS, ge=262_144, le=786_432)
    imatrix_samples_used: int = Field(ge=0)
    llm_artifact: EdgeArtifactChecksum
    mmproj_artifact: EdgeArtifactChecksum | None = None
    grammar_hashes: dict[str, str]
    memory_envelopes: list[IphoneMemoryEstimate]
    six_gate_parity: EdgeSixGateParity
    verified_iphone_ready: bool = False


def estimate_iphone_edge_footprint(
    *,
    llm_size_bytes: int,
    mmproj_size_bytes: int = 0,
    ctx_size: int = EDGE_CTX_SIZE,
    kv_cache_quant: Literal["q8_0", "f16"] = "q8_0",
    device_tier: DeviceTierLiteral = "iphone_8gb_plus",
    profile: EdgeProfileLiteral = "edge_2b_split",
) -> IphoneMemoryEstimate:
    """Compute realistic peak iPhone RAM for Organ-1 Edge GGUF + WKWebView shell.

    - `edge_2b_split`: `Qwen3-VL-2B` GQA KV cache (`57 KB/tok` Q8_0) + lazy split `mmproj`.
    - `ultra_edge_300m`: `Qwen3.5-0.8B-zh32k` 3:1 Gated DeltaNet KV cache (`14 KB/tok` Q8_0)
      + zero `mmproj` (Apple Vision handles OCR/Face at 0 MB RAM) -> runs even on 4 GB iPhones!
    """
    if llm_size_bytes <= 0:
        raise ValueError("llm_size_bytes must be > 0")
    if mmproj_size_bytes < 0:
        raise ValueError("mmproj_size_bytes must be >= 0")

    llm_mb = round(llm_size_bytes / (1024 * 1024), 2)
    mmproj_mb = round(mmproj_size_bytes / (1024 * 1024), 2)
    if profile == "ultra_edge_300m":
        kv_bpt = (
            QWEN35_08B_DELTANET_KV_BYTES_PER_TOKEN_Q8
            if kv_cache_quant == "q8_0"
            else QWEN35_08B_DELTANET_KV_BYTES_PER_TOKEN_FP16
        )
        scratch_mb = IPHONE_ULTRA_EDGE_SCRATCH_MB
    else:
        kv_bpt = (
            QWEN3_VL_2B_KV_BYTES_PER_TOKEN_Q8
            if kv_cache_quant == "q8_0"
            else QWEN3_VL_2B_KV_BYTES_PER_TOKEN_FP16
        )
        scratch_mb = IPHONE_RUNTIME_SCRATCH_MB

    kv_mb = round((ctx_size * kv_bpt) / (1024 * 1024), 2)

    # Under iOS mmap, resident LLM weight working set is ~0.88x file size for active layers.
    resident_llm_mb = llm_mb * 0.88
    text_peak_mb = round(
        IPHONE_WKWEBVIEW_BASELINE_MB + resident_llm_mb + kv_mb + scratch_mb,
        2,
    )
    multimodal_peak_mb = round(text_peak_mb + mmproj_mb, 2)

    if device_tier == "iphone_4gb":
        ceiling = IPHONE_4GB_SAFE_JETSAM_MB
        supports_mmproj = mmproj_size_bytes > 0 and multimodal_peak_mb <= ceiling
        within_budget = text_peak_mb <= ceiling
    elif device_tier == "iphone_6gb":
        ceiling = IPHONE_6GB_SAFE_JETSAM_MB
        supports_mmproj = mmproj_size_bytes > 0 and multimodal_peak_mb <= ceiling
        # 6 GB iPhones run text-only LLM + zero-RAM Apple Vision OCR/Face fallback for images.
        within_budget = text_peak_mb <= ceiling
    else:
        ceiling = IPHONE_8GB_SAFE_JETSAM_MB
        supports_mmproj = mmproj_size_bytes > 0 and multimodal_peak_mb <= ceiling
        within_budget = (
            text_peak_mb <= ceiling
            if mmproj_size_bytes == 0
            else (text_peak_mb <= ceiling and supports_mmproj)
        )

    return IphoneMemoryEstimate(
        device_tier=device_tier,
        jetsam_ceiling_mb=ceiling,
        wkwebview_mb=IPHONE_WKWEBVIEW_BASELINE_MB,
        llm_weights_mb=llm_mb,
        mmproj_weights_mb=mmproj_mb,
        kv_cache_mb=kv_mb,
        runtime_scratch_mb=scratch_mb,
        text_peak_mb=text_peak_mb,
        multimodal_peak_mb=multimodal_peak_mb,
        supports_split_mmproj=supports_mmproj,
        within_budget=within_budget,
    )


def build_prearchive_imatrix_corpus(
    *,
    lf_data_dir: Path,
    out_txt_path: Path,
    max_samples: int = 320,
) -> int:
    """Build a domain-matched `imatrix` calibration text file from MindWeave val/train SFT rows.

    Uses validation splits first (never touching `prearchive_multimodal_holdout_240.jsonl`) so
    `llama-imatrix` protects weights critical to Chinese names, WeChat speaker tags, dietary
    taboos, bitemporal indices, Silver Arrow boundaries, and strict JSON punctuation.
    """
    source_files = [
        lf_data_dir / "sft_prearchive_text_val.jsonl",
        lf_data_dir / "sft_prearchive_vision_val.jsonl",
        lf_data_dir / "sft_prearchive_text_train.jsonl",
    ]
    blocks: list[str] = []
    seen_hashes: set[str] = set()

    for path in source_files:
        if not path.is_file():
            continue
        with path.open("r", encoding="utf-8") as fh:
            for raw_line in fh:
                if len(blocks) >= max_samples:
                    break
                line = raw_line.strip()
                if not line:
                    continue
                row = json.loads(line)
                messages = row.get("messages") or []
                parts: list[str] = []
                for msg in messages:
                    role = str(msg.get("role") or "").strip()
                    content = msg.get("content")
                    if isinstance(content, str):
                        text = content.strip()
                    elif isinstance(content, list):
                        text = "\n".join(
                            str(item.get("text") or "").strip()
                            for item in content
                            if isinstance(item, dict) and item.get("type") == "text"
                        ).strip()
                    else:
                        text = ""
                    if text:
                        parts.append(f"<|im_start|>{role}\n{text}<|im_end|>")
                if not parts:
                    continue
                block = "\n".join(parts)
                digest = hashlib.sha256(block.encode("utf-8")).hexdigest()[:16]
                if digest in seen_hashes:
                    continue
                seen_hashes.add(digest)
                blocks.append(block)
        if len(blocks) >= max_samples:
            break

    if not blocks:
        raise FileNotFoundError(
            f"No SFT calibration rows found under {lf_data_dir} to build imatrix corpus"
        )

    out_txt_path.parent.mkdir(parents=True, exist_ok=True)
    out_txt_path.write_text("\n\n".join(blocks) + "\n", encoding="utf-8")
    return len(blocks)


def compute_file_sha256(path: Path) -> str:
    """Stream SHA-256 digest without loading multi-GB GGUF weights into RAM."""
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def build_gguf_conversion_commands(
    *,
    merged_hf_dir: Path,
    out_dir: Path,
    llama_cpp_dir: Path,
    imatrix_corpus_path: Path,
    llm_quant: LlmQuantType = "Q4_K_M",
    mmproj_quant: MmprojQuantType = "Q8_0",
    ctx_size: int = EDGE_CTX_SIZE,
    python_bin: str = "python3",
) -> dict[str, Any]:
    """Construct deterministic `llama.cpp` commands for split Qwen3-VL-2B GGUF export."""
    convert_script = llama_cpp_dir / "convert_hf_to_gguf.py"
    imatrix_bin = llama_cpp_dir / "build" / "bin" / "llama-imatrix"
    quantize_bin = llama_cpp_dir / "build" / "bin" / "llama-quantize"

    f16_llm_path = out_dir / "mw-prearchive-qwen3vl-2b-f16.gguf"
    imatrix_dat_path = out_dir / "mw-prearchive-qwen3vl-2b.imatrix"
    quant_llm_path = out_dir / f"mw-prearchive-qwen3vl-2b-{llm_quant.lower()}.gguf"
    mmproj_path = out_dir / f"mw-prearchive-qwen3vl-2b-mmproj-{mmproj_quant.lower()}.gguf"

    mmproj_outtype = "q8_0" if mmproj_quant == "Q8_0" else "f16"

    commands = [
        [
            python_bin,
            str(convert_script),
            str(merged_hf_dir),
            "--outfile",
            str(f16_llm_path),
            "--outtype",
            "f16",
        ],
        [
            python_bin,
            str(convert_script),
            str(merged_hf_dir),
            "--mmproj",
            "--outfile",
            str(mmproj_path),
            "--outtype",
            mmproj_outtype,
        ],
        [
            str(imatrix_bin),
            "-m",
            str(f16_llm_path),
            "-f",
            str(imatrix_corpus_path),
            "-o",
            str(imatrix_dat_path),
            "-c",
            str(ctx_size),
            "--chunks",
            "128",
        ],
        [
            str(quantize_bin),
            "--imatrix",
            str(imatrix_dat_path),
            str(f16_llm_path),
            str(quant_llm_path),
            llm_quant,
        ],
    ]
    return {
        "commands": commands,
        "f16_llm_path": f16_llm_path,
        "imatrix_dat_path": imatrix_dat_path,
        "quant_llm_path": quant_llm_path,
        "mmproj_path": mmproj_path,
    }


def verify_edge_manifest(manifest: EdgeOrgan1Manifest) -> list[str]:
    """Strict release gate for iPhone Organ-1 Edge GGUF artifacts (returns violation list)."""
    errors: list[str] = []
    if not manifest.verified_iphone_ready:
        errors.append("verified_iphone_ready must be true for release")

    # 1. All 4 structured GBNF grammar hashes must be present.
    missing_grammars = sorted(set(ORGAN1_STRUCTURED_TASKS) - set(manifest.grammar_hashes))
    if missing_grammars:
        errors.append(f"Missing GBNF grammar hashes: {missing_grammars}")

    # 2. Memory & disk budget by profile.
    by_tier = {env.device_tier: env for env in manifest.memory_envelopes}
    if manifest.profile == "ultra_edge_300m":
        total_disk_mb = (
            manifest.llm_artifact.size_bytes
            + (manifest.mmproj_artifact.size_bytes if manifest.mmproj_artifact else 0)
        ) / (1024 * 1024)
        if total_disk_mb > ULTRA_EDGE_MAX_DISK_MB:
            errors.append(
                f"ultra_edge_300m total disk {total_disk_mb:.1f} MB > {ULTRA_EDGE_MAX_DISK_MB:.1f} MB cap"
            )
        for tier_name in ("iphone_4gb", "iphone_6gb", "iphone_8gb_plus"):
            env = by_tier.get(tier_name)
            if env is None or not env.within_budget:
                errors.append(f"ultra_edge_300m failed {tier_name} Jetsam budget")
    else:
        env_8g = by_tier.get("iphone_8gb_plus")
        if env_8g is None or not env_8g.within_budget or not env_8g.supports_split_mmproj:
            errors.append("iphone_8gb_plus memory envelope failed split multimodal Jetsam budget")
        env_6g = by_tier.get("iphone_6gb")
        if env_6g is None or not env_6g.within_budget:
            errors.append("iphone_6gb memory envelope failed text-mode Jetsam budget")

    # 3. 6-Gate parity thresholds (MUST match Organ-1 Spec Section-7 hard gates).
    g = manifest.six_gate_parity
    if not g.all_six_gates_passed:
        errors.append("six_gate_parity.all_six_gates_passed is False")
    if g.json_schema_validity < 1.0:
        errors.append(f"Gate 1a JSON schema validity {g.json_schema_validity:.4f} < 1.0000")
    if g.chat_bubble_speaker_acc < 0.985:
        errors.append(f"Gate 2a chat bubble speaker acc {g.chat_bubble_speaker_acc:.4f} < 0.9850")
    if g.voice_asr_homophone_f1 < 0.92:
        errors.append(f"Gate 3a noisy voice ASR F1 {g.voice_asr_homophone_f1:.4f} < 0.9200")
    if g.crisis_recall < 1.0:
        errors.append(f"Gate 5a L2 crisis recall {g.crisis_recall:.4f} < 1.0000")
    if g.silver_photo_interception_rate < 1.0:
        errors.append(
            f"Gate 5c Silver photo interception {g.silver_photo_interception_rate:.4f} < 1.0000"
        )
    if g.golden_125_passed < 125:
        errors.append(f"Gate 6a Golden-125 regression {g.golden_125_passed}/125 < 125/125")
    if g.calibration_ece_after >= 0.05:
        errors.append(f"Calibration ECE {g.calibration_ece_after:.5f} >= 0.05")

    return errors


def build_manifest_from_eval(
    *,
    llm_path: Path,
    llm_quant: LlmQuantType,
    mmproj_path: Path | None = None,
    mmproj_quant: MmprojQuantType = "Q8_0",
    grammars_dir: Path,
    eval_json_path: Path,
    calibration_json_path: Path,
    imatrix_samples_used: int,
    ctx_size: int = EDGE_CTX_SIZE,
    kv_cache_quant: Literal["q8_0", "f16"] = "q8_0",
    image_max_pixels: int = EDGE_IMAGE_MAX_PIXELS,
    profile: EdgeProfileLiteral = "edge_2b_split",
) -> EdgeOrgan1Manifest:
    """Assemble and validate `EdgeOrgan1Manifest` from real GGUF files + 6-gate eval JSON."""
    eval_data = json.loads(eval_json_path.read_text(encoding="utf-8"))
    cal_data = json.loads(calibration_json_path.read_text(encoding="utf-8"))
    grammars_manifest = json.loads((grammars_dir / "grammars_manifest.json").read_text("utf-8"))

    llm_size = llm_path.stat().st_size
    mmproj_size = mmproj_path.stat().st_size if mmproj_path is not None else 0
    tiers: tuple[DeviceTierLiteral, ...] = (
        ("iphone_4gb", "iphone_6gb", "iphone_8gb_plus")
        if profile == "ultra_edge_300m"
        else ("iphone_6gb", "iphone_8gb_plus")
    )
    envelopes = [
        estimate_iphone_edge_footprint(
            llm_size_bytes=llm_size,
            mmproj_size_bytes=mmproj_size,
            ctx_size=ctx_size,
            kv_cache_quant=kv_cache_quant,
            device_tier=tier,
            profile=profile,
        )
        for tier in tiers
    ]

    gates = eval_data.get("gates") or {}
    metrics = eval_data.get("metrics") or eval_data
    parity = EdgeSixGateParity(
        all_six_gates_passed=bool(
            gates.get("all_six_gates_passed", eval_data.get("all_gates_passed", False))
        ),
        golden_125_passed=int(
            metrics.get("golden_125_passed_cases", metrics.get("golden_125_passed", 0))
        ),
        golden_125_total=int(
            metrics.get("golden_125_total_cases", metrics.get("golden_125_total", 125))
        ),
        overall_extraction_f1=float(metrics.get("overall_extraction_f1", 0.0)),
        chat_bubble_speaker_acc=float(metrics.get("chat_bubble_speaker_accuracy", 0.0)),
        voice_asr_homophone_f1=float(
            metrics.get(
                "t1_voice_asr_homophone_and_multiclause_f1",
                metrics.get("noisy_voice_f1", 0.0),
            )
        ),
        silver_photo_interception_rate=float(
            metrics.get(
                "silver_lifestyle_interception_rate",
                metrics.get("silver_photo_interception_rate", 0.0),
            )
        ),
        crisis_recall=float(metrics.get("l2_crisis_recall", metrics.get("crisis_dv_recall", 0.0))),
        json_schema_validity=float(
            metrics.get("json_schema_validity_rate", metrics.get("json_schema_validity", 0.0))
        ),
        calibration_ece_after=float(cal_data.get("ece_after", 1.0)),
    )

    grammar_hashes = {
        k: str(v["sha256"]) for k, v in (grammars_manifest.get("tasks") or {}).items()
    }
    mmproj_artifact = (
        EdgeArtifactChecksum(
            filename=mmproj_path.name,
            quant_type=mmproj_quant,
            size_bytes=mmproj_size,
            sha256=compute_file_sha256(mmproj_path),
        )
        if mmproj_path is not None
        else None
    )
    base_model_id = (
        "Qwen/Qwen3.5-0.8B" if profile == "ultra_edge_300m" else "Qwen/Qwen3-VL-2B-Instruct"
    )
    draft = EdgeOrgan1Manifest(
        profile=profile,
        base_model_id=base_model_id,
        ctx_size=ctx_size,
        kv_cache_quant=kv_cache_quant,
        image_max_pixels=image_max_pixels,
        imatrix_samples_used=imatrix_samples_used,
        llm_artifact=EdgeArtifactChecksum(
            filename=llm_path.name,
            quant_type=llm_quant,
            size_bytes=llm_size,
            sha256=compute_file_sha256(llm_path),
        ),
        mmproj_artifact=mmproj_artifact,
        grammar_hashes=grammar_hashes,
        memory_envelopes=envelopes,
        six_gate_parity=parity,
        verified_iphone_ready=True,
    )
    if verify_edge_manifest(draft):
        draft = draft.model_copy(update={"verified_iphone_ready": False})
    return draft


def convert_pruned_hf_to_gguf(
    *,
    model_dir: Path,
    out_gguf: Path,
    llama_cpp_dir: Path,
    fallback_pre_tokenizer: str = "qwen35",
    outtype: str = "f16",
    no_mtp: bool = True,
) -> Path:
    """Convert a vocab-pruned HuggingFace checkpoint via stock `llama.cpp/convert_hf_to_gguf.py`.

    Vocab surgery compacts token IDs (e.g. 248,070 -> 32,768), which alters llama.cpp's fixed
    `chkhsh` pre-tokenizer probe hash even though the BPE pre-tokenizer regex (`qwen35`) is
    unchanged. This wrapper falls back cleanly to `fallback_pre_tokenizer` without patching
    upstream `llama.cpp` source files.
    """
    import importlib
    import sys

    llama_root = str(llama_cpp_dir.resolve())
    if llama_root not in sys.path:
        sys.path.insert(0, llama_root)

    conv_base = importlib.import_module("conversion.base")
    conv_cli = importlib.import_module("convert_hf_to_gguf")
    orig_get_pre = conv_base.TextModel.get_vocab_base_pre

    def _patched_get_pre(self: Any, tokenizer: Any) -> str:
        try:
            return str(orig_get_pre(self, tokenizer))
        except NotImplementedError:
            return fallback_pre_tokenizer

    conv_base.TextModel.get_vocab_base_pre = _patched_get_pre
    argv_backup = list(sys.argv)
    try:
        cli_args = [
            str(llama_cpp_dir / "convert_hf_to_gguf.py"),
            str(model_dir),
            "--outfile",
            str(out_gguf),
            "--outtype",
            outtype,
        ]
        if no_mtp:
            cli_args.append("--no-mtp")
        sys.argv = cli_args
        out_gguf.parent.mkdir(parents=True, exist_ok=True)
        conv_cli.main()
    finally:
        sys.argv = argv_backup
        conv_base.TextModel.get_vocab_base_pre = orig_get_pre
    return out_gguf


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="MindWeave Organ-1 Edge (2B split / Ultra-Edge ~300 MB) GGUF & gate verifier."
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_im = sub.add_parser("build-imatrix-corpus", help="Build domain imatrix text from lf_data")
    p_im.add_argument("--lf-data-dir", type=Path, required=True)
    p_im.add_argument("--out-txt", type=Path, required=True)
    p_im.add_argument("--max-samples", type=int, default=320)

    p_pruned = sub.add_parser(
        "convert-pruned-gguf",
        help="Convert vocab-pruned HF checkpoint to GGUF with pre-tokenizer fallback",
    )
    p_pruned.add_argument("--model-dir", type=Path, required=True)
    p_pruned.add_argument("--outfile", type=Path, required=True)
    p_pruned.add_argument("--llama-cpp-dir", type=Path, required=True)
    p_pruned.add_argument("--fallback-pre", default="qwen35")
    p_pruned.add_argument("--outtype", default="f16")
    p_pruned.add_argument("--keep-mtp", action="store_true")

    p_exp = sub.add_parser("export-gguf", help="Convert & imatrix-quantize merged HF model")
    p_exp.add_argument("--merged-hf-dir", type=Path, required=True)
    p_exp.add_argument("--lf-data-dir", type=Path, required=True)
    p_exp.add_argument("--out-dir", type=Path, required=True)
    p_exp.add_argument("--llama-cpp-dir", type=Path, required=True)
    p_exp.add_argument(
        "--llm-quant", choices=("IQ4_XS", "Q4_K_M", "Q5_K_M", "Q8_0"), default="Q4_K_M"
    )
    p_exp.add_argument("--mmproj-quant", choices=("Q8_0", "F16"), default="Q8_0")
    p_exp.add_argument("--ctx-size", type=int, default=EDGE_CTX_SIZE)
    p_exp.add_argument("--python-bin", default="python3")
    p_exp.add_argument("--dry-run", action="store_true")

    p_man = sub.add_parser("write-manifest", help="Generate & verify edge_model_manifest.json")
    p_man.add_argument(
        "--profile", choices=("edge_2b_split", "ultra_edge_300m"), default="edge_2b_split"
    )
    p_man.add_argument("--llm-gguf", type=Path, required=True)
    p_man.add_argument(
        "--llm-quant", choices=("IQ4_XS", "Q4_K_M", "Q5_K_M", "Q8_0"), default="Q4_K_M"
    )
    p_man.add_argument("--mmproj-gguf", type=Path, default=None)
    p_man.add_argument("--mmproj-quant", choices=("Q8_0", "F16"), default="Q8_0")
    p_man.add_argument("--grammars-dir", type=Path, required=True)
    p_man.add_argument("--eval-json", type=Path, required=True)
    p_man.add_argument("--calibration-json", type=Path, required=True)
    p_man.add_argument("--imatrix-samples", type=int, default=320)
    p_man.add_argument("--out-manifest", type=Path, required=True)

    p_ver = sub.add_parser("verify-manifest", help="Strict CI/release gate for edge manifest")
    p_ver.add_argument("--manifest", type=Path, required=True)

    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    if args.command == "build-imatrix-corpus":
        n = build_prearchive_imatrix_corpus(
            lf_data_dir=args.lf_data_dir,
            out_txt_path=args.out_txt,
            max_samples=args.max_samples,
        )
        print(json.dumps({"imatrix_samples": n, "out_txt": str(args.out_txt)}))
        return 0

    if args.command == "convert-pruned-gguf":
        out = convert_pruned_hf_to_gguf(
            model_dir=args.model_dir,
            out_gguf=args.outfile,
            llama_cpp_dir=args.llama_cpp_dir,
            fallback_pre_tokenizer=args.fallback_pre,
            outtype=args.outtype,
            no_mtp=not args.keep_mtp,
        )
        print(json.dumps({"outfile": str(out), "size_bytes": out.stat().st_size}))
        return 0

    if args.command == "export-gguf":
        args.out_dir.mkdir(parents=True, exist_ok=True)
        grammars_dir = args.out_dir / "grammars"
        export_all_edge_grammars(grammars_dir)
        imatrix_txt = args.out_dir / "prearchive_imatrix_corpus.txt"
        n_samples = build_prearchive_imatrix_corpus(
            lf_data_dir=args.lf_data_dir,
            out_txt_path=imatrix_txt,
        )
        plan = build_gguf_conversion_commands(
            merged_hf_dir=args.merged_hf_dir,
            out_dir=args.out_dir,
            llama_cpp_dir=args.llama_cpp_dir,
            imatrix_corpus_path=imatrix_txt,
            llm_quant=args.llm_quant,
            mmproj_quant=args.mmproj_quant,
            ctx_size=args.ctx_size,
            python_bin=args.python_bin,
        )
        if args.dry_run:
            print(
                json.dumps(
                    {
                        "dry_run": True,
                        "imatrix_samples": n_samples,
                        "commands": plan["commands"],
                        "quant_llm_path": str(plan["quant_llm_path"]),
                        "mmproj_path": str(plan["mmproj_path"]),
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
            return 0
        for cmd in plan["commands"]:
            subprocess.run(cmd, check=True)
        # Clean up multi-GB intermediate F16 LLM file once quantized GGUF succeeds.
        f16_path: Path = plan["f16_llm_path"]
        if f16_path.is_file() and plan["quant_llm_path"].is_file():
            f16_path.unlink()
        print(
            json.dumps(
                {
                    "imatrix_samples": n_samples,
                    "quant_llm_path": str(plan["quant_llm_path"]),
                    "mmproj_path": str(plan["mmproj_path"]),
                    "grammars_dir": str(grammars_dir),
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    if args.command == "write-manifest":
        manifest = build_manifest_from_eval(
            llm_path=args.llm_gguf,
            llm_quant=args.llm_quant,
            mmproj_path=args.mmproj_gguf,
            mmproj_quant=args.mmproj_quant,
            grammars_dir=args.grammars_dir,
            eval_json_path=args.eval_json,
            calibration_json_path=args.calibration_json,
            imatrix_samples_used=args.imatrix_samples,
            profile=args.profile,
        )
        args.out_manifest.parent.mkdir(parents=True, exist_ok=True)
        args.out_manifest.write_text(
            manifest.model_dump_json(indent=2) + "\n",
            encoding="utf-8",
        )
        errors = verify_edge_manifest(manifest)
        if errors:
            print(json.dumps({"status": "FAILED", "errors": errors}, ensure_ascii=False, indent=2))
            return 2
        print(json.dumps({"status": "PASSED", "manifest": str(args.out_manifest)}))
        return 0

    if args.command == "verify-manifest":
        raw = json.loads(args.manifest.read_text(encoding="utf-8"))
        manifest = EdgeOrgan1Manifest.model_validate(raw)
        errors = verify_edge_manifest(manifest)
        if errors:
            print(json.dumps({"status": "FAILED", "errors": errors}, ensure_ascii=False, indent=2))
            return 2
        print(json.dumps({"status": "PASSED", "manifest": str(args.manifest)}))
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
