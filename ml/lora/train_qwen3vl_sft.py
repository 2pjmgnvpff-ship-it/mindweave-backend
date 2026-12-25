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
import logging
import sys
from typing import Any

logger = logging.getLogger(__name__)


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
        swiglu=False,
    )

    if require_logits:
        logger.info("[MindWeave Liger] Applied Qwen3-VL RMSNorm + M-RoPE (require_logits=True).")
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
        kept_hidden = hidden_states[:, slice_indices, :].contiguous()
        result = LigerForCausalLMLoss(
            hidden_states=kept_hidden,
            lm_head_weight=self.lm_head.weight,
            labels=labels,
            shift_labels=shift_labels,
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


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args:
        raise SystemExit("Usage: python -m ml.lora.train_qwen3vl_sft <sft_config.yaml>")
    install_llamafactory_qwen3vl_liger_hook()
    from llamafactory.cli import main as lf_cli_main

    sys.argv = ["llamafactory-cli", "train", *args]
    lf_cli_main()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
