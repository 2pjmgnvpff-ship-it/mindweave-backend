"""LLaMA-Factory Qwen3-VL SFT launcher with Transformers 5.x-safe Liger fused loss.

LLaMA-Factory 0.9.5's ``llamafactory.model.model_utils.liger_kernel.apply_liger_kernel``
omits ``model_type == "qwen3_vl"``, causing ``enable_liger_kernel: true`` to silently
skip Liger and materialize ~35 GB of ``[B, T, 151936]`` fp32 logits per micro-batch.
Meanwhile, ``liger_kernel``'s stock ``qwen3_vl.lce_forward`` passes legacy 4.x kwargs
(``second_per_grid_ts``) removed from ``Qwen3VLModel.forward`` in Transformers 5.x.

This module bridges both cleanly:
1. Registers ``model_type == "qwen3_vl"`` in LLaMA-Factory's ``apply_liger_kernel`` hook.
2. Applies ``apply_liger_kernel_to_qwen3_vl(..., fused_linear_cross_entropy=False)`` for
   Triton ``LigerRMSNorm`` and 3D multimodal ``liger_rotary_pos_emb``.
3. Wraps ``Qwen3VLForConditionalGeneration.forward`` preserving Transformers 5.x's exact
   ``self.model(...)`` signature while routing ``self.training and labels is not None``
   through ``LigerForCausalLMLoss`` so ``[B, T, V]`` logits are never materialized.
"""

from __future__ import annotations

import functools
import importlib
import logging
import sys
from typing import Any, Literal

logger = logging.getLogger(__name__)


def _detect_cuda_device_capability() -> tuple[int, int] | None:
    """Probe CUDA compute capability ``(major, minor)`` on device 0, or ``None`` if unavailable."""
    try:
        torch_mod = importlib.import_module("torch")
        cuda_mod = getattr(torch_mod, "cuda", None)
        if cuda_mod is not None and bool(cuda_mod.is_available()):
            major, minor = cuda_mod.get_device_capability(0)
            return (int(major), int(minor))
    except Exception:
        return None
    return None


def _is_flash_attn_importable() -> bool:
    """Return ``True`` only if ``flash_attn`` imports cleanly without ABI/symbol errors."""
    try:
        mod = importlib.import_module("flash_attn")
        return mod is not None
    except Exception:
        return False


def resolve_optimal_attn_implementation(
    device_cap: tuple[int, int] | None = None,
    flash_attn_available: bool | None = None,
) -> Literal["fa2", "sdpa"]:
    """Select ``'fa2'`` on Ampere/Hopper when ``flash_attn`` is usable, else CuDNN ``'sdpa'``.

    Colab G4 (RTX PRO 6000 Blackwell, ``sm_120`` ``(12, 0)``) and hosts without compatible
    ``flash_attn`` route to PyTorch 2.7+ hardware-accelerated ``'sdpa'``, while A100/L4/H100
    (``sm_80``..``sm_90``) with importable ``flash_attn`` route to ``'fa2'``.
    """
    cap = _detect_cuda_device_capability() if device_cap is None else device_cap
    if cap is None:
        return "sdpa"
    fa_ok = (
        _is_flash_attn_importable() if flash_attn_available is None else bool(flash_attn_available)
    )
    if not fa_ok:
        return "sdpa"
    major, _minor = cap
    if major in (8, 9):
        return "fa2"
    return "sdpa"


def patch_qwen3vl_for_liger(*, require_logits: bool = False) -> bool:
    """Apply Liger M-RoPE, RMSNorm, and Transformers 5.x-safe fused linear CE to Qwen3-VL."""
    try:
        from liger_kernel.transformers import apply_liger_kernel_to_qwen3_vl
        from liger_kernel.transformers.model.loss_utils import (
            LigerForCausalLMLoss,
            unpack_cross_entropy_result,
        )
        from transformers.models.qwen3_vl import modeling_qwen3_vl
    except ImportError as exc:
        logger.warning("Liger Qwen3-VL patch skipped (missing dependency): %s", exc)
        return False

    apply_liger_kernel_to_qwen3_vl(
        rope=True,
        cross_entropy=require_logits,
        fused_linear_cross_entropy=False,
        rms_norm=True,
        swiglu=True,
    )

    if require_logits:
        logger.info(
            "[MindWeave Liger] Applied Qwen3-VL RMSNorm + SwiGLU + M-RoPE (require_logits=True)."
        )
        return True

    model_cls = modeling_qwen3_vl.Qwen3VLForConditionalGeneration
    output_cls = modeling_qwen3_vl.Qwen3VLCausalLMOutputWithPast
    if getattr(model_cls.forward, "_mw_liger_lce_patched", False):
        return True

    orig_forward = model_cls.forward

    @functools.wraps(orig_forward)
    def _mw_liger_qwen3vl_forward(
        self: Any,
        input_ids: Any = None,
        attention_mask: Any = None,
        position_ids: Any = None,
        past_key_values: Any = None,
        inputs_embeds: Any = None,
        labels: Any = None,
        pixel_values: Any = None,
        pixel_values_videos: Any = None,
        image_grid_thw: Any = None,
        video_grid_thw: Any = None,
        mm_token_type_ids: Any = None,
        logits_to_keep: Any = 0,
        **kwargs: Any,
    ) -> Any:
        if not (self.training and labels is not None):
            return orig_forward(
                self,
                input_ids=input_ids,
                attention_mask=attention_mask,
                position_ids=position_ids,
                past_key_values=past_key_values,
                inputs_embeds=inputs_embeds,
                labels=labels,
                pixel_values=pixel_values,
                pixel_values_videos=pixel_values_videos,
                image_grid_thw=image_grid_thw,
                video_grid_thw=video_grid_thw,
                mm_token_type_ids=mm_token_type_ids,
                logits_to_keep=logits_to_keep,
                **kwargs,
            )

        shift_labels = kwargs.pop("shift_labels", None)
        num_items_in_batch = kwargs.pop("num_items_in_batch", None)
        outputs = self.model(
            input_ids=input_ids,
            pixel_values=pixel_values,
            pixel_values_videos=pixel_values_videos,
            image_grid_thw=image_grid_thw,
            video_grid_thw=video_grid_thw,
            position_ids=position_ids,
            attention_mask=attention_mask,
            past_key_values=past_key_values,
            inputs_embeds=inputs_embeds,
            mm_token_type_ids=mm_token_type_ids,
            **kwargs,
        )
        hidden_states = outputs[0]
        slice_indices = (
            slice(-logits_to_keep, None) if isinstance(logits_to_keep, int) else logits_to_keep
        )
        kept_hidden = hidden_states[:, slice_indices, :]
        lce_hidden = kept_hidden
        lce_labels = labels
        lce_shift_labels = shift_labels
        if (
            shift_labels is None
            and hasattr(labels, "ne")
            and int(getattr(labels, "ndim", 0)) >= 2
            and int(labels.shape[-1]) > 1
        ):
            cand_shift_labels = labels[..., 1:]
            valid_mask = cand_shift_labels.ne(-100)
            if bool(valid_mask.any()):
                lce_hidden = kept_hidden[..., :-1, :][valid_mask].unsqueeze(0).contiguous()
                lce_labels = None
                lce_shift_labels = cand_shift_labels[valid_mask].unsqueeze(0).contiguous()
            else:
                lce_hidden = kept_hidden.contiguous()
        else:
            lce_hidden = kept_hidden.contiguous()

        result = LigerForCausalLMLoss(
            hidden_states=lce_hidden,
            lm_head_weight=self.lm_head.weight,
            labels=lce_labels,
            shift_labels=lce_shift_labels,
            num_items_in_batch=num_items_in_batch,
            hidden_size=self.config.text_config.hidden_size,
            **kwargs,
        )
        loss, _, _, _ = unpack_cross_entropy_result(result)
        return output_cls(
            loss=loss,
            logits=None,
            past_key_values=outputs.past_key_values,
            hidden_states=outputs.hidden_states,
            attentions=outputs.attentions,
            rope_deltas=outputs.rope_deltas,
        )

    _mw_liger_qwen3vl_forward._mw_liger_lce_patched = True  # type: ignore[attr-defined]
    model_cls.forward = _mw_liger_qwen3vl_forward
    logger.info(
        "[MindWeave Liger] Applied Qwen3-VL fused linear cross-entropy, RMSNorm & 3D M-RoPE."
    )
    return True


def install_llamafactory_qwen3vl_liger_hook() -> bool:
    """Register ``model_type == 'qwen3_vl'`` inside LLaMA-Factory's Liger dispatcher."""
    try:
        from llamafactory.model import loader as lf_loader
        from llamafactory.model.model_utils import liger_kernel as lf_lk
    except ImportError:
        return False

    if getattr(lf_lk.apply_liger_kernel, "_mw_qwen3vl_hooked", False):
        return True

    orig_apply = lf_lk.apply_liger_kernel

    def _wrapped_apply_liger_kernel(
        config: Any,
        model_args: Any,
        is_trainable: bool,
        require_logits: bool,
    ) -> None:
        if (
            is_trainable
            and bool(getattr(model_args, "enable_liger_kernel", False))
            and getattr(config, "model_type", None) == "qwen3_vl"
        ):
            if patch_qwen3vl_for_liger(require_logits=require_logits):
                print(
                    "[MindWeave Liger] Enabled Qwen3-VL fused linear cross-entropy + RMSNorm + RoPE.",
                    flush=True,
                )
                return
        orig_apply(config, model_args, is_trainable, require_logits)

    _wrapped_apply_liger_kernel._mw_qwen3vl_hooked = True  # type: ignore[attr-defined]
    lf_lk.apply_liger_kernel = _wrapped_apply_liger_kernel
    if hasattr(lf_loader, "apply_liger_kernel"):
        lf_loader.apply_liger_kernel = _wrapped_apply_liger_kernel
    return True


def _safetensors_interpolate_numpy(
    warm_st: Any,
    trained_st: Any,
    out_st: Any,
    alpha: float,
) -> int:
    """Pure-NumPy safetensors v1 reader/writer supporting F32, F16, and BF16 for CPU testing."""
    import json
    import struct
    from pathlib import Path

    import numpy as np

    def _read_st(path: Path) -> tuple[dict[str, Any], bytes]:
        raw = path.read_bytes()
        (hdr_len,) = struct.unpack("<Q", raw[:8])
        hdr = json.loads(raw[8 : 8 + hdr_len].decode("utf-8"))
        return hdr, raw[8 + hdr_len :]

    w_hdr, w_buf = _read_st(Path(warm_st))
    t_hdr, t_buf = _read_st(Path(trained_st))
    meta = t_hdr.get("__metadata__")
    keys = [k for k in t_hdr if k != "__metadata__"]
    if set(keys) != {k for k in w_hdr if k != "__metadata__"}:
        raise ValueError("Adapter tensor key mismatch between warm-start and trained checkpoints")

    out_hdr: dict[str, Any] = {}
    if meta is not None:
        out_hdr["__metadata__"] = meta
    chunks: list[bytes] = []
    offset = 0
    w_weight = 1.0 - alpha

    for key in keys:
        t_info = t_hdr[key]
        w_info = w_hdr[key]
        dt_name = str(t_info["dtype"])
        t_s, t_e = int(t_info["data_offsets"][0]), int(t_info["data_offsets"][1])
        w_s, w_e = int(w_info["data_offsets"][0]), int(w_info["data_offsets"][1])
        t_bytes = t_buf[t_s:t_e]
        w_bytes = w_buf[w_s:w_e]

        if dt_name == "BF16":
            t_u16 = np.frombuffer(t_bytes, dtype="<u2")
            w_u16 = np.frombuffer(w_bytes, dtype="<u2")
            t_f32 = (t_u16.astype(np.uint32) << 16).view(np.float32)
            w_f32 = (w_u16.astype(np.uint32) << 16).view(np.float32)
            blended = (w_weight * w_f32 + alpha * t_f32).astype(np.float32)
            u32 = blended.view(np.uint32)
            rounding = np.uint32(0x7FFF) + ((u32 >> np.uint32(16)) & np.uint32(1))
            out_bytes = ((u32 + rounding) >> np.uint32(16)).astype("<u2").tobytes()
        elif dt_name == "F16":
            t_f32 = np.frombuffer(t_bytes, dtype="<f2").astype(np.float32)
            w_f32 = np.frombuffer(w_bytes, dtype="<f2").astype(np.float32)
            out_bytes = (w_weight * w_f32 + alpha * t_f32).astype("<f2").tobytes()
        elif dt_name == "F32":
            t_f32 = np.frombuffer(t_bytes, dtype="<f4")
            w_f32 = np.frombuffer(w_bytes, dtype="<f4")
            out_bytes = (w_weight * w_f32 + alpha * t_f32).astype("<f4").tobytes()
        else:
            out_bytes = t_bytes

        end_off = offset + len(out_bytes)
        out_hdr[key] = {
            "dtype": dt_name,
            "shape": list(t_info["shape"]),
            "data_offsets": [offset, end_off],
        }
        chunks.append(out_bytes)
        offset = end_off

    hdr_bytes = json.dumps(out_hdr, separators=(",", ":")).encode("utf-8")
    pad = (8 - (len(hdr_bytes) % 8)) % 8
    hdr_bytes += b" " * pad
    out_p = Path(out_st)
    out_p.parent.mkdir(parents=True, exist_ok=True)
    with out_p.open("wb") as fh:
        fh.write(struct.pack("<Q", len(hdr_bytes)))
        fh.write(hdr_bytes)
        for ch in chunks:
            fh.write(ch)
    return len(keys)


def interpolate_lora_adapters_wise_ft(
    warm_adapter_dir: Any,
    trained_adapter_dir: Any,
    out_adapter_dir: Any,
    alpha: float,
) -> int:
    """Compute WiSE-FT linear adapter interpolation ``(1 - alpha) * W_warm + alpha * W_trained``.

    Copies non-checkpoint adapter metadata from ``trained_adapter_dir`` into ``out_adapter_dir``
    and blends ``adapter_model.safetensors`` in fp32 before casting back to each tensor's dtype.
    """
    import shutil
    from pathlib import Path

    if not (0.0 <= alpha <= 1.0):
        raise ValueError(f"WiSE-FT alpha must satisfy 0.0 <= alpha <= 1.0, got {alpha}")

    warm_dir = Path(warm_adapter_dir).resolve()
    trained_dir = Path(trained_adapter_dir).resolve()
    out_dir = Path(out_adapter_dir).resolve()
    warm_st = warm_dir / "adapter_model.safetensors"
    trained_st = trained_dir / "adapter_model.safetensors"
    if not warm_st.is_file():
        raise FileNotFoundError(f"Missing warm adapter weights: {warm_st}")
    if not trained_st.is_file():
        raise FileNotFoundError(f"Missing trained adapter weights: {trained_st}")

    if out_dir != trained_dir:
        out_dir.mkdir(parents=True, exist_ok=True)
        for item in trained_dir.iterdir():
            if item.name.startswith("checkpoint-") or item.name == "adapter_model.safetensors":
                continue
            dst_item = out_dir / item.name
            if item.is_dir():
                shutil.rmtree(dst_item, ignore_errors=True)
                shutil.copytree(item, dst_item)
            elif item.is_file():
                shutil.copy2(item, dst_item)

    tmp_out = out_dir / "adapter_model.safetensors.wise_tmp"
    final_out = out_dir / "adapter_model.safetensors"

    try:
        import torch
        from safetensors.torch import load_file, save_file

        w_sd = load_file(str(warm_st), device="cpu")
        t_sd = load_file(str(trained_st), device="cpu")
        if set(w_sd.keys()) != set(t_sd.keys()):
            raise ValueError("Adapter tensor key mismatch between warm-start and trained adapters")
        blended_sd = {}
        w_weight = 1.0 - alpha
        for k, t_val in t_sd.items():
            w_val = w_sd[k]
            if t_val.is_floating_point():
                mixed = w_weight * w_val.to(torch.float32) + alpha * t_val.to(torch.float32)
                blended_sd[k] = mixed.to(t_val.dtype).contiguous()
            else:
                blended_sd[k] = t_val.contiguous()
        save_file(blended_sd, str(tmp_out))
        n_tensors = len(blended_sd)
    except ImportError:
        n_tensors = _safetensors_interpolate_numpy(warm_st, trained_st, tmp_out, alpha)

    tmp_out.replace(final_out)
    return n_tensors


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args:
        raise SystemExit("Usage: python -m ml.lora.train_qwen3vl_sft <sft_config.yaml>")

    if args[0] == "--wise-ft":
        if len(args) != 5:
            raise SystemExit(
                "Usage: python -m ml.lora.train_qwen3vl_sft --wise-ft <warm_dir> <trained_dir> <out_dir> <alpha>"
            )
        warm_d, trained_d, out_d, alpha_s = args[1], args[2], args[3], args[4]
        alpha_v = float(alpha_s)
        n_t = interpolate_lora_adapters_wise_ft(warm_d, trained_d, out_d, alpha_v)
        print(
            f"[MindWeave WiSE-FT] Interpolated {n_t} tensors with alpha={alpha_v:.3f} -> {out_d}",
            flush=True,
        )
        return 0

    attn_impl = resolve_optimal_attn_implementation()
    if args[0].endswith((".yaml", ".yml", ".json")):
        if not any(arg.startswith("flash_attn=") for arg in args[1:]):
            args.append(f"flash_attn={attn_impl}")
    elif "--flash_attn" not in args and not any(arg.startswith("--flash_attn=") for arg in args):
        args.extend(["--flash_attn", attn_impl])

    logger.info("[MindWeave SFT] Resolved hardware-optimal flash_attn=%s.", attn_impl)
    install_llamafactory_qwen3vl_liger_hook()
    from llamafactory.cli import main as lf_cli_main

    sys.argv = ["llamafactory-cli", "train", *args]
    lf_cli_main()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
