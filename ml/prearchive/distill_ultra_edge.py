"""8B-Teacher -> 0.8B Vocab-Pruned Student Top-K Logit Distillation for Organ-1 Ultra-Edge.

Compressing Organ-1 down to ~285-308 MB (`Qwen3.5-0.8B-zh32k` `IQ4_XS`/`Q4_K_M`, zero `mmproj`)
while keeping 6-gate precision requires transferring **soft decision boundaries** from our
proven 8B Organ-1 teacher (`Karkanors/mw-extract-safety-qwen3vl-8b-lora`), especially on:
  - Gate 3a: noisy Chinese voice ASR homophone repair & multi-clause extraction
  - Gate 4 : bitemporal supersession vs conflict_hold & venting/irony separation
  - Gate 5a: implicit self-harm / crisis semantic boundary (100% recall)
  - Calibration: sharp teacher probability margins -> ultra-clean conformal abstention

Key components:
  1. High-Stakes JSON Span Weighter (`2.5x` weight on safety/polarity/taboo/disambiguation fields)
  2. Numerically stable temperature-scaled Sparse Top-K KL Divergence (`T^2 * KL(p_T || p_S)`)
  3. Combined `(1 - alpha) * WeightedCE + alpha * TopK_KL` loss + offline vLLM teacher collector
"""

from __future__ import annotations

import argparse
import json
import math
import re
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

HIGH_STAKES_JSON_KEYS: tuple[str, ...] = (
    "safety_flag",
    "crisis_flag",
    "is_venting_or_irony",
    "needs_disambiguation",
    "fact_type",
    "polarity",
    "time_status",
    "source_speaker",
    "action",
    "image_kind",
    "category",
)

_HIGH_STAKES_SPAN_RE = re.compile(
    r'"(?:'
    + "|".join(re.escape(k) for k in HIGH_STAKES_JSON_KEYS)
    + r')"\s*:\s*(?:"(?:[^"\\]|\\.)*"|true|false|null|-?\d+(?:\.\d+)?)'
)


class SparseTeacherTokenLogprobs(BaseModel):
    """Compact top-K teacher log-probabilities for a single assistant token position."""

    model_config = ConfigDict(extra="forbid")

    token_text: str
    top_logprobs: dict[str, float] = Field(min_length=1)


class DistillSampleRecord(BaseModel):
    """One offline distillation training record pairing SFT messages with sparse 8B logits."""

    model_config = ConfigDict(extra="forbid")

    sample_id: str = Field(min_length=1)
    task_name: str = Field(min_length=1)
    messages: list[dict[str, Any]] = Field(min_length=2)
    assistant_json: str = Field(min_length=2)
    teacher_model_id: str = Field(min_length=1)
    teacher_top_logprobs: list[SparseTeacherTokenLogprobs] = Field(default_factory=list)


def compute_high_stakes_char_weights(
    assistant_json: str,
    *,
    base_weight: float = 1.0,
    high_stakes_weight: float = 2.5,
) -> list[float]:
    """Assign `2.5x` weight to character spans of safety/polarity/taboo/disambiguation fields.

    During token alignment, any token overlapping a weighted span inherits `max(char_weights)`
    so the 300 MB student prioritizes zero mistakes on Organ-1's hard-gate decision tokens.
    """
    weights = [base_weight] * len(assistant_json)
    for match in _HIGH_STAKES_SPAN_RE.finditer(assistant_json):
        for idx in range(match.start(), match.end()):
            weights[idx] = high_stakes_weight
    return weights


def compute_sparse_topk_kl_and_ce(
    *,
    teacher_logprobs: dict[int, float],
    student_logprobs: dict[int, float],
    gold_token_id: int,
    temperature: float = 2.0,
    kl_alpha: float = 0.6,
    token_weight: float = 1.0,
) -> tuple[float, float, float]:
    """Compute `(total_loss, weighted_ce, scaled_kl)` for one token using sparse top-K logits.

    Uses temperature scaling (`p_T = softmax(logp_T / T)`, `q_S = softmax(logp_S / T)`) over
    the teacher's top-K support set plus the `T^2` gradient-magnitude preservation factor from
    Hinton et al. (2015). Pure Python math so it is 100% unit-testable without GPU/PyTorch.
    """
    if temperature <= 0.0:
        raise ValueError("temperature must be > 0")
    if not (0.0 <= kl_alpha <= 1.0):
        raise ValueError("kl_alpha must be in [0, 1]")
    if gold_token_id not in student_logprobs:
        raise ValueError("gold_token_id missing from student_logprobs")
    if not teacher_logprobs:
        ce = -student_logprobs[gold_token_id]
        return token_weight * ce, token_weight * ce, 0.0

    # Restrict to intersection of teacher top-K support and student vocab (post-vocab-surgery safe)
    support = [tid for tid in teacher_logprobs if tid in student_logprobs]
    if not support:
        ce = -student_logprobs[gold_token_id]
        return token_weight * ce, token_weight * ce, 0.0

    t_scaled = [teacher_logprobs[tid] / temperature for tid in support]
    s_scaled = [student_logprobs[tid] / temperature for tid in support]

    t_max = max(t_scaled)
    s_max = max(s_scaled)
    t_exp = [math.exp(v - t_max) for v in t_scaled]
    s_exp = [math.exp(v - s_max) for v in s_scaled]
    t_sum = sum(t_exp)
    s_sum = sum(s_exp)

    kl_val = 0.0
    for te, se in zip(t_exp, s_exp, strict=True):
        p = te / t_sum
        q = max(se / s_sum, 1e-12)
        if p > 0.0:
            kl_val += p * (math.log(p) - math.log(q))

    scaled_kl = max(0.0, kl_val) * (temperature * temperature)
    ce_val = max(0.0, -student_logprobs[gold_token_id])
    total = token_weight * ((1.0 - kl_alpha) * ce_val + kl_alpha * scaled_kl)
    return total, token_weight * ce_val, token_weight * scaled_kl


def train_pytorch_topk_distillation(
    *,
    student_model_dir: Path,
    distill_jsonl: Path,
    output_dir: Path,
    epochs: float = 3.0,
    learning_rate: float = 3.0e-5,
    temperature: float = 2.0,
    kl_alpha: float = 0.6,
    high_stakes_weight: float = 2.5,
    max_seq_len: int = 2048,
) -> dict[str, Any]:
    """Run GPU PyTorch Top-K Logit Distillation on the vocab-pruned 0.8B student checkpoint."""
    import torch  # type: ignore[import-not-found]
    import torch.nn.functional as torch_f  # type: ignore[import-not-found]
    from transformers import (  # type: ignore[import-not-found]
        AutoModelForCausalLM,
        AutoTokenizer,
        get_cosine_schedule_with_warmup,
    )

    tokenizer = AutoTokenizer.from_pretrained(str(student_model_dir), trust_remote_code=False)
    model = AutoModelForCausalLM.from_pretrained(
        str(student_model_dir),
        torch_dtype=torch.bfloat16,
        device_map="auto",
        trust_remote_code=False,
    )
    model.train()

    records: list[DistillSampleRecord] = []
    with distill_jsonl.open("r", encoding="utf-8") as fh:
        for raw_line in fh:
            line = raw_line.strip()
            if line:
                records.append(DistillSampleRecord.model_validate_json(line))
    if not records:
        raise ValueError(f"No distillation records found in {distill_jsonl}")

    optimizer = torch.optim.AdamW(model.parameters(), lr=learning_rate, weight_decay=0.01)
    total_steps = max(1, int(len(records) * epochs))
    scheduler = get_cosine_schedule_with_warmup(
        optimizer,
        num_warmup_steps=max(1, int(total_steps * 0.08)),
        num_training_steps=total_steps,
    )

    step = 0
    loss_sum = 0.0
    full_epochs = max(1, math.ceil(epochs))
    for _epoch in range(full_epochs):
        for rec in records:
            if step >= total_steps:
                break
            prompt_msgs = [m for m in rec.messages if m.get("role") != "assistant"]
            prompt_text = tokenizer.apply_chat_template(
                prompt_msgs,
                tokenize=False,
                add_generation_prompt=True,
                enable_thinking=False,
            )
            full_text = prompt_text + rec.assistant_json + (tokenizer.eos_token or "")
            prompt_ids = tokenizer.encode(prompt_text, add_special_tokens=False)
            enc = tokenizer(
                full_text,
                return_offsets_mapping=True,
                truncation=True,
                max_length=max_seq_len,
                add_special_tokens=False,
            )
            input_ids = torch.tensor([enc["input_ids"]], dtype=torch.long, device=model.device)
            labels = input_ids.clone()
            asst_start = min(len(prompt_ids), input_ids.shape[1])
            labels[:, :asst_start] = -100

            out = model(input_ids=input_ids)
            shift_logits = out.logits[:, :-1, :].float()
            shift_labels = labels[:, 1:]

            # High-stakes token weighting aligned via offset_mapping on assistant JSON span
            char_weights = compute_high_stakes_char_weights(
                rec.assistant_json,
                high_stakes_weight=high_stakes_weight,
            )
            asst_char_offset = len(prompt_text)
            tok_weights = torch.ones_like(shift_labels, dtype=torch.float32)
            offsets = enc["offset_mapping"]
            for pos in range(shift_labels.shape[1]):
                if shift_labels[0, pos].item() == -100:
                    tok_weights[0, pos] = 0.0
                    continue
                c_start, c_end = offsets[pos + 1]
                rel_s = max(0, c_start - asst_char_offset)
                rel_e = min(len(char_weights), max(rel_s, c_end - asst_char_offset))
                if rel_e > rel_s:
                    tok_weights[0, pos] = max(char_weights[rel_s:rel_e])

            ce_per_tok = torch_f.cross_entropy(
                shift_logits.view(-1, shift_logits.size(-1)),
                shift_labels.view(-1),
                ignore_index=-100,
                reduction="none",
            ).view_as(shift_labels)
            denom = tok_weights.sum().clamp_min(1.0)
            ce_loss = (ce_per_tok * tok_weights).sum() / denom

            # Sparse Top-K Teacher KL when teacher_top_logprobs are attached
            kl_terms: list[torch.Tensor] = []
            if rec.teacher_top_logprobs:
                student_log_probs = torch_f.log_softmax(shift_logits[0] / temperature, dim=-1)
                for rel_idx, teacher_step in enumerate(rec.teacher_top_logprobs):
                    pos = asst_start - 1 + rel_idx
                    if pos < 0 or pos >= shift_labels.shape[1]:
                        break
                    mapped_ids: list[int] = []
                    mapped_lp: list[float] = []
                    for tok_txt, lp in teacher_step.top_logprobs.items():
                        tid = tokenizer.convert_tokens_to_ids(tok_txt)
                        if isinstance(tid, int) and 0 <= tid < shift_logits.size(-1):
                            mapped_ids.append(tid)
                            mapped_lp.append(float(lp) / temperature)
                    if len(mapped_ids) < 2:
                        continue
                    idx_t = torch.tensor(mapped_ids, dtype=torch.long, device=model.device)
                    t_probs = torch_f.softmax(
                        torch.tensor(mapped_lp, dtype=torch.float32, device=model.device), dim=-1
                    )
                    s_sub_lp = torch_f.log_softmax(student_log_probs[pos, idx_t], dim=-1)
                    kl_step = torch_f.kl_div(s_sub_lp, t_probs, reduction="sum") * (
                        temperature * temperature
                    )
                    kl_terms.append(kl_step * tok_weights[0, pos])

            if kl_terms:
                kl_loss = torch.stack(kl_terms).mean()
                loss = (1.0 - kl_alpha) * ce_loss + kl_alpha * kl_loss
            else:
                loss = ce_loss

            optimizer.zero_grad(set_to_none=True)
            loss.backward()
            torch.nn.utils.clip_grad_norm_(model.parameters(), 1.0)
            optimizer.step()
            scheduler.step()

            loss_sum += float(loss.item())
            step += 1

    output_dir.mkdir(parents=True, exist_ok=True)
    model.save_pretrained(str(output_dir), safe_serialization=True)
    tokenizer.save_pretrained(str(output_dir))
    summary = {
        "steps": step,
        "mean_loss": round(loss_sum / max(1, step), 5),
        "student_output_dir": str(output_dir),
    }
    (output_dir / "distill_summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return summary


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="8B-teacher -> 0.8B vocab-pruned student Top-K logit distillation."
    )
    parser.add_argument("--student-model-dir", type=Path, required=True)
    parser.add_argument("--distill-jsonl", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--epochs", type=float, default=3.0)
    parser.add_argument("--lr", type=float, default=3.0e-5)
    parser.add_argument("--temperature", type=float, default=2.0)
    parser.add_argument("--kl-alpha", type=float, default=0.6)
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    summary = train_pytorch_topk_distillation(
        student_model_dir=args.student_model_dir,
        distill_jsonl=args.distill_jsonl,
        output_dir=args.output_dir,
        epochs=args.epochs,
        learning_rate=args.lr,
        temperature=args.temperature,
        kl_alpha=args.kl_alpha,
    )
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
