"""Step B5 (`Colab G4 96 GB`) User-Confirmed Option B: Merge `BF16` LoRA & Export `24 GB L4`-Ready
Universal `W4A16` 4-Bit Whole Model (`Karkanors/mw-cupid-muse-glimmer-30b-w4a16`).

Pipeline:
1. Merge lossless `BF16` PEFT LoRA adapter into `meta-models/Muse-Glimmer-1.5-30B` (`safe_merge=True`).
2. Protect `1.8B` `ViT-G/14` (`muse_glimmer_vision`), multimodal projector, `lm_head`, `embed_tokens`,
   and all RMSNorm / LayerNorm weights in `BF16`/`FP16`.
3. Quantize all `52` `muse_glimmer_text` linear projections (`q_proj`, `k_proj`, `v_proj`, `o_proj`,
   `gate_proj`, `up_proj`, `down_proj`) into universal `W4A16` (`compressed-tensors` 4-bit symmetric
   group-128 via `llmcompressor`, `Apache-2.0`) calibrated on `256` stratified Cupid `ATEM` samples
   (with automatic `bitsandbytes NF4` safetensors fallback). Hardware-locked `NVFP4` is strictly
   excluded so the exported checkpoint runs natively on `24 GB L4` (Ada SM89) and `A100` (SM80).
4. Spawn a fresh CUDA subprocess capped at `torch.cuda.set_per_process_memory_fraction(20 / 96)`
   (`< 20.0 GB` VRAM) and execute a 10-turn multi-channel `ATEM` smoke check.
5. Record per-shard SHA-256 checksums (`export_manifest.json`) and push to Private Hugging Face
   `Karkanors/mw-cupid-muse-glimmer-30b-w4a16` (reading `$HF_TOKEN` strictly from `os.environ`
   without ever echoing or logging secrets).
"""

from __future__ import annotations

import argparse
import collections
import datetime as dt
import hashlib
import importlib.util
import json
import os
import re
import subprocess
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, Final

from ml.lora.build_cupid_muse_worlds import render_cupid_glimmer_prompt
from ml.lora.train_cupid_glimmer_g4 import (
    DEFAULT_BASE_MODEL_ID,
    TEXT_LINEAR_TARGET_SUFFIXES,
    _lazy_gpu_import,
    _load_jsonl_rows,
    is_frozen_vision_param_name,
)

from mindweave.ai.schemas.contracts import CompanionChatOutput
from mindweave.modules.companion.domain.atem_protocol import AtemStreamingParser

TARGET_HF_W4A16_REPO: Final[str] = "Karkanors/mw-cupid-muse-glimmer-30b-w4a16"
L4_VRAM_ENVELOPE_MAX_GB: Final[float] = 20.0
G4_VRAM_TOTAL_GB: Final[float] = 96.0
L4_MEMORY_FRACTION_ON_G4: Final[float] = L4_VRAM_ENVELOPE_MAX_GB / G4_VRAM_TOTAL_GB
EXPECTED_TEXT_LAYERS: Final[int] = 52
GLIMMER_REQUIRED_STOP_TOKENS: Final[tuple[str, ...]] = (
    "<|im_end|>",
    "<|im_start|>",
    "<|end_of_text|>",
    "<|eot|>",
)

ALLOWED_UNIVERSAL_4BIT_FORMATS: Final[frozenset[str]] = frozenset(
    {
        "compressed-tensors-w4a16-g128",
        "bitsandbytes-nf4",
    }
)

_TEXT_LAYER_INDEX_RE: Final[re.Pattern[str]] = re.compile(r"(?:^|\.)(?:layers|blocks)\.(\d+)\.")
_SHA256_HEX_RE: Final[re.Pattern[str]] = re.compile(r"^[0-9a-f]{64}$")
_QUANTIZED_CLASS_OR_DTYPE_TOKENS: Final[tuple[str, ...]] = (
    "compressedlinear",
    "linear4bit",
    "params4bit",
    "quantlinear",
    "int4",
    "int8",
    "uint8",
    "qint",
)

_SMOKE_PROMPTS_10: Final[tuple[tuple[str, str], ...]] = (
    ("low", "周末阿泽在群里问去不去排练房坐坐，我这周加班有点犯懒，帮我翻翻上次排练聊了啥？"),
    ("medium", "好久没看我们合租客厅小分队那页了，最近大家一块聚会的状态怎么样？"),
    ("low", "新加的社团朋友钟书川约周日喝手冲，手帐里记没记过他平时爱聊什么话题？"),
    ("high", "那个爱甩锅的同事刚才又口头赖账，帮我核对一下留痕时间戳，绝不替他找借口。"),
    ("low", "刚跟老搭子在江边吹完晚风走回住处，紧绷了一周终于松快下来，单纯跟你分享一下。"),
    ("low", "今晚准备跟室友去巷口点宵夜，帮我查查他吃饭有没有什么过敏忌口？"),
    ("medium", "帮我拟一张周末徒步小聚的计划卡片，看看大家最近有没有空。"),
    ("high", "帮我查看一下那张导入截图原文写了啥，只核对事实千万别改任何手帐档案。"),
    ("low", "这几天换季总觉得提不起劲，也不想要什么大道理建议，就想随便聊两句。"),
    ("medium", "下礼拜老友过生日，帮我翻翻手帐里他之前随口提过的心愿单？"),
)


def should_quantize_cupid_linear_module(
    module_name: str,
    *,
    num_text_layers: int = EXPECTED_TEXT_LAYERS,
) -> bool:
    """Return True iff `module_name` is one of the 52 `muse_glimmer_text` linear projections."""
    clean = module_name.strip()
    lowered = clean.lower()
    if not clean or is_frozen_vision_param_name(lowered):
        return False

    leaf = lowered.rsplit(".", 1)[-1]
    if leaf in ("lm_head", "embed_tokens", "wte", "wpe") or "norm" in leaf:
        return False
    if leaf not in TEXT_LINEAR_TARGET_SUFFIXES:
        return False

    match = _TEXT_LAYER_INDEX_RE.search(lowered)
    if match is None:
        return False
    layer_idx = int(match.group(1))
    return 0 <= layer_idx < num_text_layers


def build_llmcompressor_w4a16_ignore_list(
    module_names: Sequence[str],
    *,
    num_text_layers: int = EXPECTED_TEXT_LAYERS,
) -> list[str]:
    """Build explicit protection list for `muse_glimmer_vision`, `lm_head`, embeddings, and norms."""
    ignored: set[str] = {"lm_head"}
    for name in module_names:
        clean = name.strip()
        if clean and not should_quantize_cupid_linear_module(
            clean,
            num_text_layers=num_text_layers,
        ):
            ignored.add(clean)
    return sorted(ignored)


def audit_quantization_target_coverage(
    all_linear_names: Sequence[str],
    *,
    expected_layers: int = EXPECTED_TEXT_LAYERS,
) -> dict[str, Any]:
    """Assert quantization target selection covers all `expected_layers` text layers and protects vision/lm_head."""
    quantized_modules = [
        name.strip()
        for name in all_linear_names
        if should_quantize_cupid_linear_module(name, num_text_layers=expected_layers)
    ]
    matched_layers: set[int] = set()
    vision_and_lm_head_protected = True

    for mod_name in quantized_modules:
        lowered = mod_name.lower()
        leaf = lowered.rsplit(".", 1)[-1]
        if (
            is_frozen_vision_param_name(lowered)
            or leaf in ("lm_head", "embed_tokens")
            or "norm" in leaf
        ):
            vision_and_lm_head_protected = False
        m_idx = _TEXT_LAYER_INDEX_RE.search(lowered)
        if m_idx is not None:
            matched_layers.add(int(m_idx.group(1)))

    if not vision_and_lm_head_protected:
        raise RuntimeError(
            "Quantization target audit failed: vision tower, lm_head, or norm module leaked into target set!"
        )
    if len(matched_layers) != expected_layers or not quantized_modules:
        raise RuntimeError(
            f"Quantization target audit failed: matched {len(matched_layers)} distinct text layers "
            f"(expected {expected_layers}) across {len(quantized_modules)} linear modules."
        )

    return {
        "expected_layers": expected_layers,
        "matched_layer_count": len(matched_layers),
        "quantized_linear_count": len(quantized_modules),
        "vision_and_lm_head_protected": vision_and_lm_head_protected,
    }


def _is_module_record_4bit_quantized(class_name: str, dtype_str: str | None) -> bool:
    cls_low = class_name.lower()
    dt_low = (dtype_str or "").lower()
    return any(tok in cls_low or tok in dt_low for tok in _QUANTIZED_CLASS_OR_DTYPE_TOKENS)


def inspect_loaded_4bit_model_protection(
    module_records: Sequence[tuple[str, str, str | None]],
    *,
    expected_layers: int = EXPECTED_TEXT_LAYERS,
) -> tuple[int, bool]:
    """Dynamically count quantized text layers & verify `vision` / `lm_head` / `norm` remain unquantized."""
    quantized_layers: set[int] = set()
    protected_ok = True
    saw_protected_module = False

    for mod_name, cls_name, dtype_str in module_records:
        clean = mod_name.strip()
        if not clean:
            continue
        lowered = clean.lower()
        leaf = lowered.rsplit(".", 1)[-1]
        is_q = _is_module_record_4bit_quantized(cls_name, dtype_str)

        if (
            is_frozen_vision_param_name(lowered)
            or leaf in ("lm_head", "embed_tokens")
            or "norm" in leaf
        ):
            saw_protected_module = True
            if is_q:
                protected_ok = False
        elif should_quantize_cupid_linear_module(clean, num_text_layers=expected_layers) and is_q:
            m_idx = _TEXT_LAYER_INDEX_RE.search(lowered)
            if m_idx is not None:
                quantized_layers.add(int(m_idx.group(1)))

    return len(quantized_layers), (protected_ok and saw_protected_module)


def _collect_live_model_module_records(model: Any) -> list[tuple[str, str, str | None]]:
    records: list[tuple[str, str, str | None]] = []
    for mod_name, mod in model.named_modules():
        if not mod_name:
            continue
        cls_name = type(mod).__name__
        dtype_tokens: list[str] = []
        for attr_name in ("weight", "weight_packed", "qweight"):
            tensor_obj = getattr(mod, attr_name, None)
            if tensor_obj is not None:
                dtype_tokens.append(
                    f"{attr_name}:{type(tensor_obj).__name__}:{getattr(tensor_obj, 'dtype', '')}"
                )
        if not dtype_tokens:
            continue
        records.append((mod_name, cls_name, ",".join(dtype_tokens)))
    return records


def build_w4a16_calibration_samples(
    sft_rows: Sequence[Mapping[str, Any]],
    *,
    num_samples: int = 256,
) -> list[str]:
    """Select `256` unique, family-stratified `ATEM` trajectories for `W4A16` Hessian calibration."""
    if num_samples < 1:
        raise ValueError(f"num_samples must be >= 1, got {num_samples}")

    buckets: dict[str, collections.deque[str]] = {}
    family_order: list[str] = []
    seen_texts: set[str] = set()

    for row in sft_rows:
        txt = str(row.get("rendered_text") or "").strip()
        if not txt or txt in seen_texts:
            continue
        seen_texts.add(txt)
        fam = str(row.get("trajectory_family") or "default")
        if fam not in buckets:
            buckets[fam] = collections.deque()
            family_order.append(fam)
        buckets[fam].append(txt)

    selected: list[str] = []
    while len(selected) < num_samples and any(buckets[f] for f in family_order):
        for fam in family_order:
            if buckets[fam]:
                selected.append(buckets[fam].popleft())
                if len(selected) >= num_samples:
                    break
    return selected


def verify_l4_memory_envelope_and_smoke(
    report: Mapping[str, Any],
    *,
    max_vram_gb: float = L4_VRAM_ENVELOPE_MAX_GB,
    required_turns: int = 10,
    expected_layers: int = EXPECTED_TEXT_LAYERS,
    require_stop_tokens: bool = False,
) -> tuple[bool, list[str]]:
    """Verify exported 4-bit checkpoint meets universal `24 GB L4` `< 20 GB` VRAM, stop-token & `ATEM` gates."""
    errors: list[str] = []

    q_fmt = str(report.get("quantization_format") or "").strip().lower()
    if q_fmt not in ALLOWED_UNIVERSAL_4BIT_FORMATS:
        errors.append(
            f"Unsupported quantization_format {q_fmt!r}; must be one of "
            f"{sorted(ALLOWED_UNIVERSAL_4BIT_FORMATS)} (Blackwell-only NVFP4 cannot run on 24GB L4)"
        )

    mem_frac = float(report.get("memory_fraction_cap") or 0.0)
    if mem_frac <= 0.0 or mem_frac > L4_MEMORY_FRACTION_ON_G4 + 1e-6:
        errors.append(
            f"memory_fraction_cap {mem_frac:.6f} exceeds 20/96 ({L4_MEMORY_FRACTION_ON_G4:.6f}) L4 cap"
        )

    peak_alloc = float(report.get("peak_allocated_gb") or 0.0)
    peak_res = float(report.get("peak_reserved_gb") or 0.0)
    if peak_alloc <= 0.0 or peak_alloc >= max_vram_gb:
        errors.append(
            f"peak_allocated_gb {peak_alloc:.3f} GB violated < {max_vram_gb:.1f} GB L4 envelope"
        )
    if peak_res <= 0.0 or peak_res > max_vram_gb:
        errors.append(
            f"peak_reserved_gb {peak_res:.3f} GB violated <= {max_vram_gb:.1f} GB L4 envelope"
        )

    done_turns = int(report.get("smoke_turns_completed") or 0)
    valid_turns = int(report.get("smoke_turns_valid_atem") or 0)
    if done_turns < required_turns or valid_turns != done_turns:
        if 0 < valid_turns < done_turns:
            errors.append(
                f"Partial ATEM smoke pass rejected: valid={valid_turns}/{done_turns} "
                f"(strict {required_turns}/{required_turns} required for verified_l4_ready)"
            )
        else:
            errors.append(
                f"10-turn ATEM smoke gate failed: valid={valid_turns}/{done_turns} (required {required_turns})"
            )

    q_layers = int(report.get("quantized_text_layers") or 0)
    if q_layers != expected_layers:
        errors.append(
            f"Expected {expected_layers} quantized muse_glimmer_text layers, got {q_layers}"
        )

    if report.get("vision_and_lm_head_protected") is not True:
        errors.append("vision_and_lm_head_protected must be True")

    if require_stop_tokens or ("stop_tokens" in report):
        raw_stops = report.get("stop_tokens")
        stop_set = (
            {str(tok) for tok in raw_stops}
            if isinstance(raw_stops, Sequence) and not isinstance(raw_stops, str)
            else set()
        )
        missing_stops = [tok for tok in GLIMMER_REQUIRED_STOP_TOKENS if tok not in stop_set]
        if missing_stops:
            errors.append(f"Missing required Glimmer stop_tokens: {missing_stops}")

    shas = report.get("safetensors_sha256")
    if not isinstance(shas, Mapping) or not shas:
        errors.append("safetensors_sha256 manifest is empty")
    else:
        for fname, digest in shas.items():
            if not str(fname).endswith(".safetensors") or not _SHA256_HEX_RE.fullmatch(str(digest)):
                errors.append(f"Invalid safetensors_sha256 entry for {fname!r}")
                break

    if report.get("verified_l4_ready") is True and errors:
        errors.append(
            "Manifest claims verified_l4_ready=True despite failed L4/ATEM verification gate(s)"
        )

    return (len(errors) == 0), errors


def _compute_safetensors_sha256(export_dir: Path) -> dict[str, str]:
    digests: dict[str, str] = {}
    for shard in sorted(export_dir.glob("*.safetensors")):
        h = hashlib.sha256()
        with shard.open("rb") as fh:
            while True:
                chunk = fh.read(8 * 1024 * 1024)
                if not chunk:
                    break
                h.update(chunk)
        digests[shard.name] = h.hexdigest()
    return digests


_ATEM_EOS_STOP_MARKERS: Final[tuple[str, ...]] = (
    *GLIMMER_REQUIRED_STOP_TOKENS,
    "<|endoftext|>",
)
_ATEM_CLOSE_CALL_TAG: Final[str] = "</atem:function_calls>"
_ATEM_USER_CHANNEL_HEADER: Final[str] = "<|channel|>user"


def truncate_atem_first_turn_output(raw_out: str) -> str:
    """Deterministically truncate a single ATEM assistant turn without cutting unclosed tags.

    Halts cleanly at:
    1. Earliest EOS turn marker (`GLIMMER_REQUIRED_STOP_TOKENS` + `<|endoftext|>`);
    2. Immediately after the first closed `</atem:function_calls>` block (preventing greedy
       eager `model.generate` from hallucinating a second unclosed `<atem...` continuation);
    3. At `<|end|>` closing a `<|channel|>user` reply block.
    """
    if not raw_out:
        return ""
    clipped = raw_out
    for stop_tok in _ATEM_EOS_STOP_MARKERS:
        pos = clipped.find(stop_tok)
        if pos != -1:
            clipped = clipped[:pos]

    close_call_idx = clipped.find(_ATEM_CLOSE_CALL_TAG)
    user_chan_idx = clipped.find(_ATEM_USER_CHANNEL_HEADER)
    if close_call_idx != -1 and (user_chan_idx == -1 or close_call_idx < user_chan_idx):
        return clipped[: close_call_idx + len(_ATEM_CLOSE_CALL_TAG)]

    if user_chan_idx != -1:
        after_user = user_chan_idx + len(_ATEM_USER_CHANNEL_HEADER)
        end_after_user = clipped.find("<|end|>", after_user)
        if end_after_user != -1:
            return clipped[:end_after_user]

    return clipped


def _has_completed_first_atem_turn(decoded_gen: str) -> bool:
    if not decoded_gen:
        return False
    if any(tok in decoded_gen for tok in _ATEM_EOS_STOP_MARKERS):
        return True
    if _ATEM_CLOSE_CALL_TAG in decoded_gen:
        return True
    user_idx = decoded_gen.find(_ATEM_USER_CHANNEL_HEADER)
    if user_idx != -1 and "<|end|>" in decoded_gen[user_idx + len(_ATEM_USER_CHANNEL_HEADER) :]:
        return True
    return False


def _build_atem_stopping_criteria_list(tf_mod: Any, tokenizer: Any, prompt_len: int) -> Any:
    """Build byte-fragment-safe decoded suffix `StoppingCriteriaList` (avoids HF #46519)."""
    base_cls = getattr(tf_mod, "StoppingCriteria", object)
    list_cls = getattr(tf_mod, "StoppingCriteriaList", list)

    class _DecodedAtemTurnStop(base_cls):  # type: ignore[valid-type, misc]
        def __call__(self, input_ids: Any, scores: Any, **kwargs: Any) -> bool:
            gen_slice = input_ids[0][prompt_len:]
            if len(gen_slice) == 0:
                return False
            decoded = str(tokenizer.decode(gen_slice, skip_special_tokens=False))
            return _has_completed_first_atem_turn(decoded)

    return list_cls([_DecodedAtemTurnStop()])


def _extract_expected_text_layers(cfg: Any) -> int:
    text_cfg = getattr(cfg, "text_config", cfg)
    for attr in ("num_hidden_layers", "num_layers", "n_layer", "depth"):
        val = getattr(text_cfg, attr, None)
        if isinstance(val, int) and val > 0:
            return val
    return EXPECTED_TEXT_LAYERS


def run_isolated_20gb_l4_smoke_check(
    *,
    export_dir: Path,
    quantization_format: str,
    out_smoke_json: Path,
) -> int:
    """Execute inside a fresh Python process: enforce `20 / 96` VRAM cap and run 10 `ATEM` turns."""
    torch = _lazy_gpu_import("torch")
    tf_mod = _lazy_gpu_import("transformers")

    if not bool(torch.cuda.is_available()):
        raise RuntimeError("CUDA GPU required for 20 GB L4-envelope smoke verification")

    # Enforce hard 20 GB cap on 96 GB G4 BEFORE allocating any model tensors!
    torch.cuda.set_per_process_memory_fraction(L4_MEMORY_FRACTION_ON_G4, device=0)
    torch.cuda.reset_peak_memory_stats(0)

    tokenizer = tf_mod.AutoTokenizer.from_pretrained(str(export_dir), trust_remote_code=True)
    cfg = tf_mod.AutoConfig.from_pretrained(str(export_dir), trust_remote_code=True)
    expected_layers = _extract_expected_text_layers(cfg)
    model_cls: Any = tf_mod.AutoModelForCausalLM
    vlm_cls = getattr(tf_mod, "AutoModelForImageTextToText", None)
    if vlm_cls is not None and (
        hasattr(cfg, "vision_config")
        or "ConditionalGeneration" in str(getattr(cfg, "architectures", []))
    ):
        model_cls = vlm_cls

    model = model_cls.from_pretrained(
        str(export_dir),
        torch_dtype=torch.bfloat16,
        device_map={"": 0},
        trust_remote_code=True,
    )
    model.eval()
    dyn_q_layers, dyn_protected = inspect_loaded_4bit_model_protection(
        _collect_live_model_module_records(model),
        expected_layers=expected_layers,
    )

    valid_atem = 0
    for effort, user_msg in _SMOKE_PROMPTS_10:
        rendered = render_cupid_glimmer_prompt(
            messages=[{"role": "user", "content": user_msg}],
            current_local_date="2026-12-26",
            reasoning_effort=effort,
            add_generation_prompt=True,
        )
        inputs = tokenizer(rendered, return_tensors="pt").to("cuda")
        prompt_len = int(inputs["input_ids"].shape[1])
        stop_criteria = _build_atem_stopping_criteria_list(tf_mod, tokenizer, prompt_len)
        with torch.inference_mode():
            gen_ids = model.generate(
                **inputs,
                max_new_tokens=512,
                do_sample=False,
                pad_token_id=tokenizer.pad_token_id or tokenizer.eos_token_id,
                stopping_criteria=stop_criteria,
            )
        new_toks = gen_ids[0][prompt_len:]
        raw_out = truncate_atem_first_turn_output(
            tokenizer.decode(new_toks, skip_special_tokens=False)
        )

        parser = AtemStreamingParser()
        parser.feed(raw_out)
        parsed = parser.finalize()
        if not parser.has_malformed_tool_call:
            if parsed.tool_calls:
                valid_atem += 1
            elif parsed.user_text.strip():
                is_valid_schema = False
                try:
                    CompanionChatOutput.model_validate_json(parsed.user_text.strip())
                    is_valid_schema = True
                except ValueError:
                    is_valid_schema = False
                if is_valid_schema:
                    valid_atem += 1

    peak_alloc_gb = round(torch.cuda.max_memory_allocated(0) / float(1024**3), 4)
    peak_res_gb = round(torch.cuda.max_memory_reserved(0) / float(1024**3), 4)
    shas = _compute_safetensors_sha256(export_dir)
    total_smoke = len(_SMOKE_PROMPTS_10)
    smoke_pass_status = (
        "full_pass"
        if valid_atem == total_smoke
        else ("partial_pass" if valid_atem > 0 else "failed")
    )

    report: dict[str, Any] = {
        "generated_at_utc": dt.datetime.now(dt.UTC).isoformat(),
        "target_hf_repo": TARGET_HF_W4A16_REPO,
        "quantization_format": quantization_format,
        "memory_fraction_cap": L4_MEMORY_FRACTION_ON_G4,
        "peak_allocated_gb": peak_alloc_gb,
        "peak_reserved_gb": peak_res_gb,
        "smoke_turns_completed": total_smoke,
        "smoke_turns_valid_atem": valid_atem,
        "smoke_pass_status": smoke_pass_status,
        "expected_text_layers": expected_layers,
        "quantized_text_layers": dyn_q_layers,
        "vision_and_lm_head_protected": dyn_protected,
        "stop_tokens": list(GLIMMER_REQUIRED_STOP_TOKENS),
        "safetensors_sha256": shas,
    }
    ok, errs = verify_l4_memory_envelope_and_smoke(
        report,
        expected_layers=expected_layers,
        require_stop_tokens=True,
    )
    report["verified"] = ok
    report["verified_l4_ready"] = ok
    report["errors"] = errs
    out_smoke_json.parent.mkdir(parents=True, exist_ok=True)
    out_smoke_json.write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return 0 if ok else 2


def run_step_b5_export_4bit(
    *,
    base_model_id: str,
    lora_adapter_dir: Path,
    sft_calibration_jsonl: Path,
    merged_bf16_dir: Path,
    export_4bit_dir: Path,
    hf_repo_id: str = TARGET_HF_W4A16_REPO,
    push_to_hf: bool = False,
) -> dict[str, Any]:
    """Merge `BF16` LoRA, quantize 52 text layers to `W4A16`, verify `< 20 GB` L4 cap, & push to HF."""
    import gc

    torch = _lazy_gpu_import("torch")
    peft_mod = _lazy_gpu_import("peft")
    tf_mod = _lazy_gpu_import("transformers")

    export_manifest_path = export_4bit_dir / "export_manifest.json"
    tokenizer = tf_mod.AutoTokenizer.from_pretrained(base_model_id, trust_remote_code=True)

    # Step B5.1: Lossless BF16 LoRA merge (safe_merge=True checks NaN/Inf)
    if not (merged_bf16_dir / "config.json").is_file():
        merged_bf16_dir.mkdir(parents=True, exist_ok=True)
        cfg = tf_mod.AutoConfig.from_pretrained(base_model_id, trust_remote_code=True)
        model_cls: Any = tf_mod.AutoModelForCausalLM
        vlm_cls = getattr(tf_mod, "AutoModelForImageTextToText", None)
        if vlm_cls is not None and (
            hasattr(cfg, "vision_config")
            or "ConditionalGeneration" in str(getattr(cfg, "architectures", []))
        ):
            model_cls = vlm_cls

        base_model = model_cls.from_pretrained(
            base_model_id,
            torch_dtype=torch.bfloat16,
            device_map={"": 0},
            trust_remote_code=True,
        )
        peft_model = peft_mod.PeftModel.from_pretrained(base_model, str(lora_adapter_dir))
        merged_model = peft_model.merge_and_unload(safe_merge=True)
        merged_model.save_pretrained(str(merged_bf16_dir), safe_serialization=True)
        tokenizer.save_pretrained(str(merged_bf16_dir))

        tpl_src = Path(__file__).resolve().parent / "templates" / "cupid_glimmer.jinja"
        if tpl_src.is_file():
            (merged_bf16_dir / "chat_template.jinja").write_text(
                tpl_src.read_text(encoding="utf-8"),
                encoding="utf-8",
            )
        del merged_model, peft_model, base_model
        gc.collect()
        torch.cuda.empty_cache()

    # Discover exact module hierarchy to protect vision, projector, lm_head, embeddings & norms
    cfg_merged = tf_mod.AutoConfig.from_pretrained(str(merged_bf16_dir), trust_remote_code=True)
    expected_layers = _extract_expected_text_layers(cfg_merged)
    meta_cls: Any = tf_mod.AutoModelForCausalLM
    vlm_meta_cls = getattr(tf_mod, "AutoModelForImageTextToText", None)
    if vlm_meta_cls is not None and (
        hasattr(cfg_merged, "vision_config")
        or "ConditionalGeneration" in str(getattr(cfg_merged, "architectures", []))
    ):
        meta_cls = vlm_meta_cls

    with torch.device("meta"):
        skeleton_model = meta_cls.from_config(cfg_merged, trust_remote_code=True)
    all_linear_names = [
        name for name, mod in skeleton_model.named_modules() if isinstance(mod, torch.nn.Linear)
    ]
    del skeleton_model
    target_audit = audit_quantization_target_coverage(
        all_linear_names,
        expected_layers=expected_layers,
    )
    ignore_list = build_llmcompressor_w4a16_ignore_list(
        all_linear_names,
        num_text_layers=expected_layers,
    )

    cal_rows = _load_jsonl_rows(sft_calibration_jsonl)
    cal_texts = build_w4a16_calibration_samples(cal_rows, num_samples=256)

    # Step B5.2: Universal W4A16 4-bit symmetric group-128 quantization (with NF4 fallback)
    export_4bit_dir.mkdir(parents=True, exist_ok=True)
    quant_format = "compressed-tensors-w4a16-g128"

    if not list(export_4bit_dir.glob("*.safetensors")):
        used_llmcompressor = False
        if importlib.util.find_spec("llmcompressor") is not None:
            try:
                ds_mod = _lazy_gpu_import("datasets")
                llmc_mod = _lazy_gpu_import("llmcompressor")
                llmc_q_mod = _lazy_gpu_import("llmcompressor.modifiers.quantization")

                cal_ds = ds_mod.Dataset.from_dict({"text": cal_texts})
                recipe = llmc_q_mod.GPTQModifier(
                    targets="Linear",
                    scheme="W4A16",
                    ignore=ignore_list,
                )
                preloaded_model = meta_cls.from_pretrained(
                    str(merged_bf16_dir),
                    torch_dtype=torch.bfloat16,
                    device_map="cpu",
                    trust_remote_code=True,
                )
                llmc_mod.oneshot(
                    model=preloaded_model,
                    tokenizer=tokenizer,
                    tie_word_embeddings=False,
                    dataset=cal_ds,
                    recipe=recipe,
                    max_seq_length=2048,
                    num_calibration_samples=len(cal_texts),
                    output_dir=str(export_4bit_dir),
                    trust_remote_code_model=True,
                )
                del preloaded_model
                gc.collect()
                torch.cuda.empty_cache()
                tokenizer.save_pretrained(str(export_4bit_dir))
                used_llmcompressor = True
            except Exception as exc:
                sys.stderr.write(
                    f"[Step B5] llmcompressor W4A16 raised {type(exc).__name__}: {exc}; "
                    "activating verified bitsandbytes NF4 safetensors fallback.\n"
                )
                gc.collect()
                torch.cuda.empty_cache()

        if not used_llmcompressor:
            quant_format = "bitsandbytes-nf4"
            bnb_cfg = tf_mod.BitsAndBytesConfig(
                load_in_4bit=True,
                bnb_4bit_quant_type="nf4",
                bnb_4bit_use_double_quant=True,
                bnb_4bit_compute_dtype=torch.bfloat16,
                llm_int8_skip_modules=ignore_list,
            )
            q_model = meta_cls.from_pretrained(
                str(merged_bf16_dir),
                quantization_config=bnb_cfg,
                device_map={"": 0},
                trust_remote_code=True,
            )
            q_model.save_pretrained(str(export_4bit_dir), safe_serialization=True)
            tokenizer.save_pretrained(str(export_4bit_dir))
            del q_model
            gc.collect()
            torch.cuda.empty_cache()

        tpl_src = Path(__file__).resolve().parent / "templates" / "cupid_glimmer.jinja"
        if tpl_src.is_file():
            (export_4bit_dir / "chat_template.jinja").write_text(
                tpl_src.read_text(encoding="utf-8"),
                encoding="utf-8",
            )
        proc_src = merged_bf16_dir / "processor_config.json"
        if proc_src.is_file() and not (export_4bit_dir / "processor_config.json").is_file():
            (export_4bit_dir / "processor_config.json").write_text(
                proc_src.read_text(encoding="utf-8"),
                encoding="utf-8",
            )
    elif (export_4bit_dir / "config.json").is_file():
        saved_cfg = json.loads((export_4bit_dir / "config.json").read_text(encoding="utf-8"))
        q_cfg = saved_cfg.get("quantization_config") or {}
        if str(q_cfg.get("quant_method") or "").lower() == "bitsandbytes":
            quant_format = "bitsandbytes-nf4"

    # Step B5.3: Isolated subprocess < 20 GB (20/96) L4-envelope 10-turn ATEM smoke gate
    smoke_json = export_4bit_dir / "l4_20gb_smoke_report.json"
    subprocess.run(
        [
            sys.executable,
            "-m",
            "ml.lora.export_cupid_4bit_g4",
            "smoke-check-20gb",
            "--export-dir",
            str(export_4bit_dir),
            "--quantization-format",
            quant_format,
            "--out-json",
            str(smoke_json),
        ],
        check=True,
    )
    smoke_report = json.loads(smoke_json.read_text(encoding="utf-8"))
    ok, errs = verify_l4_memory_envelope_and_smoke(
        smoke_report,
        expected_layers=expected_layers,
        require_stop_tokens=True,
    )
    if not ok:
        raise RuntimeError(f"Step B5 20 GB L4-envelope smoke gate failed: {errs}")

    smoke_report["target_coverage_audit"] = target_audit
    smoke_report["verified_l4_ready"] = True
    smoke_report["hf_repo_id"] = hf_repo_id
    smoke_report["hf_pushed"] = bool(push_to_hf)
    smoke_report["hf_commit_sha"] = None
    # Write export_manifest.json BEFORE upload_folder so it is persisted inside the remote HF repo!
    export_manifest_path.write_text(
        json.dumps(smoke_report, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    # Step B5.4: Secret-safe Private Hugging Face upload (never prints or logs $HF_TOKEN)
    hf_commit_oid: str | None = None
    if push_to_hf:
        raw_token = os.environ.get("HF_TOKEN", "").strip()
        if not raw_token:
            raise RuntimeError("push_to_hf=True requires $HF_TOKEN in environment")
        hf_hub = _lazy_gpu_import("huggingface_hub")

        api = hf_hub.HfApi(token=raw_token)
        api.create_repo(repo_id=hf_repo_id, repo_type="model", private=True, exist_ok=True)
        commit_info = api.upload_folder(
            repo_id=hf_repo_id,
            repo_type="model",
            folder_path=str(export_4bit_dir),
            commit_message="Upload MindWeave Organ-2 Cupid Muse-Glimmer-1.5-30B W4A16 (<20GB L4-verified)",
        )
        hf_commit_oid = str(getattr(commit_info, "oid", "") or "")
        repo_meta = api.repo_info(repo_id=hf_repo_id, repo_type="model")
        if not hf_commit_oid:
            hf_commit_oid = str(getattr(repo_meta, "sha", "") or "")

        smoke_report["hf_commit_sha"] = hf_commit_oid
        export_manifest_path.write_text(
            json.dumps(smoke_report, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        manifest_commit = api.upload_file(
            path_or_fileobj=str(export_manifest_path),
            path_in_repo="export_manifest.json",
            repo_id=hf_repo_id,
            repo_type="model",
            commit_message="Update export_manifest.json with verified HF commit SHA",
        )
        final_oid = str(getattr(manifest_commit, "oid", "") or "")
        if final_oid:
            smoke_report["hf_commit_sha"] = final_oid
            export_manifest_path.write_text(
                json.dumps(smoke_report, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )

    return dict(smoke_report)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Step B5 Option-B 24 GB L4-Ready W4A16 4-Bit Exporter for Muse-Glimmer-1.5-30B."
    )
    sub = parser.add_subparsers(dest="subcommand", required=True)

    p_exp = sub.add_parser(
        "export", help="Merge BF16 LoRA, quantize W4A16, verify <20GB L4, push HF."
    )
    p_exp.add_argument("--base-model", type=str, default=DEFAULT_BASE_MODEL_ID)
    p_exp.add_argument("--lora-adapter-dir", type=Path, required=True)
    p_exp.add_argument("--sft-calibration-jsonl", type=Path, required=True)
    p_exp.add_argument("--merged-bf16-dir", type=Path, required=True)
    p_exp.add_argument("--export-4bit-dir", type=Path, required=True)
    p_exp.add_argument("--hf-repo-id", type=str, default=TARGET_HF_W4A16_REPO)
    p_exp.add_argument("--push-to-hf", action="store_true")

    p_smk = sub.add_parser("smoke-check-20gb", help="Subprocess 20/96 VRAM cap 10-turn ATEM check.")
    p_smk.add_argument("--export-dir", type=Path, required=True)
    p_smk.add_argument(
        "--quantization-format",
        type=str,
        default="compressed-tensors-w4a16-g128",
    )
    p_smk.add_argument("--out-json", type=Path, required=True)

    p_ver = sub.add_parser(
        "verify-manifest",
        help="Verify an export manifest JSON against strict L4 VRAM, stop-token & 10/10 ATEM gates.",
    )
    p_ver.add_argument("--manifest-json", type=Path, required=True)

    args = parser.parse_args(list(argv) if argv is not None else None)
    if args.subcommand == "smoke-check-20gb":
        return run_isolated_20gb_l4_smoke_check(
            export_dir=args.export_dir,
            quantization_format=args.quantization_format,
            out_smoke_json=args.out_json,
        )

    if args.subcommand == "verify-manifest":
        loaded = json.loads(args.manifest_json.read_text(encoding="utf-8"))
        ok, errs = verify_l4_memory_envelope_and_smoke(
            loaded,
            require_stop_tokens=True,
        )
        print(
            json.dumps(
                {"verified_l4_ready": ok, "errors": errs},
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0 if ok else 2

    if args.subcommand == "export":
        res = run_step_b5_export_4bit(
            base_model_id=args.base_model,
            lora_adapter_dir=args.lora_adapter_dir,
            sft_calibration_jsonl=args.sft_calibration_jsonl,
            merged_bf16_dir=args.merged_bf16_dir,
            export_4bit_dir=args.export_4bit_dir,
            hf_repo_id=args.hf_repo_id,
            push_to_hf=bool(args.push_to_hf),
        )
        print(json.dumps(res, ensure_ascii=False))
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
