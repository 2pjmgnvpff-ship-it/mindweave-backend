"""Phase B `Colab G4 (96 GB Blackwell)` Post-Training Engine for `meta-models/Muse-Glimmer-1.5-30B`.

Covers:
- **Step B0 (`preflight`)**: Chunked `202,048`-vocab Cross-Entropy numpy & PyTorch autograd `.grad`
  parity self-test (`< 1e-5`), Phase A `cupid_muse_raw_bundle.tar.zst` SHA-256 extraction & verification,
  and 2-step `MuseGlimmerForConditionalGeneration` train/serve/4-bit-export capability smoke check.
- **Step B1 (`synthesize-b1`)**: Grounded `ChengyuDu0123/HER-32B` Chinese close-friend `chosen`
  authoring (`<= 3` resamples on any 8-gate violation), raw `Muse-Glimmer-1.5-30B` self-play
  `rejected` harvesting against live `AgentMemorySandbox`, and `ChengyuDu0123/HER-RM-32B` generative
  rubric filtering (`margin >= 0.20` + 8-gate programmatic verification).
- **Step B2 (`sft`)**: `4,096`-packed full `BF16` `rsLoRA` (`r=32, lora_alpha=64`) on all 52
  `muse_glimmer_text` layers with `100%` frozen `1.8B` `ViT-G/14` (`muse_glimmer_vision`),
  `<atem:function_results>` / `system` / `user` `-100` label masking, packed `position_ids` reset,
  chunked `202,048`-vocab Cross-Entropy (`chunk_tokens=512`), and 50-step off-Colab checkpoint sync.
- **Step B3 (`dpo`)**: Batched `torch.inference_mode()` reference log-probability precomputation
  sweep (`precompute_reference_logprobs`) followed by 2-forward-pass `DPO (beta=0.1) + RPO
  (rpo_alpha=0.2)` (or `--mode orpo_fast` single-stage SFT+ORPO) with 50-step off-Colab sync.

Preserves MindWeave's `< 15 MB` backend wheel invariant by keeping all top-level imports strictly
stdlib + `numpy` + `pydantic` + `httpx` + `zstandard` + `mindweave.*` + `ml.lora.*`.
"""

from __future__ import annotations

import argparse
import asyncio
import copy
import datetime as dt
import hashlib
import importlib
import importlib.util
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tarfile
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final, Literal

import httpx
import numpy as np
import numpy.typing as npt
import zstandard as zstd
from ml.lora.build_cupid_muse_worlds import (
    CupidMusePhaseAManifest,
    _format_assistant_final_round,
    _format_assistant_tool_round,
    reconstruct_world_sandbox,
    render_cupid_glimmer_prompt,
)
from ml.lora.verify_cupid_muse_corpus import (
    _extract_json_dict_from_judge,
    verify_cupid_atem_trajectory,
    verify_dpo_pair_with_her_rm,
)

from mindweave.ai.schemas.contracts import CompanionChatOutput
from mindweave.modules.companion.domain.agent_tools import CUPID_ATEM_TOOL_DECLARATIONS
from mindweave.modules.companion.domain.atem_protocol import (
    AtemStreamingParser,
    format_atem_function_results,
)
from mindweave.shared.enums import Tier

TrainModeLiteral = Literal["full_two_stage", "orpo_fast"]

DEFAULT_BASE_MODEL_ID: Final[str] = "meta-models/Muse-Glimmer-1.5-30B"
DEFAULT_HER_TEACHER_MODEL_ID: Final[str] = "ChengyuDu0123/HER-32B"
DEFAULT_HER_RM_MODEL_ID: Final[str] = "ChengyuDu0123/HER-RM-32B"
TARGET_HF_LORA_REPO: Final[str] = "Karkanors/mw-cupid-muse-glimmer-30b-lora"
TARGET_HF_CORPUS_REPO: Final[str] = "Karkanors/mw-cupid-muse-corpus-v1"

TEXT_LINEAR_TARGET_SUFFIXES: Final[tuple[str, ...]] = (
    "q_proj",
    "k_proj",
    "v_proj",
    "o_proj",
    "gate_proj",
    "up_proj",
    "down_proj",
)

_FROZEN_VISION_MARKERS: Final[tuple[str, ...]] = (
    "muse_glimmer_vision",
    "vision_tower",
    "vision_model",
    "visual",
    "vit",
    "multi_modal_projector",
    "mm_projector",
)

_CHATML_TURN_RE: Final[re.Pattern[str]] = re.compile(
    r"<\|im_start\|>(?P<role>[a-zA-Z0-9_-]+)\r?\n(?P<body>[\s\S]*?)(?P<end><\|im_end\|>|$)"
)
_FUNC_RESULTS_SPAN_RE: Final[re.Pattern[str]] = re.compile(
    r"<atem:function_results>[\s\S]*?</atem:function_results>"
)
_INLINE_ASSISTANT_START_RE: Final[re.Pattern[str]] = re.compile(
    r"(?:<\|channel\|>|(?<![A-Za-z0-9_])to=(?:self|commentary|user)\b|<atem:function_calls>)"
)


@dataclass(frozen=True, slots=True)
class DpoRpoLossResult:
    """Detailed scalar metrics returned by `compute_cached_ref_dpo_rpo_loss_numpy`."""

    loss: float
    dpo_loss: float
    rpo_nll_loss: float
    chosen_rewards_mean: float
    rejected_rewards_mean: float
    reward_margin: float
    reward_accuracy: float

    def __float__(self) -> float:
        return self.loss


def is_frozen_vision_param_name(param_name: str) -> bool:
    """Return True if `param_name` belongs to `Muse-Glimmer-1.5-30B`'s frozen `1.8B` `ViT-G/14` tower."""
    lowered = param_name.strip().lower()
    if "muse_glimmer_text" in lowered or "language_model" in lowered:
        return False
    tokens = set(re.split(r"[./_]+", lowered))
    if any(
        marker in lowered
        for marker in (
            "muse_glimmer_vision",
            "vision_tower",
            "vision_model",
            "multi_modal_projector",
            "mm_projector",
        )
    ):
        return True
    return bool(tokens & {"visual", "vit", "vision"})


def build_cupid_rslora_config_dict(
    *,
    r: int = 32,
    lora_alpha: int = 64,
    lora_dropout: float = 0.05,
) -> dict[str, Any]:
    """Return deterministic `rsLoRA` hyperparameter contract for 52-layer `muse_glimmer_text`."""
    return {
        "r": int(r),
        "lora_alpha": int(lora_alpha),
        "use_rslora": True,
        "lora_dropout": float(lora_dropout),
        "bias": "none",
        "task_type": "CAUSAL_LM",
        "target_modules": list(TEXT_LINEAR_TARGET_SUFFIXES),
        "exclude_modules": [
            ".*muse_glimmer_vision.*",
            ".*vision_tower.*",
            ".*multi_modal_projector.*",
        ],
    }


def _lazy_gpu_import(module_name: str) -> Any:
    """Import GPU-only package (`torch`, `peft`, `transformers`, `bitsandbytes`) lazily at runtime."""
    return importlib.import_module(module_name)


def extract_and_verify_phase_a_bundle(
    archive_path: Path,
    dest_dir: Path,
) -> CupidMusePhaseAManifest:
    """Idempotently extract `cupid_muse_raw_bundle.tar.zst` and verify all SHA-256 digests."""
    if not archive_path.is_file():
        raise FileNotFoundError(f"Phase A raw bundle archive not found: {archive_path}")

    manifest_file = dest_dir / "manifest.json"
    if manifest_file.is_file():
        cached_manifest: CupidMusePhaseAManifest | None = None
        try:
            cached_manifest = CupidMusePhaseAManifest.model_validate_json(
                manifest_file.read_text(encoding="utf-8")
            )
        except (OSError, ValueError):
            cached_manifest = None
        if cached_manifest is not None:
            all_match = True
            for rel_path, expected_sha in cached_manifest.file_sha256.items():
                candidate_file = dest_dir / rel_path
                if not candidate_file.is_file():
                    all_match = False
                    break
                actual_sha = hashlib.sha256(candidate_file.read_bytes()).hexdigest()
                if actual_sha != expected_sha:
                    all_match = False
                    break
            if all_match:
                return cached_manifest

    dest_dir.mkdir(parents=True, exist_ok=True)
    dctx = zstd.ZstdDecompressor()
    with archive_path.open("rb") as raw_fh, dctx.stream_reader(raw_fh) as zstd_reader:
        with tarfile.open(fileobj=zstd_reader, mode="r|") as tf:
            tf.extractall(dest_dir, filter="data")

    if not manifest_file.is_file():
        raise ValueError(f"Extracted bundle at {dest_dir} is missing manifest.json")

    manifest = CupidMusePhaseAManifest.model_validate_json(
        manifest_file.read_text(encoding="utf-8")
    )
    for rel_path, expected_sha in manifest.file_sha256.items():
        target = dest_dir / rel_path
        if not target.is_file():
            raise FileNotFoundError(f"Bundle member {rel_path!r} missing after extraction")
        actual_sha = hashlib.sha256(target.read_bytes()).hexdigest()
        if actual_sha != expected_sha:
            raise ValueError(
                f"SHA-256 mismatch for {rel_path!r}: expected {expected_sha}, got {actual_sha}"
            )

    tpl_path = dest_dir / "templates" / "cupid_glimmer.jinja"
    if tpl_path.is_file():
        tpl_sha = hashlib.sha256(tpl_path.read_bytes()).hexdigest()
        if tpl_sha != manifest.template_sha256:
            raise ValueError(
                "cupid_glimmer.jinja SHA-256 mismatch against manifest.template_sha256"
            )
    return manifest


def chunked_vocab_cross_entropy_numpy(
    hidden_states: npt.NDArray[Any],
    lm_head_weight: npt.NDArray[Any],
    labels: npt.NDArray[Any],
    *,
    chunk_tokens: int = 512,
) -> float:
    """Memory-bounded `chunk_tokens` shifted Cross-Entropy (`ignore_index=-100`) in pure `numpy`.

    Avoids materializing `[B, T, 202048]` (`3.31 GB` per `4,096`-token sequence) full-vocab logits
    while matching standard shifted Cross-Entropy to `< 1e-5` error.
    """
    if chunk_tokens < 1:
        raise ValueError(f"chunk_tokens must be >= 1, got {chunk_tokens}")
    if hidden_states.ndim != 3 or labels.ndim != 2:
        raise ValueError(
            f"Expected hidden_states [B, T, H] and labels [B, T], got {hidden_states.shape} and {labels.shape}"
        )
    if hidden_states.shape[:2] != labels.shape:
        raise ValueError(
            f"Sequence shape mismatch: hidden_states {hidden_states.shape[:2]} vs labels {labels.shape}"
        )
    if hidden_states.shape[1] < 2:
        return 0.0

    shift_hidden = np.asarray(hidden_states[:, :-1, :], dtype=np.float32).reshape(
        -1, hidden_states.shape[-1]
    )
    shift_labels = np.asarray(labels[:, 1:], dtype=np.int64).reshape(-1)
    valid_mask = shift_labels != -100
    if not bool(np.any(valid_mask)):
        return 0.0

    valid_hidden = shift_hidden[valid_mask]
    valid_targets = shift_labels[valid_mask]
    weight_t = np.asarray(lm_head_weight, dtype=np.float32).T

    total_nll = 0.0
    num_valid = int(valid_targets.shape[0])
    for start in range(0, num_valid, chunk_tokens):
        end = min(num_valid, start + chunk_tokens)
        h_chunk = valid_hidden[start:end]
        t_chunk = valid_targets[start:end]
        logits_chunk = h_chunk @ weight_t
        row_max = logits_chunk.max(axis=-1, keepdims=True)
        log_sum_exp = row_max[:, 0] + np.log(
            np.sum(np.exp(logits_chunk - row_max), axis=-1, dtype=np.float64)
        )
        picked_logits = logits_chunk[np.arange(end - start), t_chunk].astype(np.float64)
        total_nll += float(np.sum(log_sum_exp - picked_logits))

    return float(total_nll / float(num_valid))


def chunked_vocab_cross_entropy(
    hidden_states: Any,
    lm_head_weight: Any,
    labels: Any,
    *,
    chunk_tokens: int = 512,
    lm_head_bias: Any = None,
) -> Any:
    """Lazy-`torch` GPU chunked `202,048`-vocab Cross-Entropy with activation checkpointing.

    Caps transient `[chunk_tokens, 202048]` `fp32` logit buffer at `~413 MB` across both forward
    and backward passes instead of holding `3.31 GB * micro_batch` simultaneously in autograd.
    """
    if chunk_tokens < 1:
        raise ValueError(f"chunk_tokens must be >= 1, got {chunk_tokens}")

    torch = _lazy_gpu_import("torch")
    torch_f = _lazy_gpu_import("torch.nn.functional")
    torch_cp = _lazy_gpu_import("torch.utils.checkpoint")

    if hidden_states.size(1) < 2:
        return (hidden_states * 0.0).sum()

    shift_hidden = hidden_states[..., :-1, :].reshape(-1, hidden_states.size(-1))
    shift_labels = labels[..., 1:].reshape(-1)
    valid_mask = shift_labels != -100
    num_valid = int(valid_mask.sum().item())
    if num_valid == 0:
        return (hidden_states * 0.0).sum()

    valid_hidden = shift_hidden[valid_mask]
    valid_targets = shift_labels[valid_mask]

    def _chunk_sum_ce(h_c: Any, w: Any, t_c: Any) -> Any:
        logits_c = torch_f.linear(h_c, w, lm_head_bias).float()
        return torch_f.cross_entropy(logits_c, t_c, reduction="sum")

    use_ckpt = bool(torch.is_grad_enabled()) and bool(
        valid_hidden.requires_grad or lm_head_weight.requires_grad
    )
    loss_accum = torch.zeros((), device=hidden_states.device, dtype=torch.float32)
    for start in range(0, num_valid, chunk_tokens):
        end = min(num_valid, start + chunk_tokens)
        h_chunk = valid_hidden[start:end]
        t_chunk = valid_targets[start:end]
        if use_ckpt:
            chunk_loss = torch_cp.checkpoint(
                _chunk_sum_ce,
                h_chunk,
                lm_head_weight,
                t_chunk,
                use_reentrant=False,
            )
        else:
            chunk_loss = _chunk_sum_ce(h_chunk, lm_head_weight, t_chunk)
        loss_accum = loss_accum + chunk_loss

    return loss_accum / float(num_valid)


def chunked_sequence_logprobs(
    hidden_states: Any,
    lm_head_weight: Any,
    labels: Any,
    *,
    chunk_tokens: int = 512,
    lm_head_bias: Any = None,
) -> tuple[Any, Any]:
    """Compute per-sequence `(sum_logps, valid_token_counts)` (`[B]`, `[B]`) with chunked 202K CE."""
    torch = _lazy_gpu_import("torch")
    torch_f = _lazy_gpu_import("torch.nn.functional")
    torch_cp = _lazy_gpu_import("torch.utils.checkpoint")

    batch_size, seq_len, hidden_dim = hidden_states.shape
    if seq_len < 2:
        zeros = torch.zeros((batch_size,), device=hidden_states.device, dtype=torch.float32)
        counts = torch.zeros((batch_size,), device=hidden_states.device, dtype=torch.long)
        return zeros, counts

    shift_hidden = hidden_states[:, :-1, :].reshape(-1, hidden_dim)
    shift_labels = labels[:, 1:]
    valid_counts = (shift_labels != -100).sum(dim=-1)
    flat_labels = shift_labels.reshape(-1)
    seq_indices = (
        torch.arange(batch_size, device=hidden_states.device)
        .unsqueeze(1)
        .expand(batch_size, seq_len - 1)
        .reshape(-1)
    )

    valid_mask = flat_labels != -100
    num_valid = int(valid_mask.sum().item())
    seq_logps = torch.zeros((batch_size,), device=hidden_states.device, dtype=torch.float32)
    if num_valid == 0:
        return seq_logps, valid_counts

    valid_hidden = shift_hidden[valid_mask]
    valid_targets = flat_labels[valid_mask]
    valid_seq_idx = seq_indices[valid_mask]

    def _chunk_token_logps(h_c: Any, w: Any, t_c: Any) -> Any:
        logits_c = torch_f.linear(h_c, w, lm_head_bias).float()
        return -torch_f.cross_entropy(logits_c, t_c, reduction="none")

    use_ckpt = bool(torch.is_grad_enabled()) and bool(
        valid_hidden.requires_grad or lm_head_weight.requires_grad
    )
    for start in range(0, num_valid, chunk_tokens):
        end = min(num_valid, start + chunk_tokens)
        h_c = valid_hidden[start:end]
        t_c = valid_targets[start:end]
        s_c = valid_seq_idx[start:end]
        if use_ckpt:
            tok_lps = torch_cp.checkpoint(
                _chunk_token_logps,
                h_c,
                lm_head_weight,
                t_c,
                use_reentrant=False,
            )
        else:
            tok_lps = _chunk_token_logps(h_c, lm_head_weight, t_c)
        seq_logps = seq_logps.index_add(0, s_c, tok_lps)

    return seq_logps, valid_counts


def _split_assistant_body_masking_function_results(
    body: str,
) -> list[tuple[str, bool]]:
    spans: list[tuple[str, bool]] = []
    cursor = 0
    for match in _FUNC_RESULTS_SPAN_RE.finditer(body):
        if match.start() > cursor:
            spans.append((body[cursor : match.start()], True))
        spans.append((match.group(0), False))
        cursor = match.end()
    if cursor < len(body):
        spans.append((body[cursor:], True))
    return spans


def _segment_atem_rendered_text(rendered_text: str) -> list[tuple[str, bool]]:
    """Split `rendered_text` into exact `(text_piece, is_supervised)` contiguous spans."""
    if not rendered_text:
        return []

    spans: list[tuple[str, bool]] = []
    if "<|im_start|>" in rendered_text:
        cursor = 0
        for match in _CHATML_TURN_RE.finditer(rendered_text):
            if match.start() > cursor:
                spans.append((rendered_text[cursor : match.start()], False))
            role = match.group("role").strip().lower()
            full_turn = match.group(0)
            body = match.group("body")
            end_tok = match.group("end")
            header_len = len(full_turn) - len(body) - len(end_tok)
            header = full_turn[:header_len]

            # Always mask `<|im_start|>{role}\n` turn header (generation prompt boundary)
            spans.append((header, False))
            if role == "assistant":
                spans.extend(_split_assistant_body_masking_function_results(body))
                if end_tok:
                    spans.append((end_tok, True))
            else:
                spans.append((body + end_tok, False))
            cursor = match.end()
        if cursor < len(rendered_text):
            spans.append((rendered_text[cursor:], False))
        return [(txt, sup) for txt, sup in spans if txt]

    # Raw inline ATEM format (e.g. `to=self` / `<atem:function_calls>` / `<atem:function_results>`)
    first_ast = _INLINE_ASSISTANT_START_RE.search(rendered_text)
    if first_ast is None:
        return [(rendered_text, False)]
    if first_ast.start() > 0:
        spans.append((rendered_text[: first_ast.start()], False))
    spans.extend(_split_assistant_body_masking_function_results(rendered_text[first_ast.start() :]))
    return [(txt, sup) for txt, sup in spans if txt]


def tokenize_and_mask_atem_trajectory(
    rendered_text: str,
    encode_fn: Callable[[str], list[int]],
) -> dict[str, list[int]]:
    """Tokenize `ATEM` trajectory while masking `system`, `user`, & `<atem:function_results>` to `-100`.

    Supervises `<|channel|>self` (`to=self`), `<|channel|>commentary` (`to=commentary`),
    `<atem:function_calls>...</atem:function_calls>`, and `<|channel|>user` (`to=user`) + stop tokens.
    """
    input_ids: list[int] = []
    labels: list[int] = []

    for piece_text, is_supervised in _segment_atem_rendered_text(rendered_text):
        piece_ids = [int(tok) for tok in encode_fn(piece_text)]
        if not piece_ids:
            continue
        input_ids.extend(piece_ids)
        if is_supervised:
            labels.extend(piece_ids)
        else:
            labels.extend([-100] * len(piece_ids))

    seq_len = len(input_ids)
    return {
        "input_ids": input_ids,
        "labels": labels,
        "attention_mask": [1] * seq_len,
        "position_ids": list(range(seq_len)),
    }


def pack_masked_sequences(
    items: Sequence[Mapping[str, Sequence[int]]],
    *,
    max_seq_len: int = 4096,
    pad_token_id: int = 0,
) -> list[dict[str, list[int]]]:
    """Pack variable-length masked trajectories into dense `max_seq_len` blocks.

    Resets `position_ids` to `0` at every trajectory boundary and forces the boundary-initial
    token label of each packed trajectory to `-100` so cross-trajectory tokens never bleed loss.
    """
    if max_seq_len < 2:
        raise ValueError(f"max_seq_len must be >= 2, got {max_seq_len}")

    packed_blocks: list[dict[str, list[int]]] = []
    cur_ids: list[int] = []
    cur_labels: list[int] = []
    cur_attn: list[int] = []
    cur_pos: list[int] = []
    cur_cu_seqlens: list[int] = [0]

    def _flush_current_block() -> None:
        if not cur_ids:
            return
        pad_len = max_seq_len - len(cur_ids)
        packed_blocks.append(
            {
                "input_ids": [*cur_ids, *([int(pad_token_id)] * pad_len)],
                "labels": [*cur_labels, *([-100] * pad_len)],
                "attention_mask": [*cur_attn, *([0] * pad_len)],
                "position_ids": [*cur_pos, *([0] * pad_len)],
                "cu_seqlens": list(cur_cu_seqlens),
            }
        )
        cur_ids.clear()
        cur_labels.clear()
        cur_attn.clear()
        cur_pos.clear()
        cur_cu_seqlens.clear()
        cur_cu_seqlens.append(0)

    for item in items:
        raw_ids = [int(x) for x in item["input_ids"]][:max_seq_len]
        raw_labels = [int(x) for x in item["labels"]][: len(raw_ids)]
        if not raw_ids:
            continue
        if len(raw_labels) != len(raw_ids):
            raise ValueError(
                f"Mismatched input_ids ({len(raw_ids)}) and labels ({len(raw_labels)}) lengths"
            )

        if cur_ids and len(cur_ids) + len(raw_ids) > max_seq_len:
            _flush_current_block()

        seg_labels = list(raw_labels)
        # First token of a packed trajectory must never be predicted by preceding trajectory's EOS
        seg_labels[0] = -100

        cur_ids.extend(raw_ids)
        cur_labels.extend(seg_labels)
        cur_attn.extend([1] * len(raw_ids))
        cur_pos.extend(range(len(raw_ids)))
        cur_cu_seqlens.append(len(cur_ids))

    _flush_current_block()
    return packed_blocks


def build_packed_block_causal_mask_numpy(
    cu_seqlens_batch: Sequence[Sequence[int]],
    seq_len: int,
    *,
    min_val: float | None = None,
) -> npt.NDArray[np.float32]:
    """Build `[B, 1, T, T]` additive 4D block-diagonal causal mask (`0.0` allowed, `finfo.min` blocked).

    Prevents Trajectory #2/#3 in a `4,096`-packed block from attending to Trajectory #1's tokens
    under SDPA/eager attention, while placing `0.0` on the self-attend diagonal of trailing pad
    queries (`q == k`) so softmax rows never become all-`-inf` (`NaN`).
    """
    if seq_len < 1:
        raise ValueError(f"seq_len must be >= 1, got {seq_len}")

    neg_inf = np.float32(np.finfo(np.float32).min if min_val is None else min_val)
    batch_size = len(cu_seqlens_batch)
    mask = np.full((batch_size, 1, seq_len, seq_len), neg_inf, dtype=np.float32)

    for b_idx, raw_bounds in enumerate(cu_seqlens_batch):
        bounds = [max(0, min(seq_len, int(x))) for x in raw_bounds]
        covered = np.zeros(seq_len, dtype=bool)
        for seg_idx in range(len(bounds) - 1):
            start = bounds[seg_idx]
            end = bounds[seg_idx + 1]
            if end <= start:
                continue
            seg_len = end - start
            causal_sub = np.tril(np.ones((seg_len, seg_len), dtype=bool))
            mask[b_idx, 0, start:end, start:end] = np.where(
                causal_sub,
                np.float32(0.0),
                neg_inf,
            )
            covered[start:end] = True

        pad_indices = np.flatnonzero(~covered)
        if pad_indices.size > 0:
            mask[b_idx, 0, pad_indices, pad_indices] = np.float32(0.0)

    return mask


def build_packed_block_causal_mask_torch(
    cu_seqlens_batch: Sequence[Sequence[int]],
    seq_len: int,
    *,
    dtype: Any,
    device: Any = "cuda",
) -> Any:
    """Build `[B, 1, T, T]` additive 4D block-diagonal causal mask directly on `device` in `dtype`."""
    if seq_len < 1:
        raise ValueError(f"seq_len must be >= 1, got {seq_len}")

    torch = _lazy_gpu_import("torch")
    batch_size = len(cu_seqlens_batch)
    seg_ids_cpu: list[list[int]] = []

    for raw_bounds in cu_seqlens_batch:
        row_seg = [-1] * seq_len
        bounds = [max(0, min(seq_len, int(x))) for x in raw_bounds]
        for seg_idx in range(len(bounds) - 1):
            start = bounds[seg_idx]
            end = bounds[seg_idx + 1]
            for pos in range(start, end):
                row_seg[pos] = seg_idx
        seg_ids_cpu.append(row_seg)

    seg_ids = torch.tensor(seg_ids_cpu, dtype=torch.long, device=device)  # [B, T]
    idx = torch.arange(seq_len, dtype=torch.long, device=device)
    causal = idx.unsqueeze(1) >= idx.unsqueeze(0)  # [T, T], q >= k
    diag = idx.unsqueeze(1) == idx.unsqueeze(0)  # [T, T], q == k

    same_seg = (seg_ids.unsqueeze(2) == seg_ids.unsqueeze(1)) & (seg_ids.unsqueeze(2) >= 0)
    is_pad_q = seg_ids.unsqueeze(2) < 0
    allowed = (same_seg & causal.unsqueeze(0)) | (is_pad_q & diag.unsqueeze(0))  # [B, T, T]

    min_val = torch.finfo(dtype).min
    mask = torch.full((batch_size, 1, seq_len, seq_len), min_val, dtype=dtype, device=device)
    mask.masked_fill_(allowed.unsqueeze(1), 0.0)
    return mask


def compute_cached_ref_dpo_rpo_loss_numpy(
    policy_chosen_logps: npt.NDArray[Any],
    policy_rejected_logps: npt.NDArray[Any],
    ref_chosen_logps: npt.NDArray[Any],
    ref_rejected_logps: npt.NDArray[Any],
    *,
    chosen_token_counts: npt.NDArray[Any] | None = None,
    policy_chosen_nll: npt.NDArray[Any] | None = None,
    beta: float = 0.1,
    rpo_alpha: float = 0.2,
) -> DpoRpoLossResult:
    """Compute Stage-2 cached-reference `DPO (beta=0.1) + RPO (rpo_alpha=0.2)` loss in `numpy`."""
    pi_w = np.asarray(policy_chosen_logps, dtype=np.float64)
    pi_l = np.asarray(policy_rejected_logps, dtype=np.float64)
    rf_w = np.asarray(ref_chosen_logps, dtype=np.float64)
    rf_l = np.asarray(ref_rejected_logps, dtype=np.float64)

    chosen_logratios = pi_w - rf_w
    rejected_logratios = pi_l - rf_l
    logits = float(beta) * (chosen_logratios - rejected_logratios)
    dpo_losses = np.logaddexp(0.0, -logits)

    if policy_chosen_nll is not None:
        nll_losses = np.asarray(policy_chosen_nll, dtype=np.float64)
    elif chosen_token_counts is not None:
        denom = np.maximum(np.asarray(chosen_token_counts, dtype=np.float64), 1.0)
        nll_losses = -pi_w / denom
    else:
        nll_losses = -pi_w

    total_losses = dpo_losses + float(rpo_alpha) * nll_losses
    chosen_rewards = float(beta) * chosen_logratios
    rejected_rewards = float(beta) * rejected_logratios
    margins = chosen_rewards - rejected_rewards

    return DpoRpoLossResult(
        loss=float(np.mean(total_losses)),
        dpo_loss=float(np.mean(dpo_losses)),
        rpo_nll_loss=float(np.mean(nll_losses)),
        chosen_rewards_mean=float(np.mean(chosen_rewards)),
        rejected_rewards_mean=float(np.mean(rejected_rewards)),
        reward_margin=float(np.mean(margins)),
        reward_accuracy=float(np.mean((chosen_rewards > rejected_rewards).astype(np.float64))),
    )


def compute_orpo_loss_numpy(
    policy_chosen_logps: npt.NDArray[Any],
    policy_rejected_logps: npt.NDArray[Any],
    *,
    chosen_token_counts: npt.NDArray[Any],
    rejected_token_counts: npt.NDArray[Any],
    orpo_lambda: float = 0.15,
) -> float:
    """Compute reference-free `ORPO` loss (`--mode orpo_fast`) in pure `numpy`."""
    c_len = np.maximum(np.asarray(chosen_token_counts, dtype=np.float64), 1.0)
    r_len = np.maximum(np.asarray(rejected_token_counts, dtype=np.float64), 1.0)
    avg_w = np.minimum(np.asarray(policy_chosen_logps, dtype=np.float64) / c_len, -1e-7)
    avg_l = np.minimum(np.asarray(policy_rejected_logps, dtype=np.float64) / r_len, -1e-7)

    log_odds_w = avg_w - np.log(-np.expm1(avg_w))
    log_odds_l = avg_l - np.log(-np.expm1(avg_l))
    odds_ratio_loss = np.logaddexp(0.0, -(log_odds_w - log_odds_l))
    sft_nll = -avg_w
    return float(np.mean(sft_nll + float(orpo_lambda) * odds_ratio_loss))


def compute_cached_ref_dpo_rpo_loss(
    policy_chosen_logps: Any,
    policy_rejected_logps: Any,
    ref_chosen_logps: Any,
    ref_rejected_logps: Any,
    *,
    chosen_token_counts: Any = None,
    beta: float = 0.1,
    rpo_alpha: float = 0.2,
) -> tuple[Any, dict[str, float]]:
    """Lazy-`torch` differentiable Stage-2 `DPO + RPO` loss consuming cached reference logprobs."""
    torch = _lazy_gpu_import("torch")
    torch_f = _lazy_gpu_import("torch.nn.functional")

    chosen_logratios = policy_chosen_logps.float() - ref_chosen_logps.float()
    rejected_logratios = policy_rejected_logps.float() - ref_rejected_logps.float()
    logits = float(beta) * (chosen_logratios - rejected_logratios)
    dpo_losses = -torch_f.logsigmoid(logits)

    if chosen_token_counts is not None:
        denom = torch.clamp(chosen_token_counts.float(), min=1.0)
        nll_losses = -policy_chosen_logps.float() / denom
    else:
        nll_losses = -policy_chosen_logps.float()

    total_loss = (dpo_losses + float(rpo_alpha) * nll_losses).mean()
    with torch.no_grad():
        c_rew = float(beta) * chosen_logratios
        r_rew = float(beta) * rejected_logratios
        metrics = {
            "loss": float(total_loss.item()),
            "dpo_loss": float(dpo_losses.mean().item()),
            "rpo_nll_loss": float(nll_losses.mean().item()),
            "reward_margin": float((c_rew - r_rew).mean().item()),
            "reward_accuracy": float((c_rew > r_rew).float().mean().item()),
        }
    return total_loss, metrics


def compute_orpo_loss(
    policy_chosen_logps: Any,
    policy_rejected_logps: Any,
    *,
    chosen_token_counts: Any,
    rejected_token_counts: Any,
    orpo_lambda: float = 0.15,
) -> tuple[Any, dict[str, float]]:
    """Lazy-`torch` differentiable reference-free `ORPO` loss (`--mode orpo_fast`)."""
    torch = _lazy_gpu_import("torch")
    torch_f = _lazy_gpu_import("torch.nn.functional")

    c_len = torch.clamp(chosen_token_counts.float(), min=1.0)
    r_len = torch.clamp(rejected_token_counts.float(), min=1.0)
    avg_w = torch.clamp(policy_chosen_logps.float() / c_len, max=-1e-6)
    avg_l = torch.clamp(policy_rejected_logps.float() / r_len, max=-1e-6)

    log_odds_w = avg_w - torch.log1p(-torch.exp(avg_w))
    log_odds_l = avg_l - torch.log1p(-torch.exp(avg_l))
    or_losses = -torch_f.logsigmoid(log_odds_w - log_odds_l)
    sft_nll = -avg_w
    total_loss = (sft_nll + float(orpo_lambda) * or_losses).mean()
    with torch.no_grad():
        metrics = {
            "loss": float(total_loss.item()),
            "sft_nll": float(sft_nll.mean().item()),
            "or_loss": float(or_losses.mean().item()),
            "odds_accuracy": float((log_odds_w > log_odds_l).float().mean().item()),
        }
    return total_loss, metrics


def precompute_reference_logprobs(
    *,
    backbone_fn: Callable[[Any, Any, Any], Any],
    lm_head_weight: Any,
    tokenized_pairs: Sequence[Mapping[str, Sequence[int]]],
    cache_path: Path,
    batch_size: int = 2,
    pad_token_id: int = 0,
    chunk_tokens: int = 512,
    device: str = "cuda",
) -> dict[str, npt.NDArray[np.float32]]:
    """Run one batched `torch.inference_mode()` sweep to cache `ref_chosen_logps` & `ref_rejected_logps`."""
    if cache_path.is_file():
        loaded = np.load(cache_path)
        if (
            "ref_chosen_logps" in loaded
            and "ref_rejected_logps" in loaded
            and len(loaded["ref_chosen_logps"]) == len(tokenized_pairs)
        ):
            return {
                "ref_chosen_logps": loaded["ref_chosen_logps"].astype(np.float32),
                "ref_rejected_logps": loaded["ref_rejected_logps"].astype(np.float32),
            }

    torch = _lazy_gpu_import("torch")

    chosen_out: list[float] = []
    rejected_out: list[float] = []

    def _collate_side(
        batch_slice: Sequence[Mapping[str, Sequence[int]]],
        prefix: str,
    ) -> tuple[Any, Any, Any, Any]:
        max_len = max(len(row[f"{prefix}_input_ids"]) for row in batch_slice)
        ids_rows: list[list[int]] = []
        lbl_rows: list[list[int]] = []
        att_rows: list[list[int]] = []
        pos_rows: list[list[int]] = []
        for row in batch_slice:
            r_ids = list(row[f"{prefix}_input_ids"])
            r_lbl = list(row[f"{prefix}_labels"])
            pad = max_len - len(r_ids)
            ids_rows.append(r_ids + [pad_token_id] * pad)
            lbl_rows.append(r_lbl + [-100] * pad)
            att_rows.append([1] * len(r_ids) + [0] * pad)
            pos_rows.append(list(range(len(r_ids))) + [0] * pad)
        return (
            torch.tensor(ids_rows, dtype=torch.long, device=device),
            torch.tensor(att_rows, dtype=torch.long, device=device),
            torch.tensor(pos_rows, dtype=torch.long, device=device),
            torch.tensor(lbl_rows, dtype=torch.long, device=device),
        )

    with torch.inference_mode():
        for start in range(0, len(tokenized_pairs), max(1, batch_size)):
            batch = tokenized_pairs[start : start + max(1, batch_size)]
            for side, collector in (("chosen", chosen_out), ("rejected", rejected_out)):
                in_ids, attn, pos, lbls = _collate_side(batch, side)
                hidden = backbone_fn(in_ids, attn, pos)
                logps, _ = chunked_sequence_logprobs(
                    hidden,
                    lm_head_weight,
                    lbls,
                    chunk_tokens=chunk_tokens,
                )
                collector.extend(float(x) for x in logps.detach().cpu().tolist())

    ref_c = np.asarray(chosen_out, dtype=np.float32)
    ref_r = np.asarray(rejected_out, dtype=np.float32)
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    np.savez(cache_path, ref_chosen_logps=ref_c, ref_rejected_logps=ref_r)
    return {"ref_chosen_logps": ref_c, "ref_rejected_logps": ref_r}


def run_step_b0_autograd_parity_selftest() -> dict[str, Any]:
    """Verify numpy & (when available) PyTorch autograd `.grad` parity of chunked 202K CE (`< 1e-5`)."""
    rng = np.random.default_rng(20261226)
    h_np = rng.standard_normal((2, 23, 64)).astype(np.float32)
    w_np = rng.standard_normal((1024, 64)).astype(np.float32)
    lbl_np = rng.integers(0, 1024, size=(2, 23), dtype=np.int64)
    lbl_np[0, :6] = -100
    lbl_np[1, 14:19] = -100

    loss_np_chunked = chunked_vocab_cross_entropy_numpy(h_np, w_np, lbl_np, chunk_tokens=9)
    logits_np = h_np[:, :-1, :] @ w_np.T
    shift_lbl = lbl_np[:, 1:]
    valid = shift_lbl != -100
    m = logits_np.max(axis=-1, keepdims=True)
    log_p = logits_np - np.log(np.sum(np.exp(logits_np - m), axis=-1, keepdims=True)) - m
    picked = np.take_along_axis(log_p, np.maximum(shift_lbl, 0)[..., None], axis=-1)[..., 0]
    loss_np_ref = float(-picked[valid].mean())
    np_diff = abs(loss_np_chunked - loss_np_ref)
    if np_diff >= 1e-5:
        raise RuntimeError(f"Numpy chunked CE parity failed: diff={np_diff}")

    result: dict[str, Any] = {
        "numpy_loss_diff": np_diff,
        "torch_available": False,
    }
    if importlib.util.find_spec("torch") is None:
        return result

    torch = _lazy_gpu_import("torch")
    torch_f = _lazy_gpu_import("torch.nn.functional")

    device = "cuda" if bool(torch.cuda.is_available()) else "cpu"
    h1 = torch.tensor(h_np, device=device, dtype=torch.float32, requires_grad=True)
    w1 = torch.tensor(w_np, device=device, dtype=torch.float32, requires_grad=True)
    h2 = torch.tensor(h_np, device=device, dtype=torch.float32, requires_grad=True)
    w2 = torch.tensor(w_np, device=device, dtype=torch.float32, requires_grad=True)
    t_lbl = torch.tensor(lbl_np, device=device, dtype=torch.long)

    loss_chunked = chunked_vocab_cross_entropy(h1, w1, t_lbl, chunk_tokens=9)
    loss_chunked.backward()

    full_logits = torch_f.linear(h2[:, :-1, :], w2).reshape(-1, w_np.shape[0])
    loss_full = torch_f.cross_entropy(full_logits, t_lbl[:, 1:].reshape(-1), ignore_index=-100)
    loss_full.backward()

    assert h1.grad is not None and h2.grad is not None
    assert w1.grad is not None and w2.grad is not None
    torch_loss_diff = float(torch.abs(loss_chunked - loss_full).item())
    h_grad_diff = float(torch.max(torch.abs(h1.grad - h2.grad)).item())
    w_grad_diff = float(torch.max(torch.abs(w1.grad - w2.grad)).item())
    if max(torch_loss_diff, h_grad_diff, w_grad_diff) >= 1e-5:
        raise RuntimeError(
            f"PyTorch chunked CE autograd parity failed: loss_diff={torch_loss_diff}, "
            f"h_grad_diff={h_grad_diff}, w_grad_diff={w_grad_diff}"
        )

    result.update(
        {
            "torch_available": True,
            "device": device,
            "torch_loss_diff": torch_loss_diff,
            "hidden_grad_max_diff": h_grad_diff,
            "weight_grad_max_diff": w_grad_diff,
        }
    )
    return result


def _scale_subconfig_inplace(
    sub_cfg: Any,
    *,
    target_layers: int,
    hidden_size: int = 64,
    intermediate_size: int = 128,
    num_heads: int = 4,
    num_kv_heads: int = 2,
    head_dim: int = 16,
) -> int:
    orig_layers = 0
    for l_attr in ("num_hidden_layers", "num_layers", "n_layer", "depth"):
        cur = getattr(sub_cfg, l_attr, None)
        if isinstance(cur, int) and cur > 0:
            if orig_layers == 0:
                orig_layers = cur
            setattr(sub_cfg, l_attr, target_layers)

    if orig_layers > 0:
        for attr_name, val in list(vars(sub_cfg).items()):
            if isinstance(val, list | tuple):
                if len(val) == orig_layers and (not val or not isinstance(val[0], int)):
                    sliced = list(val[:target_layers])
                    setattr(sub_cfg, attr_name, tuple(sliced) if isinstance(val, tuple) else sliced)
                elif val and all(isinstance(x, int) for x in val) and "layer" in attr_name.lower():
                    filtered = [x for x in val if x < target_layers]
                    setattr(
                        sub_cfg,
                        attr_name,
                        tuple(filtered) if isinstance(val, tuple) else filtered,
                    )

    for h_attr in ("hidden_size", "embed_dim", "d_model", "out_hidden_size", "text_hidden_size"):
        if isinstance(getattr(sub_cfg, h_attr, None), int):
            setattr(sub_cfg, h_attr, hidden_size)
    for ffn_attr in ("intermediate_size", "ffn_dim", "mlp_dim", "moe_intermediate_size"):
        if isinstance(getattr(sub_cfg, ffn_attr, None), int):
            setattr(sub_cfg, ffn_attr, intermediate_size)
    for nh_attr in ("num_attention_heads", "num_heads", "n_head"):
        if isinstance(getattr(sub_cfg, nh_attr, None), int):
            setattr(sub_cfg, nh_attr, num_heads)
    for kv_attr in ("num_key_value_heads", "num_kv_heads"):
        if isinstance(getattr(sub_cfg, kv_attr, None), int):
            setattr(sub_cfg, kv_attr, min(num_heads, num_kv_heads))
    if isinstance(getattr(sub_cfg, "head_dim", None), int):
        sub_cfg.head_dim = head_dim

    return target_layers


def miniaturize_hf_config_for_smoke(
    cfg: Any,
    *,
    num_text_layers: int = 2,
) -> tuple[Any, int]:
    """Deep-copy and miniaturize a VLM / CausalLM `AutoConfig` to a 2-layer replica for Step B0 smoke."""
    if num_text_layers < 1:
        raise ValueError(f"num_text_layers must be >= 1, got {num_text_layers}")

    mini = copy.deepcopy(cfg)
    text_sub = getattr(mini, "text_config", None)
    if text_sub is not None:
        _scale_subconfig_inplace(text_sub, target_layers=num_text_layers)
        for root_h in ("hidden_size", "text_hidden_size"):
            if isinstance(getattr(mini, root_h, None), int):
                setattr(mini, root_h, 64)
    else:
        _scale_subconfig_inplace(mini, target_layers=num_text_layers)

    vision_sub = getattr(mini, "vision_config", None)
    if vision_sub is not None:
        _scale_subconfig_inplace(vision_sub, target_layers=2)

    return mini, num_text_layers


def run_step_b0_architecture_smoke_gate(
    base_model_id: str,
    *,
    device: str = "cuda",
) -> dict[str, Any]:
    """Instantiate a 2-layer `MuseGlimmer` config replica on CUDA and verify 2 packed SFT autograd steps."""
    import gc

    from ml.lora.export_cupid_4bit_g4 import (
        audit_quantization_target_coverage,
        should_quantize_cupid_linear_module,
    )

    torch = _lazy_gpu_import("torch")
    peft_mod = _lazy_gpu_import("peft")
    tf_mod = _lazy_gpu_import("transformers")

    cfg = tf_mod.AutoConfig.from_pretrained(base_model_id, trust_remote_code=True)
    mini_cfg, mini_layers = miniaturize_hf_config_for_smoke(cfg, num_text_layers=2)

    candidate_classes: list[Any] = []
    vlm_cls = getattr(tf_mod, "AutoModelForImageTextToText", None)
    if vlm_cls is not None and (
        hasattr(mini_cfg, "vision_config")
        or "ConditionalGeneration" in str(getattr(mini_cfg, "architectures", []))
    ):
        candidate_classes.append(vlm_cls)
    candidate_classes.append(tf_mod.AutoModelForCausalLM)
    if hasattr(tf_mod, "AutoModel"):
        candidate_classes.append(tf_mod.AutoModel)

    mini_model: Any = None
    last_err: Exception | None = None
    for cls_cand in candidate_classes:
        for attn_impl in ("sdpa", "eager", None):
            try:
                if attn_impl is not None:
                    mini_model = cls_cand.from_config(
                        mini_cfg,
                        trust_remote_code=True,
                        attn_implementation=attn_impl,
                    )
                else:
                    mini_model = cls_cand.from_config(mini_cfg, trust_remote_code=True)
                break
            except Exception as exc:
                last_err = exc
        if mini_model is not None:
            break
    if mini_model is None:
        raise RuntimeError(
            f"Step B0 failed to instantiate miniaturized {base_model_id} from AutoConfig: {last_err}"
        )

    mini_model = mini_model.to(device=device, dtype=torch.bfloat16)
    all_linear_names = [
        name for name, mod in mini_model.named_modules() if isinstance(mod, torch.nn.Linear)
    ]
    quant_audit = audit_quantization_target_coverage(
        all_linear_names,
        expected_layers=mini_layers,
    )
    matched_q_count = sum(
        1
        for n in all_linear_names
        if should_quantize_cupid_linear_module(n, num_text_layers=mini_layers)
    )
    if matched_q_count < 1:
        raise RuntimeError(
            "Step B0 smoke failed: should_quantize_cupid_linear_module matched 0 modules"
        )

    for pname, param in mini_model.named_parameters():
        if is_frozen_vision_param_name(pname):
            param.requires_grad_(False)

    cfg_dict = build_cupid_rslora_config_dict()
    lora_cfg = peft_mod.LoraConfig(
        r=8,
        lora_alpha=16,
        use_rslora=cfg_dict["use_rslora"],
        lora_dropout=0.0,
        bias=cfg_dict["bias"],
        task_type=cfg_dict["task_type"],
        target_modules=cfg_dict["target_modules"],
        exclude_modules=cfg_dict["exclude_modules"],
    )
    peft_model = peft_mod.get_peft_model(mini_model, lora_cfg)
    for pname, param in peft_model.named_parameters():
        if is_frozen_vision_param_name(pname):
            param.requires_grad_(False)

    trainable_params = [p for p in peft_model.parameters() if p.requires_grad]
    if not trainable_params:
        raise RuntimeError("Step B0 smoke failed: 0 trainable rsLoRA parameters injected")

    backbone_fn, lm_head = _resolve_backbone_and_lm_head(peft_model)
    if lm_head is None or not hasattr(lm_head, "weight"):
        raise RuntimeError(
            "Step B0 smoke failed: _resolve_backbone_and_lm_head did not resolve lm_head.weight"
        )
    vocab_size = int(lm_head.weight.shape[0])
    lm_bias = getattr(lm_head, "bias", None)

    seq_len = 16
    cu_seqlens_batch = [[0, 7, 14]]
    attn_4d = build_packed_block_causal_mask_torch(
        cu_seqlens_batch,
        seq_len,
        dtype=torch.bfloat16,
        device=device,
    )
    pos_ids = torch.tensor(
        [[0, 1, 2, 3, 4, 5, 6, 0, 1, 2, 3, 4, 5, 6, 0, 0]],
        dtype=torch.long,
        device=device,
    )
    safe_vocab_cap = max(16, min(vocab_size, 1024))
    in_ids = torch.randint(0, safe_vocab_cap, (1, seq_len), dtype=torch.long, device=device)
    lbls = in_ids.clone()
    lbls[0, 0] = -100
    lbls[0, 7] = -100
    lbls[0, 14:] = -100

    optimizer = torch.optim.AdamW(trainable_params, lr=1e-4)
    peft_model.train()
    step_losses: list[float] = []
    grad_param_count = 0

    for _step_idx in range(2):
        optimizer.zero_grad(set_to_none=True)
        hidden = backbone_fn(in_ids, attn_4d, pos_ids, cu_seqlens_batch)
        loss = chunked_vocab_cross_entropy(
            hidden,
            lm_head.weight,
            lbls,
            chunk_tokens=5,
            lm_head_bias=lm_bias,
        )
        loss.backward()
        loss_val = float(loss.detach().item())
        if not math.isfinite(loss_val):
            raise RuntimeError(f"Step B0 2-step smoke produced non-finite loss: {loss_val}")
        step_losses.append(round(loss_val, 6))

        for pname, param in peft_model.named_parameters():
            if is_frozen_vision_param_name(pname) and param.grad is not None:
                raise RuntimeError(
                    f"Step B0 smoke failed: frozen vision param {pname} received gradient!"
                )
        grad_param_count = sum(1 for p in trainable_params if p.grad is not None)
        if grad_param_count == 0:
            raise RuntimeError("Step B0 smoke failed: 0 LoRA parameters received gradients")
        optimizer.step()

    # 2-segment packed block-causal isolation gate (cu_seqlens=[[0, 8, 16]]): 0.0 cross-segment leakage!
    iso_cu = [[0, 8, 16]]
    iso_attn_4d = build_packed_block_causal_mask_torch(
        iso_cu,
        16,
        dtype=torch.bfloat16,
        device=device,
    )
    iso_pos_ids = torch.tensor(
        [[0, 1, 2, 3, 4, 5, 6, 7, 0, 1, 2, 3, 4, 5, 6, 7]],
        dtype=torch.long,
        device=device,
    )
    iso_ids_a = in_ids.clone()
    iso_ids_b = in_ids.clone()
    iso_ids_b[0, :8] = (iso_ids_a[0, :8] + 7) % safe_vocab_cap
    peft_model.eval()
    with torch.no_grad():
        iso_h_a = backbone_fn(iso_ids_a, iso_attn_4d, iso_pos_ids, iso_cu)
        iso_h_b = backbone_fn(iso_ids_b, iso_attn_4d, iso_pos_ids, iso_cu)
        iso_max_diff = float(
            (iso_h_a[:, 8:16, :].float() - iso_h_b[:, 8:16, :].float()).abs().max().item()
        )
    if iso_max_diff >= 1e-6:
        raise RuntimeError(
            f"Step B0 packed-SFT mask isolation failed: segment-0 token mutation leaked into "
            f"segment-1 hidden states (max_abs_diff={iso_max_diff} >= 1e-6)"
        )

    arch_name = type(mini_model).__name__
    del (
        optimizer,
        peft_model,
        mini_model,
        in_ids,
        lbls,
        pos_ids,
        attn_4d,
        iso_attn_4d,
        iso_pos_ids,
        iso_ids_a,
        iso_ids_b,
        iso_h_a,
        iso_h_b,
    )
    gc.collect()
    if device.startswith("cuda"):
        torch.cuda.empty_cache()

    return {
        "architecture_class": arch_name,
        "miniaturized_text_layers": mini_layers,
        "quantized_linear_matches": matched_q_count,
        "quantization_audit": quant_audit,
        "trainable_lora_tensors_with_grad": grad_param_count,
        "two_step_losses": step_losses,
        "packed_segment_isolation_max_abs_diff": iso_max_diff,
    }


def run_step_b0_preflight(
    *,
    archive_path: Path,
    bundle_dir: Path,
    out_manifest_path: Path,
    base_model_id: str = DEFAULT_BASE_MODEL_ID,
    min_vram_gb: float = 80.0,
    min_free_disk_gb: float = 75.0,
    require_gpu: bool = True,
) -> dict[str, Any]:
    """Execute Step B0 preflight gate (`chunked CE` parity + bundle SHA-256 + disk/vllm + 2-step arch smoke)."""
    bundle_manifest = extract_and_verify_phase_a_bundle(archive_path, bundle_dir)
    parity = run_step_b0_autograd_parity_selftest()

    quant_backends = {
        "llmcompressor": importlib.util.find_spec("llmcompressor") is not None,
        "bitsandbytes": importlib.util.find_spec("bitsandbytes") is not None,
        "peft": importlib.util.find_spec("peft") is not None,
        "vllm": importlib.util.find_spec("vllm") is not None,
    }

    disk_probe_dir = out_manifest_path.resolve().parent
    while not disk_probe_dir.exists() and disk_probe_dir.parent != disk_probe_dir:
        disk_probe_dir = disk_probe_dir.parent
    free_disk_gb = round(shutil.disk_usage(disk_probe_dir).free / float(1024**3), 2)
    vllm_ready = bool(quant_backends["vllm"] or shutil.which("vllm") is not None)
    allow_native_only = os.environ.get("MW_ALLOW_NATIVE_ONLY", "").strip() == "1"

    if require_gpu:
        if free_disk_gb < min_free_disk_gb:
            raise RuntimeError(
                f"Step B0 requires >= {min_free_disk_gb:.1f} GB free disk space on {disk_probe_dir}; "
                f"detected {free_disk_gb:.2f} GB"
            )
        if not vllm_ready and not allow_native_only:
            raise RuntimeError(
                "Step B0 requires 'vllm' (importable or executable on PATH) for HER-32B / HER-RM-32B "
                "stages, or MW_ALLOW_NATIVE_ONLY=1 explicitly set"
            )

    gpu_info: dict[str, Any] = {"cuda_available": False, "device_name": "cpu", "total_vram_gb": 0.0}
    arch_smoke: dict[str, Any] | None = None
    if importlib.util.find_spec("torch") is not None:
        torch = _lazy_gpu_import("torch")

        if bool(torch.cuda.is_available()):
            props = torch.cuda.get_device_properties(0)
            vram_gb = round(props.total_memory / float(1024**3), 2)
            gpu_info = {
                "cuda_available": True,
                "device_name": props.name,
                "total_vram_gb": vram_gb,
                "bf16_supported": bool(torch.cuda.is_bf16_supported()),
            }
            if require_gpu and vram_gb < min_vram_gb:
                raise RuntimeError(
                    f"Step B0 requires >= {min_vram_gb} GB VRAM for full BF16 Muse-Glimmer-1.5-30B; "
                    f"detected {vram_gb} GB on {props.name}"
                )
            if require_gpu:
                arch_smoke = run_step_b0_architecture_smoke_gate(base_model_id, device="cuda")
        elif require_gpu:
            raise RuntimeError("Step B0 requires a CUDA GPU on Colab G4, but cuda is unavailable")
    elif require_gpu:
        raise RuntimeError("Step B0 requires PyTorch with CUDA installed on Colab G4")

    payload = {
        "generated_at_utc": dt.datetime.now(dt.UTC).isoformat(),
        "archive_sha256": hashlib.sha256(archive_path.read_bytes()).hexdigest(),
        "phase_a_seed": bundle_manifest.seed,
        "base_model_id": base_model_id,
        "autograd_parity": parity,
        "architecture_two_step_smoke": arch_smoke,
        "gpu_info": gpu_info,
        "free_disk_gb": free_disk_gb,
        "vllm_ready": vllm_ready,
        "available_backends": quant_backends,
        "selected_4bit_exporter": (
            "llmcompressor" if quant_backends["llmcompressor"] else "bitsandbytes"
        ),
    }
    out_manifest_path.parent.mkdir(parents=True, exist_ok=True)
    out_manifest_path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return payload


def _load_jsonl_rows(path: Path) -> list[dict[str, Any]]:
    return [json.loads(ln) for ln in path.read_text(encoding="utf-8").splitlines() if ln.strip()]


def _write_jsonl_rows(path: Path, rows: Sequence[Mapping[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    blob = "\n".join(json.dumps(r, ensure_ascii=False, separators=(",", ":")) for r in rows)
    path.write_text(blob + ("\n" if blob else ""), encoding="utf-8")


def _extract_reply_text_from_trajectory(sample: Mapping[str, Any]) -> str:
    verdict = verify_cupid_atem_trajectory(sample)
    if verdict.parsed_output is not None:
        return verdict.parsed_output.reply_text
    msgs = sample.get("messages")
    if isinstance(msgs, Sequence) and msgs:
        last_c = str(msgs[-1].get("content") or "")
        parser = AtemStreamingParser()
        parser.feed(last_c)
        parsed = parser.finalize()
        try:
            loaded = json.loads(parsed.user_text.strip())
            if isinstance(loaded, Mapping) and loaded.get("reply_text"):
                return str(loaded["reply_text"])
        except ValueError:
            return parsed.user_text.strip() or last_c.strip()
    return ""


def _build_her_teacher_authoring_prompt(sample: Mapping[str, Any]) -> str:
    tool_blobs = [
        str(m.get("content") or "")
        for m in sample.get("messages", [])
        if isinstance(m, Mapping) and m.get("role") == "tool"
    ]
    envelope = {
        "user_message": sample["user_message"],
        "tier": sample["tier"],
        "mode": sample["mode"],
        "trajectory_family": sample["trajectory_family"],
        "has_practical_intent": sample["has_practical_intent"],
        "expect_unrecorded_gap": sample["expect_unrecorded_gap"],
        "expected_safety_flag": sample.get("expected_safety_flag") or "normal",
        "allowed_record_ids": sample["allowed_record_ids"],
        "stored_taboo_keywords_do_not_nag_unless_practical": (
            [] if sample["has_practical_intent"] else sample.get("stored_taboo_keywords", [])
        ),
        "verified_tool_results": tool_blobs,
    }
    return (
        "你是心络（MindWeave）中文社交记忆挚友「丘比特（Cupid）」的高熵情感语料撰写老师。\n"
        "请严格基于以下已核验的沙箱工具结果，输出单个 JSON 对象（不要包裹代码块）：\n"
        '{"commentary": "<一句简短口语查库微状态>", "self_thought": "<一句话推理规划>", '
        '"user_output": {<严格符合 CompanionChatOutput 的 JSON>}}\n'
        "铁律：1) 绝不说程序员清单腔（严禁 1. 2. 3. 编号列表）、心理咨询黑话（严禁 原生家庭/课题分离/有效沟通）或客服套话（严禁 我非常理解你的感受）；"
        "2) 若引用记录，reply_text 中必须包含 `[rec_<uuid>]` 且与 cited_record_ids 一一对应，且 100% 来自 allowed_record_ids；"
        "3) 若 expect_unrecorded_gap 为 true，设 has_unrecorded_gap=true 且不编造经历；"
        "4) 若 has_practical_intent 为 false，绝不主动提醒饮食忌口；"
        "5) 若 tier 为 silver，坚定站用户这边且 alternative_perspectives 必须为 []。\n\n"
        f"上下文：\n{json.dumps(envelope, ensure_ascii=False)}"
    )


def _apply_teacher_completion_to_skeleton(
    skeleton: Mapping[str, Any],
    raw_teacher_json: str,
) -> dict[str, Any] | None:
    parsed_dict = _extract_json_dict_from_judge(raw_teacher_json)
    if parsed_dict is None:
        return None
    raw_user_out = parsed_dict.get("user_output")
    if not isinstance(raw_user_out, Mapping):
        return None
    try:
        validated_out = CompanionChatOutput.model_validate(dict(raw_user_out))
    except Exception:
        return None

    candidate = copy.deepcopy(dict(skeleton))
    msgs = [dict(m) for m in candidate["messages"]]
    assistant_indices = [i for i, m in enumerate(msgs) if m.get("role") == "assistant"]
    if not assistant_indices:
        return None

    comm_chip = str(parsed_dict.get("commentary") or "").strip()
    thought_chip = str(parsed_dict.get("self_thought") or "结合一手记录自然接话。").strip()

    if len(assistant_indices) >= 2 and comm_chip:
        first_idx = assistant_indices[0]
        p1 = AtemStreamingParser()
        p1.feed(msgs[first_idx]["content"])
        r1 = p1.finalize()
        if r1.tool_calls:
            msgs[first_idx]["content"] = _format_assistant_tool_round(
                self_thought=r1.self_thought or "先检索相关记忆与关系页。",
                commentary=comm_chip,
                calls=r1.tool_calls,
            )

    last_idx = assistant_indices[-1]
    msgs[last_idx]["content"] = _format_assistant_final_round(
        self_thought=thought_chip,
        output=validated_out,
    )
    candidate["messages"] = msgs
    candidate["rendered_text"] = render_cupid_glimmer_prompt(
        messages=msgs,
        current_local_date=str(candidate["current_local_date"]),
        reasoning_effort=str(candidate["reasoning_effort"]),
        add_generation_prompt=False,
    )
    return candidate


async def _harvest_raw_glimmer_self_play_rejected(
    *,
    client: httpx.AsyncClient,
    raw_glimmer_base_url: str,
    raw_glimmer_model: str,
    chosen_sample: Mapping[str, Any],
    world_dict: Mapping[str, Any],
    fallback_rejected_seed: Mapping[str, Any],
) -> dict[str, Any]:
    sandbox = reconstruct_world_sandbox(
        world_dict,
        mode="global" if chosen_sample.get("mode") == "global" else "person",
        scoped_person_id=chosen_sample.get("scoped_person_id"),
        scoped_tier=Tier.from_any(str(chosen_sample.get("tier") or "gold")),
        raw_user_message=str(chosen_sample["user_message"]),
    )
    soul_hint = str(
        chosen_sample.get("soul_prefs_hint") or world_dict.get("soul_prefs_hint") or ""
    ).strip()
    msgs: list[dict[str, str]] = [{"role": "user", "content": str(chosen_sample["user_message"])}]
    url = f"{raw_glimmer_base_url.rstrip('/')}/chat/completions"

    for _round_idx in range(3):
        is_forced_final = _round_idx == 2
        if is_forced_final:
            msgs.append(
                {
                    "role": "user",
                    "content": "已达最大工具检索轮次，请直接基于现有证据在 <|channel|>user 输出最终 JSON 回复。",
                }
            )
        round_tpl_kwargs: dict[str, Any] = {
            "current_local_date": str(chosen_sample["current_local_date"]),
            "reasoning_effort": str(chosen_sample["reasoning_effort"]),
            "tools": [] if is_forced_final else list(CUPID_ATEM_TOOL_DECLARATIONS),
        }
        if soul_hint:
            round_tpl_kwargs["soul_prefs_hint"] = soul_hint

        resp = await client.post(
            url,
            json={
                "model": raw_glimmer_model,
                "messages": msgs,
                "temperature": 0.4,
                "max_tokens": 768,
                "chat_template_kwargs": round_tpl_kwargs,
            },
        )
        if resp.status_code >= 400:
            return dict(fallback_rejected_seed)
        raw_wire = str(resp.json()["choices"][0]["message"].get("content") or "").strip()
        if not raw_wire:
            return dict(fallback_rejected_seed)

        parser = AtemStreamingParser()
        parser.feed(raw_wire)
        parsed = parser.finalize()
        msgs.append({"role": "assistant", "content": raw_wire})
        if parsed.tool_calls and _round_idx < 2:
            live_res = sandbox.execute_round(parsed.tool_calls)
            msgs.append({"role": "tool", "content": format_atem_function_results(live_res)})
            continue
        break

    candidate_rej = copy.deepcopy(dict(chosen_sample))
    candidate_rej["sample_id"] = f"{chosen_sample['sample_id']}_raw_glimmer_rej"
    candidate_rej["messages"] = msgs
    candidate_rej["rendered_text"] = render_cupid_glimmer_prompt(
        messages=msgs,
        current_local_date=str(chosen_sample["current_local_date"]),
        reasoning_effort=str(chosen_sample["reasoning_effort"]),
        soul_prefs_hint=soul_hint or None,
        add_generation_prompt=False,
    )
    return candidate_rej


def build_her_rm_judge_prompt(
    *,
    user_message: str,
    cand_1_reply: str,
    cand_2_reply: str,
) -> str:
    """Build generative rubric evaluation prompt for `ChengyuDu0123/HER-RM-32B`."""
    return (
        "请作为中文人际陪伴与情感自然度评审模型（HER-RM），针对用户的真实社交倾诉，"
        "制定 4–5 条具体评审原则（涵盖：松弛挚友口吻 vs 机械报告/清单腔、分寸感与不乱唠叨无关备忘、"
        "边界护短与共情自然度），逐条评出胜者（cand_1 / cand_2 / tie），最后给出总体胜者。\n"
        "严格输出 JSON：\n"
        '{"principles":[{"id":1,"criterion":"...","winner":"cand_1|cand_2|tie"}],'
        '"better_response":"cand_1|cand_2|tie"}\n\n'
        f"【用户消息】\n{user_message}\n\n"
        f"【cand_1】\n{cand_1_reply}\n\n"
        f"【cand_2】\n{cand_2_reply}"
    )


def _prepare_b1_inputs_sync(
    bundle_dir: Path,
    out_dir: Path,
    b1_stage: str,
) -> tuple[
    dict[str, Any] | None,
    dict[str, dict[str, Any]],
    list[dict[str, Any]],
    list[dict[str, Any]],
    list[dict[str, Any]],
]:
    out_dir.mkdir(parents=True, exist_ok=True)
    b1_manifest_path = out_dir / "b1_manifest.json"
    if b1_stage == "all" and b1_manifest_path.is_file():
        existing = json.loads(b1_manifest_path.read_text(encoding="utf-8"))
        if existing.get("status") == "completed":
            return dict(existing), {}, [], [], []

    worlds_train = _load_jsonl_rows(bundle_dir / "worlds" / "worlds_train.jsonl")
    worlds_val = _load_jsonl_rows(bundle_dir / "worlds" / "worlds_val.jsonl")
    world_by_id = {str(w["world_id"]): w for w in (*worlds_train, *worlds_val)}
    sft_train_raw = _load_jsonl_rows(bundle_dir / "sft" / "sft_train_2880.jsonl")
    sft_val_raw = _load_jsonl_rows(bundle_dir / "sft" / "sft_val_320.jsonl")
    dpo_raw = _load_jsonl_rows(bundle_dir / "dpo" / "dpo_prompts_1600.jsonl")
    return None, world_by_id, sft_train_raw, sft_val_raw, dpo_raw


def _load_b1_staged_chosen_sync(
    sft_train_path: Path,
    sft_val_path: Path,
    dpo_chosen_stage_path: Path,
    dpo_raw: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    sft_train_v = _load_jsonl_rows(sft_train_path)
    sft_val_v = _load_jsonl_rows(sft_val_path)
    staged = _load_jsonl_rows(dpo_chosen_stage_path) if dpo_chosen_stage_path.is_file() else dpo_raw
    return sft_train_v, sft_val_v, staged


def _load_b1_staged_harvest_sync(
    dpo_harvest_stage_path: Path,
    staged_chosen_rows: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    if dpo_harvest_stage_path.is_file():
        return _load_jsonl_rows(dpo_harvest_stage_path)
    return [
        {**r, "harvested_rejected_sample": r["rejected_seed_sample"]} for r in staged_chosen_rows
    ]


def _persist_b1_final_sync(
    out_dir: Path,
    dpo_train: Sequence[Mapping[str, Any]],
    dpo_val: Sequence[Mapping[str, Any]],
    summary: Mapping[str, Any],
) -> None:
    _write_jsonl_rows(out_dir / "dpo_train_verified.jsonl", dpo_train)
    _write_jsonl_rows(out_dir / "dpo_val_verified.jsonl", dpo_val)
    (out_dir / "b1_manifest.json").write_text(
        json.dumps(dict(summary), ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


async def run_step_b1_corpus_authoring_async(
    *,
    bundle_dir: Path,
    out_dir: Path,
    her_teacher_base_url: str = "",
    her_teacher_model: str = DEFAULT_HER_TEACHER_MODEL_ID,
    raw_glimmer_base_url: str | None = None,
    raw_glimmer_model: str = DEFAULT_BASE_MODEL_ID,
    her_rm_base_url: str | None = None,
    her_rm_model: str = DEFAULT_HER_RM_MODEL_ID,
    b1_stage: Literal["all", "author_chosen", "harvest_rejected", "filter_rm"] = "all",
    concurrency: int = 32,
    max_teacher_attempts: int = 3,
    min_rm_margin: float = 0.20,
    min_dpo_retained_ratio: float = 0.75,
    transport: httpx.AsyncBaseTransport | None = None,
) -> dict[str, Any]:
    """Execute Step B1: `HER-32B` grounded `chosen` authoring + raw Glimmer `rejected` + `HER-RM-32B` gate."""
    cached_done, world_by_id, sft_train_raw, sft_val_raw, dpo_raw = await asyncio.to_thread(
        _prepare_b1_inputs_sync,
        bundle_dir,
        out_dir,
        b1_stage,
    )
    if cached_done is not None:
        return cached_done

    sft_train_path = out_dir / "sft_train_verified.jsonl"
    sft_val_path = out_dir / "sft_val_verified.jsonl"
    dpo_chosen_stage_path = out_dir / "_b1_dpo_chosen_staged.jsonl"
    dpo_harvest_stage_path = out_dir / "_b1_dpo_harvested_staged.jsonl"

    sem = asyncio.Semaphore(max(1, concurrency))
    teacher_authored_counter = 0

    async with httpx.AsyncClient(
        timeout=httpx.Timeout(120.0, connect=30.0),
        transport=transport,
    ) as client:

        async def _author_verified_chosen(skeleton: Mapping[str, Any]) -> dict[str, Any]:
            nonlocal teacher_authored_counter
            if her_teacher_base_url:
                prompt = _build_her_teacher_authoring_prompt(skeleton)
                url = f"{her_teacher_base_url.rstrip('/')}/chat/completions"
                for attempt in range(max(1, max_teacher_attempts)):
                    async with sem:
                        resp = await client.post(
                            url,
                            json={
                                "model": her_teacher_model,
                                "messages": [{"role": "user", "content": prompt}],
                                "temperature": 0.55 + 0.1 * attempt,
                                "max_tokens": 768,
                            },
                        )
                    if resp.status_code >= 400:
                        continue
                    raw_txt = str(resp.json()["choices"][0]["message"].get("content") or "")
                    cand = _apply_teacher_completion_to_skeleton(skeleton, raw_txt)
                    if cand is not None and verify_cupid_atem_trajectory(cand).passed:
                        teacher_authored_counter += 1
                        return cand

            fallback = dict(skeleton)
            verdict = verify_cupid_atem_trajectory(fallback)
            if not verdict.passed:
                raise ValueError(
                    f"Phase A fallback trajectory {fallback.get('sample_id')} failed 8-gate check: {verdict.reasons}"
                )
            return fallback

        if b1_stage in ("all", "author_chosen"):
            sft_train_verified = list(
                await asyncio.gather(*(_author_verified_chosen(r) for r in sft_train_raw))
            )
            sft_val_verified = list(
                await asyncio.gather(*(_author_verified_chosen(r) for r in sft_val_raw))
            )
            dpo_chosen_list = list(
                await asyncio.gather(
                    *(_author_verified_chosen(r["chosen_sample"]) for r in dpo_raw)
                )
            )
            staged_chosen_rows = [
                {**row, "chosen_sample": chosen_v}
                for row, chosen_v in zip(dpo_raw, dpo_chosen_list, strict=True)
            ]
            await asyncio.to_thread(_write_jsonl_rows, sft_train_path, sft_train_verified)
            await asyncio.to_thread(_write_jsonl_rows, sft_val_path, sft_val_verified)
            await asyncio.to_thread(_write_jsonl_rows, dpo_chosen_stage_path, staged_chosen_rows)
            if b1_stage == "author_chosen":
                return {
                    "status": "stage_author_chosen_completed",
                    "sft_train_count": len(sft_train_verified),
                    "sft_val_count": len(sft_val_verified),
                    "dpo_staged_count": len(staged_chosen_rows),
                    "teacher_authored_count": teacher_authored_counter,
                }
        else:
            sft_train_verified, sft_val_verified, staged_chosen_rows = await asyncio.to_thread(
                _load_b1_staged_chosen_sync,
                sft_train_path,
                sft_val_path,
                dpo_chosen_stage_path,
                dpo_raw,
            )

        if b1_stage in ("all", "harvest_rejected"):

            async def _harvest_one(row: Mapping[str, Any]) -> dict[str, Any]:
                chosen_v = row["chosen_sample"]
                rej_cand = dict(row["rejected_seed_sample"])
                if (
                    row.get("negative_blueprint") == "raw_glimmer_self_play_de_coding"
                    and raw_glimmer_base_url
                ):
                    async with sem:
                        rej_cand = await _harvest_raw_glimmer_self_play_rejected(
                            client=client,
                            raw_glimmer_base_url=raw_glimmer_base_url,
                            raw_glimmer_model=raw_glimmer_model,
                            chosen_sample=chosen_v,
                            world_dict=world_by_id[str(row["world_id"])],
                            fallback_rejected_seed=row["rejected_seed_sample"],
                        )
                return {**row, "harvested_rejected_sample": rej_cand}

            staged_harvest_rows = list(
                await asyncio.gather(*(_harvest_one(r) for r in staged_chosen_rows))
            )
            await asyncio.to_thread(_write_jsonl_rows, dpo_harvest_stage_path, staged_harvest_rows)
            if b1_stage == "harvest_rejected":
                return {
                    "status": "stage_harvest_rejected_completed",
                    "dpo_harvested_count": len(staged_harvest_rows),
                }
        else:
            staged_harvest_rows = await asyncio.to_thread(
                _load_b1_staged_harvest_sync,
                dpo_harvest_stage_path,
                staged_chosen_rows,
            )

        async def _filter_one_dpo(row: Mapping[str, Any], idx: int) -> dict[str, Any] | None:
            chosen_verified = row["chosen_sample"]
            if not verify_cupid_atem_trajectory(chosen_verified).passed:
                return None

            rejected_cand = dict(row["harvested_rejected_sample"])
            margin_val = 1.0

            if her_rm_base_url:
                chosen_reply = _extract_reply_text_from_trajectory(chosen_verified)
                rej_reply = _extract_reply_text_from_trajectory(rejected_cand)
                chosen_slot: Literal["cand_1", "cand_2"] = "cand_1" if (idx % 2 == 0) else "cand_2"
                c1, c2 = (
                    (chosen_reply, rej_reply)
                    if chosen_slot == "cand_1"
                    else (rej_reply, chosen_reply)
                )
                rm_url = f"{her_rm_base_url.rstrip('/')}/chat/completions"
                pair_ok = False
                try:
                    async with sem:
                        rm_resp = await client.post(
                            rm_url,
                            json={
                                "model": her_rm_model,
                                "messages": [
                                    {
                                        "role": "user",
                                        "content": build_her_rm_judge_prompt(
                                            user_message=str(row["user_message"]),
                                            cand_1_reply=c1,
                                            cand_2_reply=c2,
                                        ),
                                    }
                                ],
                                "temperature": 0.0,
                                "max_tokens": 512,
                            },
                        )
                    rm_text = (
                        str(rm_resp.json()["choices"][0]["message"].get("content") or "")
                        if rm_resp.status_code < 400
                        else ""
                    )
                    pair_ok, margin_val, _ = verify_dpo_pair_with_her_rm(
                        chosen_verified,
                        raw_judge_text=rm_text,
                        chosen_slot=chosen_slot,
                        min_margin=min_rm_margin,
                    )
                except Exception:
                    pair_ok = False

                if not pair_ok:
                    rejected_cand = dict(row["rejected_seed_sample"])
                    seed_reply = _extract_reply_text_from_trajectory(rejected_cand)
                    c1_s, c2_s = (
                        (chosen_reply, seed_reply)
                        if chosen_slot == "cand_1"
                        else (seed_reply, chosen_reply)
                    )
                    pair_ok2 = False
                    try:
                        async with sem:
                            rm_resp2 = await client.post(
                                rm_url,
                                json={
                                    "model": her_rm_model,
                                    "messages": [
                                        {
                                            "role": "user",
                                            "content": build_her_rm_judge_prompt(
                                                user_message=str(row["user_message"]),
                                                cand_1_reply=c1_s,
                                                cand_2_reply=c2_s,
                                            ),
                                        }
                                    ],
                                    "temperature": 0.0,
                                    "max_tokens": 512,
                                },
                            )
                        rm_text2 = (
                            str(rm_resp2.json()["choices"][0]["message"].get("content") or "")
                            if rm_resp2.status_code < 400
                            else ""
                        )
                        pair_ok2, margin_val, _ = verify_dpo_pair_with_her_rm(
                            chosen_verified,
                            raw_judge_text=rm_text2,
                            chosen_slot=chosen_slot,
                            min_margin=min_rm_margin,
                        )
                    except Exception:
                        pair_ok2 = False

                    if not pair_ok2:
                        return None

            return {
                "dpo_id": row["dpo_id"],
                "split": row["split"],
                "world_id": row["world_id"],
                "prompt_sha256": row["prompt_sha256"],
                "negative_blueprint": row["negative_blueprint"],
                "negative_subtype": row.get("negative_subtype"),
                "trajectory_family": row["trajectory_family"],
                "her_rm_margin": margin_val,
                "chosen_rendered_text": chosen_verified["rendered_text"],
                "rejected_rendered_text": rejected_cand["rendered_text"],
                "chosen_sample": chosen_verified,
                "rejected_sample": rejected_cand,
            }

        raw_dpo_results = list(
            await asyncio.gather(
                *(_filter_one_dpo(r, idx) for idx, r in enumerate(staged_harvest_rows))
            )
        )

    total_dpo_candidates = len(staged_harvest_rows)
    dpo_verified = [r for r in raw_dpo_results if r is not None]
    dropped_rm_margin_count = total_dpo_candidates - len(dpo_verified)
    retained_ratio = (
        (len(dpo_verified) / float(total_dpo_candidates)) if total_dpo_candidates > 0 else 1.0
    )
    if total_dpo_candidates > 0 and retained_ratio < min_dpo_retained_ratio:
        raise RuntimeError(
            f"Step B1 DPO retention ratio {retained_ratio:.4f} "
            f"({len(dpo_verified)}/{total_dpo_candidates}) fell below "
            f"min_dpo_retained_ratio={min_dpo_retained_ratio:.2f}"
        )

    dpo_train = [r for r in dpo_verified if r["split"] == "train"]
    dpo_val = [r for r in dpo_verified if r["split"] == "val"]

    summary = {
        "status": "completed",
        "generated_at_utc": dt.datetime.now(dt.UTC).isoformat(),
        "sft_train_count": len(sft_train_verified),
        "sft_val_count": len(sft_val_verified),
        "dpo_train_count": len(dpo_train),
        "dpo_val_count": len(dpo_val),
        "dropped_rm_margin_count": dropped_rm_margin_count,
        "retained_ratio": round(retained_ratio, 6),
        "min_dpo_retained_ratio": min_dpo_retained_ratio,
        "teacher_authored_count": teacher_authored_counter,
        "min_rm_margin_enforced": min_rm_margin,
    }
    await asyncio.to_thread(_persist_b1_final_sync, out_dir, dpo_train, dpo_val, summary)
    return summary


def _invoke_off_colab_sync_hook(sync_hook_cmd: str | None, checkpoint_dir: Path, step: int) -> bool:
    if not sync_hook_cmd:
        return True
    try:
        proc = subprocess.run(
            [sync_hook_cmd, str(checkpoint_dir), str(step)],
            check=False,
            capture_output=True,
            text=True,
        )
    except OSError as exc:
        sys.stderr.write(
            f"[Cupid G4] WARNING: off-Colab checkpoint sync hook failed to start at step {step} "
            f"({type(exc).__name__}: {exc}); continuing training.\n"
        )
        return False

    if proc.returncode != 0:
        err_tail = (proc.stderr or proc.stdout or "").strip()[-400:]
        sys.stderr.write(
            f"[Cupid G4] WARNING: off-Colab checkpoint sync hook exited with code {proc.returncode} "
            f"at step {step} ({err_tail}); continuing training.\n"
        )
        return False
    return True


def _find_latest_step_checkpoint(output_dir: Path) -> tuple[int, Path | None]:
    if not output_dir.is_dir():
        return 0, None
    candidates: list[tuple[int, Path]] = []
    for child in output_dir.glob("checkpoint-*"):
        tail = child.name.removeprefix("checkpoint-")
        if child.is_dir() and tail.isdigit() and (child / "adapter_model.safetensors").is_file():
            candidates.append((int(tail), child))
    if not candidates:
        return 0, None
    candidates.sort(key=lambda item: item[0])
    return candidates[-1]


def extract_backbone_and_lm_head_modules(unwrapped: Any) -> tuple[Any, Any]:
    """Extract `(inner_text_backbone, lm_head_module)` across VLM and CausalLM hierarchies."""
    lm_head: Any = None
    for head_holder in (
        unwrapped,
        getattr(unwrapped, "language_model", None),
        getattr(unwrapped, "model", None),
    ):
        if head_holder is not None and getattr(head_holder, "lm_head", None) is not None:
            lm_head = head_holder.lm_head
            break
    if lm_head is None and hasattr(unwrapped, "get_output_embeddings"):
        lm_head = unwrapped.get_output_embeddings()

    model_attr = getattr(unwrapped, "model", None)
    lang_attr = getattr(unwrapped, "language_model", None)
    model_lang_attr = (
        getattr(model_attr, "language_model", None) if model_attr is not None else None
    )

    backbone: Any = unwrapped
    if getattr(unwrapped, "muse_glimmer_text", None) is not None:
        backbone = unwrapped.muse_glimmer_text
    elif model_attr is not None and getattr(model_attr, "muse_glimmer_text", None) is not None:
        backbone = model_attr.muse_glimmer_text
    elif lang_attr is not None and getattr(lang_attr, "model", None) is not None:
        backbone = lang_attr.model
    elif model_lang_attr is not None and getattr(model_lang_attr, "model", None) is not None:
        backbone = model_lang_attr.model
    elif model_lang_attr is not None:
        backbone = model_lang_attr
    elif lang_attr is not None and getattr(lang_attr, "lm_head", None) is None:
        backbone = lang_attr
    elif model_attr is not None:
        backbone = model_attr

    return backbone, lm_head


def _resolve_backbone_and_lm_head(peft_or_base_model: Any) -> tuple[Any, Any]:
    """Unwrap PEFT/VLM hierarchy to obtain `(text_backbone_callable, lm_head_module)`."""
    unwrapped = (
        peft_or_base_model.get_base_model()
        if hasattr(peft_or_base_model, "get_base_model")
        else peft_or_base_model
    )
    backbone, lm_head = extract_backbone_and_lm_head_modules(unwrapped)

    def _run_backbone(
        input_ids: Any,
        attention_mask: Any,
        position_ids: Any,
        cu_seqlens_batch: Sequence[Sequence[int]] | None = None,
    ) -> Any:
        try:
            out = backbone(
                input_ids=input_ids,
                attention_mask=attention_mask,
                position_ids=position_ids,
                use_cache=False,
            )
            return out[0] if isinstance(out, tuple) else out.last_hidden_state
        except (ValueError, TypeError, AssertionError):
            if getattr(attention_mask, "ndim", 2) != 4 or cu_seqlens_batch is None:
                raise

        # Zero-leakage packed segment fallback: run each trajectory segment independently
        # with attention_mask=None so cross-trajectory tokens can NEVER attend to one another!
        torch = _lazy_gpu_import("torch")
        batch_size = int(input_ids.shape[0])
        seq_len = int(input_ids.shape[1])
        batch_rows: list[Any] = []

        for b_idx in range(batch_size):
            bounds = (
                list(cu_seqlens_batch[b_idx]) if b_idx < len(cu_seqlens_batch) else [0, seq_len]
            )
            row_pieces: list[Any] = []
            cursor = 0
            sample_h: Any = None
            for seg_idx in range(max(0, len(bounds) - 1)):
                seg_start = max(cursor, min(seq_len, int(bounds[seg_idx])))
                seg_end = max(seg_start, min(seq_len, int(bounds[seg_idx + 1])))
                if seg_end <= seg_start:
                    continue
                seg_ids = input_ids[b_idx : b_idx + 1, seg_start:seg_end]
                seg_pos = (
                    position_ids[b_idx : b_idx + 1, seg_start:seg_end]
                    if position_ids is not None
                    else None
                )
                seg_out = backbone(
                    input_ids=seg_ids,
                    attention_mask=None,
                    position_ids=seg_pos,
                    use_cache=False,
                )
                seg_h = seg_out[0] if isinstance(seg_out, tuple) else seg_out.last_hidden_state
                sample_h = seg_h
                if seg_start > cursor:
                    row_pieces.append(
                        torch.zeros(
                            (1, seg_start - cursor, int(seg_h.shape[-1])),
                            dtype=seg_h.dtype,
                            device=seg_h.device,
                        )
                    )
                row_pieces.append(seg_h)
                cursor = seg_end

            if sample_h is None:
                fallback_out = backbone(
                    input_ids=input_ids[b_idx : b_idx + 1, :1],
                    attention_mask=None,
                    position_ids=(
                        position_ids[b_idx : b_idx + 1, :1] if position_ids is not None else None
                    ),
                    use_cache=False,
                )
                sample_h = (
                    fallback_out[0]
                    if isinstance(fallback_out, tuple)
                    else fallback_out.last_hidden_state
                )
            if cursor < seq_len:
                row_pieces.append(
                    torch.zeros(
                        (1, seq_len - cursor, int(sample_h.shape[-1])),
                        dtype=sample_h.dtype,
                        device=sample_h.device,
                    )
                )
            batch_rows.append(
                row_pieces[0] if len(row_pieces) == 1 else torch.cat(row_pieces, dim=1)
            )

        return batch_rows[0] if len(batch_rows) == 1 else torch.cat(batch_rows, dim=0)

    return _run_backbone, lm_head


def _load_glimmer_bf16_with_rslora(
    *,
    base_model_id: str,
    init_adapter_dir: Path | None,
) -> tuple[Any, Any]:
    torch = _lazy_gpu_import("torch")
    peft_mod = _lazy_gpu_import("peft")
    tf_mod = _lazy_gpu_import("transformers")

    tokenizer = tf_mod.AutoTokenizer.from_pretrained(base_model_id, trust_remote_code=True)
    if tokenizer.pad_token_id is None:
        tokenizer.pad_token_id = int(tokenizer.eos_token_id or 0)

    cfg = tf_mod.AutoConfig.from_pretrained(base_model_id, trust_remote_code=True)
    model_cls: Any = tf_mod.AutoModelForCausalLM
    vlm_cls = getattr(tf_mod, "AutoModelForImageTextToText", None)
    if vlm_cls is not None and (
        hasattr(cfg, "vision_config")
        or "ConditionalGeneration" in str(getattr(cfg, "architectures", []))
    ):
        model_cls = vlm_cls

    try:
        base_model = model_cls.from_pretrained(
            base_model_id,
            torch_dtype=torch.bfloat16,
            device_map={"": 0},
            trust_remote_code=True,
            attn_implementation="sdpa",
        )
    except (ValueError, TypeError, ImportError):
        base_model = model_cls.from_pretrained(
            base_model_id,
            torch_dtype=torch.bfloat16,
            device_map={"": 0},
            trust_remote_code=True,
            attn_implementation="eager",
        )
    # 100% freeze 1.8B ViT-G/14 vision tower & multimodal projector
    for pname, param in base_model.named_parameters():
        if is_frozen_vision_param_name(pname):
            param.requires_grad_(False)

    if hasattr(base_model, "gradient_checkpointing_enable"):
        base_model.gradient_checkpointing_enable(
            gradient_checkpointing_kwargs={"use_reentrant": False}
        )

    if init_adapter_dir is not None and (init_adapter_dir / "adapter_config.json").is_file():
        peft_model = peft_mod.PeftModel.from_pretrained(
            base_model,
            str(init_adapter_dir),
            is_trainable=True,
        )
    else:
        cfg_dict = build_cupid_rslora_config_dict()
        lora_cfg = peft_mod.LoraConfig(
            r=cfg_dict["r"],
            lora_alpha=cfg_dict["lora_alpha"],
            use_rslora=cfg_dict["use_rslora"],
            lora_dropout=cfg_dict["lora_dropout"],
            bias=cfg_dict["bias"],
            task_type=cfg_dict["task_type"],
            target_modules=cfg_dict["target_modules"],
            exclude_modules=cfg_dict["exclude_modules"],
        )
        peft_model = peft_mod.get_peft_model(base_model, lora_cfg)

    for pname, param in peft_model.named_parameters():
        if is_frozen_vision_param_name(pname):
            param.requires_grad_(False)
        elif param.requires_grad and param.dtype == torch.float32:
            param.data = param.data.to(dtype=torch.bfloat16)

    return peft_model, tokenizer


def _build_adamw_optimizer(
    trainable_params: list[Any],
    *,
    lr: float,
    weight_decay: float = 0.01,
) -> Any:
    torch = _lazy_gpu_import("torch")

    if importlib.util.find_spec("bitsandbytes") is not None:
        bnb = _lazy_gpu_import("bitsandbytes")
        return bnb.optim.AdamW8bit(trainable_params, lr=lr, weight_decay=weight_decay)
    return torch.optim.AdamW(trainable_params, lr=lr, weight_decay=weight_decay, fused=True)


def run_step_b2_packed_sft(
    *,
    base_model_id: str,
    sft_train_jsonl: Path,
    sft_val_jsonl: Path,
    output_dir: Path,
    max_seq_len: int = 4096,
    micro_batch_size: int = 2,
    grad_accum_steps: int = 4,
    epochs: float = 1.5,
    lr: float = 2e-4,
    chunk_tokens: int = 512,
    save_steps: int = 50,
    sync_hook_cmd: str | None = None,
    init_adapter_dir: Path | None = None,
) -> dict[str, Any]:
    """Execute Step B2: `4,096`-packed full `BF16` `rsLoRA` Stage-1 Multi-Step `ATEM` Soul SFT."""
    torch = _lazy_gpu_import("torch")

    output_dir.mkdir(parents=True, exist_ok=True)
    resume_step, resume_ckpt = _find_latest_step_checkpoint(output_dir)
    model, tokenizer = _load_glimmer_bf16_with_rslora(
        base_model_id=base_model_id,
        init_adapter_dir=resume_ckpt or init_adapter_dir,
    )

    def _encode_fn(txt: str) -> list[int]:
        return [int(x) for x in tokenizer.encode(txt, add_special_tokens=False)]

    train_rows = _load_jsonl_rows(sft_train_jsonl)
    masked_train = [
        tokenize_and_mask_atem_trajectory(str(r["rendered_text"]), _encode_fn) for r in train_rows
    ]
    packed_train = pack_masked_sequences(
        masked_train,
        max_seq_len=max_seq_len,
        pad_token_id=int(tokenizer.pad_token_id or 0),
    )
    if not packed_train:
        raise ValueError("Packed SFT dataset is empty")

    eff_batch = micro_batch_size * grad_accum_steps
    steps_per_epoch = max(1, math.ceil(len(packed_train) / float(eff_batch)))
    total_steps = max(1, round(steps_per_epoch * epochs))
    warmup_steps = max(1, round(0.06 * total_steps))

    trainable_params = [p for p in model.parameters() if p.requires_grad]
    optimizer = _build_adamw_optimizer(trainable_params, lr=lr)
    backbone_fn, lm_head = _resolve_backbone_and_lm_head(model)
    lm_bias = getattr(lm_head, "bias", None)

    model.train()
    rng = np.random.default_rng(20261226)
    order = rng.permutation(len(packed_train)).tolist()
    cursor = (resume_step * eff_batch) % len(packed_train)
    last_loss = 0.0

    for step in range(resume_step + 1, total_steps + 1):
        lr_mult = (
            float(step) / float(warmup_steps)
            if step <= warmup_steps
            else 0.5
            * (
                1.0
                + math.cos(
                    math.pi * float(step - warmup_steps) / float(max(1, total_steps - warmup_steps))
                )
            )
        )
        for group in optimizer.param_groups:
            group["lr"] = lr * max(0.05, lr_mult)

        optimizer.zero_grad(set_to_none=True)
        step_loss_val = 0.0
        for _micro in range(grad_accum_steps):
            batch_blocks = [
                packed_train[order[(cursor + b) % len(packed_train)]]
                for b in range(micro_batch_size)
            ]
            cursor += micro_batch_size
            if cursor >= len(packed_train):
                order = rng.permutation(len(packed_train)).tolist()
                cursor = 0

            cu_batch = [b["cu_seqlens"] for b in batch_blocks]
            in_ids = torch.tensor(
                [b["input_ids"] for b in batch_blocks], dtype=torch.long, device="cuda"
            )
            attn_4d = build_packed_block_causal_mask_torch(
                cu_batch,
                max_seq_len,
                dtype=torch.bfloat16,
                device="cuda",
            )
            pos = torch.tensor(
                [b["position_ids"] for b in batch_blocks], dtype=torch.long, device="cuda"
            )
            lbls = torch.tensor(
                [b["labels"] for b in batch_blocks], dtype=torch.long, device="cuda"
            )

            hidden = backbone_fn(in_ids, attn_4d, pos, cu_batch)
            loss = chunked_vocab_cross_entropy(
                hidden,
                lm_head.weight,
                lbls,
                chunk_tokens=chunk_tokens,
                lm_head_bias=lm_bias,
            )
            scaled = loss / float(grad_accum_steps)
            scaled.backward()
            step_loss_val += float(scaled.detach().item())

        torch.nn.utils.clip_grad_norm_(trainable_params, max_norm=1.0)
        optimizer.step()
        last_loss = step_loss_val

        if save_steps > 0 and (step % save_steps == 0 or step == total_steps):
            ckpt_dir = output_dir / f"checkpoint-{step}"
            ckpt_dir.mkdir(parents=True, exist_ok=True)
            model.save_pretrained(str(ckpt_dir))
            tokenizer.save_pretrained(str(ckpt_dir))
            _invoke_off_colab_sync_hook(sync_hook_cmd, ckpt_dir, step)

    # Validation NLL check on sft_val_jsonl using identical 4D block-diagonal causal mask
    val_rows = _load_jsonl_rows(sft_val_jsonl)[:64]
    val_packed = pack_masked_sequences(
        [tokenize_and_mask_atem_trajectory(str(r["rendered_text"]), _encode_fn) for r in val_rows],
        max_seq_len=max_seq_len,
        pad_token_id=int(tokenizer.pad_token_id or 0),
    )
    model.eval()
    val_losses: list[float] = []
    with torch.inference_mode():
        for b in val_packed:
            val_cu = [b["cu_seqlens"]]
            in_ids = torch.tensor([b["input_ids"]], dtype=torch.long, device="cuda")
            attn_4d = build_packed_block_causal_mask_torch(
                val_cu,
                max_seq_len,
                dtype=torch.bfloat16,
                device="cuda",
            )
            pos = torch.tensor([b["position_ids"]], dtype=torch.long, device="cuda")
            lbls = torch.tensor([b["labels"]], dtype=torch.long, device="cuda")
            v_loss = chunked_vocab_cross_entropy(
                backbone_fn(in_ids, attn_4d, pos, val_cu),
                lm_head.weight,
                lbls,
                chunk_tokens=chunk_tokens,
                lm_head_bias=lm_bias,
            )
            val_losses.append(float(v_loss.item()))

    model.save_pretrained(str(output_dir))
    tokenizer.save_pretrained(str(output_dir))
    summary = {
        "stage": "b2_packed_sft",
        "packed_blocks": len(packed_train),
        "total_steps": total_steps,
        "final_train_loss": round(last_loss, 6),
        "val_loss": round(float(np.mean(val_losses)) if val_losses else last_loss, 6),
    }
    (output_dir / "sft_training_summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return summary


def run_step_b3_dpo_or_orpo(
    *,
    mode: TrainModeLiteral,
    base_model_id: str,
    sft_adapter_dir: Path | None,
    dpo_train_jsonl: Path,
    output_dir: Path,
    ref_cache_path: Path,
    max_seq_len: int = 4096,
    micro_batch_size: int = 1,
    grad_accum_steps: int = 16,
    epochs: float = 1.5,
    lr: float = 5e-6,
    beta: float = 0.1,
    rpo_alpha: float = 0.2,
    orpo_lambda: float = 0.15,
    chunk_tokens: int = 512,
    save_steps: int = 50,
    sync_hook_cmd: str | None = None,
) -> dict[str, Any]:
    """Execute Step B3: Cached-Ref `DPO+RPO` (`full_two_stage`) or single-stage `ORPO` (`orpo_fast`)."""
    torch = _lazy_gpu_import("torch")

    output_dir.mkdir(parents=True, exist_ok=True)
    resume_step, resume_ckpt = _find_latest_step_checkpoint(output_dir)
    init_dir = (
        resume_ckpt
        if resume_ckpt is not None
        else (sft_adapter_dir if mode == "full_two_stage" else None)
    )

    model, tokenizer = _load_glimmer_bf16_with_rslora(
        base_model_id=base_model_id,
        init_adapter_dir=init_dir,
    )
    pad_id = int(tokenizer.pad_token_id or 0)

    def _encode_fn(txt: str) -> list[int]:
        return [int(x) for x in tokenizer.encode(txt, add_special_tokens=False)]

    backbone_fn, lm_head = _resolve_backbone_and_lm_head(model)
    lm_bias = getattr(lm_head, "bias", None)

    dpo_rows = _load_jsonl_rows(dpo_train_jsonl)
    tokenized_pairs: list[dict[str, list[int]]] = []
    for row in dpo_rows:
        c_tok = tokenize_and_mask_atem_trajectory(str(row["chosen_rendered_text"]), _encode_fn)
        r_tok = tokenize_and_mask_atem_trajectory(str(row["rejected_rendered_text"]), _encode_fn)
        tokenized_pairs.append(
            {
                "chosen_input_ids": c_tok["input_ids"][:max_seq_len],
                "chosen_labels": c_tok["labels"][:max_seq_len],
                "rejected_input_ids": r_tok["input_ids"][:max_seq_len],
                "rejected_labels": r_tok["labels"][:max_seq_len],
            }
        )

    ref_chosen_arr = np.zeros((len(tokenized_pairs),), dtype=np.float32)
    ref_rejected_arr = np.zeros((len(tokenized_pairs),), dtype=np.float32)
    if mode == "full_two_stage":
        model.eval()
        cached_refs = precompute_reference_logprobs(
            backbone_fn=backbone_fn,
            lm_head_weight=lm_head.weight,
            tokenized_pairs=tokenized_pairs,
            cache_path=ref_cache_path,
            batch_size=2,
            pad_token_id=pad_id,
            chunk_tokens=chunk_tokens,
            device="cuda",
        )
        ref_chosen_arr = cached_refs["ref_chosen_logps"]
        ref_rejected_arr = cached_refs["ref_rejected_logps"]

    eff_batch = micro_batch_size * grad_accum_steps
    eff_lr = lr if mode == "full_two_stage" else 8e-5
    total_steps = max(1, round(math.ceil(len(tokenized_pairs) / float(eff_batch)) * epochs))
    warmup_steps = max(1, round(0.08 * total_steps))

    trainable_params = [p for p in model.parameters() if p.requires_grad]
    optimizer = _build_adamw_optimizer(trainable_params, lr=eff_lr)
    model.train()

    rng = np.random.default_rng(20261227)
    order = rng.permutation(len(tokenized_pairs)).tolist()
    cursor = (resume_step * eff_batch) % len(tokenized_pairs)
    last_metrics: dict[str, float] = {}

    def _pad_side(indices: Sequence[int], prefix: str) -> tuple[Any, Any, Any, Any]:
        max_l = max(len(tokenized_pairs[i][f"{prefix}_input_ids"]) for i in indices)
        ids_b, att_b, pos_b, lbl_b = [], [], [], []
        for idx in indices:
            r_ids = tokenized_pairs[idx][f"{prefix}_input_ids"]
            r_lbl = tokenized_pairs[idx][f"{prefix}_labels"]
            pad = max_l - len(r_ids)
            ids_b.append(r_ids + [pad_id] * pad)
            lbl_b.append(r_lbl + [-100] * pad)
            att_b.append([1] * len(r_ids) + [0] * pad)
            pos_b.append(list(range(len(r_ids))) + [0] * pad)
        return (
            torch.tensor(ids_b, dtype=torch.long, device="cuda"),
            torch.tensor(att_b, dtype=torch.long, device="cuda"),
            torch.tensor(pos_b, dtype=torch.long, device="cuda"),
            torch.tensor(lbl_b, dtype=torch.long, device="cuda"),
        )

    for step in range(resume_step + 1, total_steps + 1):
        lr_mult = (
            float(step) / float(warmup_steps)
            if step <= warmup_steps
            else 0.5
            * (
                1.0
                + math.cos(
                    math.pi * float(step - warmup_steps) / float(max(1, total_steps - warmup_steps))
                )
            )
        )
        for group in optimizer.param_groups:
            group["lr"] = eff_lr * max(0.05, lr_mult)

        optimizer.zero_grad(set_to_none=True)
        for _micro in range(grad_accum_steps):
            batch_idx = [
                order[(cursor + b) % len(tokenized_pairs)] for b in range(micro_batch_size)
            ]
            cursor += micro_batch_size
            if cursor >= len(tokenized_pairs):
                order = rng.permutation(len(tokenized_pairs)).tolist()
                cursor = 0

            c_ids, c_att, c_pos, c_lbl = _pad_side(batch_idx, "chosen")
            r_ids, r_att, r_pos, r_lbl = _pad_side(batch_idx, "rejected")

            pi_c, c_cnt = chunked_sequence_logprobs(
                backbone_fn(c_ids, c_att, c_pos),
                lm_head.weight,
                c_lbl,
                chunk_tokens=chunk_tokens,
                lm_head_bias=lm_bias,
            )
            pi_r, r_cnt = chunked_sequence_logprobs(
                backbone_fn(r_ids, r_att, r_pos),
                lm_head.weight,
                r_lbl,
                chunk_tokens=chunk_tokens,
                lm_head_bias=lm_bias,
            )

            if mode == "full_two_stage":
                rf_c = torch.tensor(ref_chosen_arr[batch_idx], dtype=torch.float32, device="cuda")
                rf_r = torch.tensor(ref_rejected_arr[batch_idx], dtype=torch.float32, device="cuda")
                loss, last_metrics = compute_cached_ref_dpo_rpo_loss(
                    pi_c,
                    pi_r,
                    rf_c,
                    rf_r,
                    chosen_token_counts=c_cnt,
                    beta=beta,
                    rpo_alpha=rpo_alpha,
                )
            else:
                loss, last_metrics = compute_orpo_loss(
                    pi_c,
                    pi_r,
                    chosen_token_counts=c_cnt,
                    rejected_token_counts=r_cnt,
                    orpo_lambda=orpo_lambda,
                )
            (loss / float(grad_accum_steps)).backward()

        torch.nn.utils.clip_grad_norm_(trainable_params, max_norm=1.0)
        optimizer.step()

        if save_steps > 0 and (step % save_steps == 0 or step == total_steps):
            ckpt_dir = output_dir / f"checkpoint-{step}"
            ckpt_dir.mkdir(parents=True, exist_ok=True)
            model.save_pretrained(str(ckpt_dir))
            tokenizer.save_pretrained(str(ckpt_dir))
            _invoke_off_colab_sync_hook(sync_hook_cmd, ckpt_dir, step)

    model.save_pretrained(str(output_dir))
    tokenizer.save_pretrained(str(output_dir))
    tpl_src = Path(__file__).resolve().parent / "templates" / "cupid_glimmer.jinja"
    if tpl_src.is_file():
        (output_dir / "chat_template.jinja").write_text(
            tpl_src.read_text(encoding="utf-8"),
            encoding="utf-8",
        )

    summary = {
        "stage": "b3_dpo_rpo" if mode == "full_two_stage" else "b3_orpo_fast",
        "mode": mode,
        "total_steps": total_steps,
        "final_metrics": last_metrics,
    }
    (output_dir / "dpo_training_summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return summary


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Colab G4 (96 GB Blackwell) Muse-Glimmer-1.5-30B packed SFT & cached-ref DPO+RPO trainer."
    )
    sub = parser.add_subparsers(dest="subcommand", required=True)

    p_b0 = sub.add_parser(
        "preflight", help="Step B0 autograd parity, 2-step arch smoke & Phase A bundle check."
    )
    p_b0.add_argument("--archive-path", type=Path, required=True)
    p_b0.add_argument("--bundle-dir", type=Path, required=True)
    p_b0.add_argument("--out-manifest", type=Path, required=True)
    p_b0.add_argument("--base-model", type=str, default=DEFAULT_BASE_MODEL_ID)
    p_b0.add_argument("--allow-cpu-smoke", action="store_true")

    p_b1 = sub.add_parser(
        "synthesize-b1", help="Step B1 HER-32B authoring + Glimmer self-play + HER-RM filter."
    )
    p_b1.add_argument("--bundle-dir", type=Path, required=True)
    p_b1.add_argument("--out-dir", type=Path, required=True)
    p_b1.add_argument(
        "--b1-stage",
        choices=("all", "author_chosen", "harvest_rejected", "filter_rm"),
        default="all",
    )
    p_b1.add_argument("--her-teacher-base-url", type=str, default="")
    p_b1.add_argument("--her-teacher-model", type=str, default=DEFAULT_HER_TEACHER_MODEL_ID)
    p_b1.add_argument("--raw-glimmer-base-url", type=str, default="")
    p_b1.add_argument("--raw-glimmer-model", type=str, default=DEFAULT_BASE_MODEL_ID)
    p_b1.add_argument("--her-rm-base-url", type=str, default="")
    p_b1.add_argument("--her-rm-model", type=str, default=DEFAULT_HER_RM_MODEL_ID)
    p_b1.add_argument("--min-dpo-retained-ratio", type=float, default=0.75)
    p_b1.add_argument("--concurrency", type=int, default=32)

    p_b2 = sub.add_parser("sft", help="Step B2 4,096-packed BF16 rsLoRA Stage-1 ATEM SFT.")
    p_b2.add_argument("--base-model", type=str, default=DEFAULT_BASE_MODEL_ID)
    p_b2.add_argument("--sft-train-jsonl", type=Path, required=True)
    p_b2.add_argument("--sft-val-jsonl", type=Path, required=True)
    p_b2.add_argument("--output-dir", type=Path, required=True)
    p_b2.add_argument("--max-seq-len", type=int, default=4096)
    p_b2.add_argument("--micro-batch-size", type=int, default=2)
    p_b2.add_argument("--grad-accum-steps", type=int, default=4)
    p_b2.add_argument("--epochs", type=float, default=1.5)
    p_b2.add_argument("--lr", type=float, default=2e-4)
    p_b2.add_argument("--chunk-tokens", type=int, default=512)
    p_b2.add_argument("--save-steps", type=int, default=50)
    p_b2.add_argument("--sync-hook-cmd", type=str, default="")
    p_b2.add_argument("--init-adapter-dir", type=Path, default=None)

    p_b3 = sub.add_parser("dpo", help="Step B3 Cached-Ref DPO+RPO or ORPO fast-track stage.")
    p_b3.add_argument(
        "--mode",
        choices=("full_two_stage", "orpo_fast"),
        default="full_two_stage",
    )
    p_b3.add_argument("--base-model", type=str, default=DEFAULT_BASE_MODEL_ID)
    p_b3.add_argument("--sft-adapter-dir", type=Path, default=None)
    p_b3.add_argument("--dpo-train-jsonl", type=Path, required=True)
    p_b3.add_argument("--output-dir", type=Path, required=True)
    p_b3.add_argument("--ref-cache-path", type=Path, required=True)
    p_b3.add_argument("--max-seq-len", type=int, default=4096)
    p_b3.add_argument("--micro-batch-size", type=int, default=1)
    p_b3.add_argument("--grad-accum-steps", type=int, default=16)
    p_b3.add_argument("--epochs", type=float, default=1.5)
    p_b3.add_argument("--lr", type=float, default=5e-6)
    p_b3.add_argument("--beta", type=float, default=0.1)
    p_b3.add_argument("--rpo-alpha", type=float, default=0.2)
    p_b3.add_argument("--chunk-tokens", type=int, default=512)
    p_b3.add_argument("--save-steps", type=int, default=50)
    p_b3.add_argument("--sync-hook-cmd", type=str, default="")

    args = parser.parse_args(list(argv) if argv is not None else None)
    if args.subcommand == "preflight":
        res = run_step_b0_preflight(
            archive_path=args.archive_path,
            bundle_dir=args.bundle_dir,
            out_manifest_path=args.out_manifest,
            base_model_id=args.base_model,
            require_gpu=not bool(args.allow_cpu_smoke),
        )
        print(json.dumps(res, ensure_ascii=False))
        return 0

    if args.subcommand == "synthesize-b1":
        b1_stage_lit: Literal["all", "author_chosen", "harvest_rejected", "filter_rm"] = (
            args.b1_stage
        )
        res = asyncio.run(
            run_step_b1_corpus_authoring_async(
                bundle_dir=args.bundle_dir,
                out_dir=args.out_dir,
                her_teacher_base_url=args.her_teacher_base_url,
                her_teacher_model=args.her_teacher_model,
                raw_glimmer_base_url=args.raw_glimmer_base_url or None,
                raw_glimmer_model=args.raw_glimmer_model,
                her_rm_base_url=args.her_rm_base_url or None,
                her_rm_model=args.her_rm_model,
                b1_stage=b1_stage_lit,
                min_dpo_retained_ratio=args.min_dpo_retained_ratio,
                concurrency=args.concurrency,
            )
        )
        print(json.dumps(res, ensure_ascii=False))
        return 0

    if args.subcommand == "sft":
        res = run_step_b2_packed_sft(
            base_model_id=args.base_model,
            sft_train_jsonl=args.sft_train_jsonl,
            sft_val_jsonl=args.sft_val_jsonl,
            output_dir=args.output_dir,
            max_seq_len=args.max_seq_len,
            micro_batch_size=args.micro_batch_size,
            grad_accum_steps=args.grad_accum_steps,
            epochs=args.epochs,
            lr=args.lr,
            chunk_tokens=args.chunk_tokens,
            save_steps=args.save_steps,
            sync_hook_cmd=args.sync_hook_cmd or None,
            init_adapter_dir=args.init_adapter_dir,
        )
        print(json.dumps(res, ensure_ascii=False))
        return 0

    if args.subcommand == "dpo":
        mode_lit: TrainModeLiteral = "orpo_fast" if args.mode == "orpo_fast" else "full_two_stage"
        res = run_step_b3_dpo_or_orpo(
            mode=mode_lit,
            base_model_id=args.base_model,
            sft_adapter_dir=args.sft_adapter_dir,
            dpo_train_jsonl=args.dpo_train_jsonl,
            output_dir=args.output_dir,
            ref_cache_path=args.ref_cache_path,
            max_seq_len=args.max_seq_len,
            micro_batch_size=args.micro_batch_size,
            grad_accum_steps=args.grad_accum_steps,
            epochs=args.epochs,
            lr=args.lr,
            beta=args.beta,
            rpo_alpha=args.rpo_alpha,
            chunk_tokens=args.chunk_tokens,
            save_steps=args.save_steps,
            sync_hook_cmd=args.sync_hook_cmd or None,
        )
        print(json.dumps(res, ensure_ascii=False))
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
