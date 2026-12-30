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


def align_teacher_steps_to_student_tokens(
    *,
    student_tokens: list[str],
    teacher_steps: list[SparseTeacherTokenLogprobs],
) -> list[tuple[int, SparseTeacherTokenLogprobs]]:
    """Strictly align teacher top-K steps to student assistant token positions by text identity.

    Prevents silent KL corruption when teacher (8B 151k/248k vocab) and pruned student (32k vocab)
    segment a word into different numbers of subwords: misaligned spans fall back cleanly to
    high-stakes weighted CE while exact-matching token positions receive full KL distillation.
    """
    aligned: list[tuple[int, SparseTeacherTokenLogprobs]] = []
    s_idx = 0
    t_idx = 0
    while s_idx < len(student_tokens) and t_idx < len(teacher_steps):
        s_tok = student_tokens[s_idx]
        t_tok = teacher_steps[t_idx].token_text
        if s_tok == t_tok:
            aligned.append((s_idx, teacher_steps[t_idx]))
            s_idx += 1
            t_idx += 1
            continue
        # Resynchronize character cursors whenever subword granularity differs
        s_acc = s_tok
        t_acc = t_tok
        s_idx += 1
        t_idx += 1
        while s_acc != t_acc and (s_idx < len(student_tokens) or t_idx < len(teacher_steps)):
            if len(s_acc) <= len(t_acc) and s_idx < len(student_tokens):
                s_acc += student_tokens[s_idx]
                s_idx += 1
            elif t_idx < len(teacher_steps):
                t_acc += teacher_steps[t_idx].token_text
                t_idx += 1
            else:
                break
    return aligned


async def collect_teacher_topk_logits(
    *,
    sft_jsonl: Path,
    out_distill_jsonl: Path,
    teacher_base_url: str,
    teacher_model: str,
    api_key: str = "EMPTY",
    top_k: int = 16,
    max_samples: int = 0,
    concurrency: int = 8,
    transport: Any | None = None,
) -> int:
    """Collect real Top-K teacher logprobs from our 8B Organ-1 vLLM server over training rows."""
    import asyncio

    import httpx

    rows: list[dict[str, Any]] = []
    with sft_jsonl.open("r", encoding="utf-8") as fh:
        for raw_line in fh:
            line = raw_line.strip()
            if line:
                rows.append(json.loads(line))
    if max_samples > 0:
        rows = rows[:max_samples]

    sem = asyncio.Semaphore(max(1, concurrency))
    base = teacher_base_url.rstrip("/")
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    async def _fetch_one(
        client: httpx.AsyncClient, idx: int, row: dict[str, Any]
    ) -> DistillSampleRecord | None:
        msgs = row.get("messages") or []
        if len(msgs) < 2:
            return None
        asst_msg = next((m for m in reversed(msgs) if m.get("role") == "assistant"), None)
        if asst_msg is None or not isinstance(asst_msg.get("content"), str):
            return None
        asst_json = asst_msg["content"].strip()
        prompt_msgs = [m for m in msgs if m is not asst_msg]
        # Query vLLM OpenAI chat completions with prompt+forced-prefix or top_logprobs
        payload = {
            "model": teacher_model,
            "messages": prompt_msgs,
            "temperature": 0.0,
            "max_tokens": 1024,
            "logprobs": True,
            "top_logprobs": top_k,
            "chat_template_kwargs": {"enable_thinking": False},
        }
        async with sem:
            resp = await client.post("/chat/completions", headers=headers, json=payload)
            resp.raise_for_status()
            data = resp.json()

        choice = (data.get("choices") or [{}])[0]
        lp_items = ((choice.get("logprobs") or {}).get("content")) or []
        teacher_steps: list[SparseTeacherTokenLogprobs] = []
        for item in lp_items:
            tok_txt = str(item.get("token") or "")
            top_map = {
                str(cand.get("token") or ""): float(cand.get("logprob", -10.0))
                for cand in (item.get("top_logprobs") or [])
                if cand.get("token") is not None
            }
            if tok_txt and top_map:
                teacher_steps.append(
                    SparseTeacherTokenLogprobs(token_text=tok_txt, top_logprobs=top_map)
                )

        return DistillSampleRecord(
            sample_id=str(row.get("id") or f"distill_{idx:05d}"),
            task_name=str(row.get("target_task") or "extract_record"),
            messages=prompt_msgs,
            assistant_json=asst_json,
            teacher_model_id=teacher_model,
            teacher_top_logprobs=teacher_steps,
        )

    out_distill_jsonl.parent.mkdir(parents=True, exist_ok=True)
    written = 0
    async with httpx.AsyncClient(
        base_url=base,
        timeout=httpx.Timeout(120.0, connect=30.0),
        transport=transport,
    ) as client:
        results = await asyncio.gather(*[_fetch_one(client, i, r) for i, r in enumerate(rows)])
    with out_distill_jsonl.open("w", encoding="utf-8") as out_fh:
        for rec in results:
            if rec is not None:
                out_fh.write(rec.model_dump_json() + "\n")
                written += 1
    return written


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
    grad_accum_steps: int = 8,
    seed: int = 42,
) -> dict[str, Any]:
    """Run GPU PyTorch Top-K Logit Distillation with gradient accumulation, shuffle & alignment."""
    import random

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

    rng = random.Random(seed)
    optimizer = torch.optim.AdamW(model.parameters(), lr=learning_rate, weight_decay=0.01)
    micro_steps_total = max(1, int(len(records) * epochs))
    opt_steps_total = max(1, math.ceil(micro_steps_total / max(1, grad_accum_steps)))
    scheduler = get_cosine_schedule_with_warmup(
        optimizer,
        num_warmup_steps=max(1, int(opt_steps_total * 0.08)),
        num_training_steps=opt_steps_total,
    )

    micro_step = 0
    opt_step = 0
    loss_sum = 0.0
    aligned_kl_tokens = 0
    full_epochs = max(1, math.ceil(epochs))
    optimizer.zero_grad(set_to_none=True)

    for _epoch in range(full_epochs):
        epoch_records = list(records)
        rng.shuffle(epoch_records)
        for rec in epoch_records:
            if micro_step >= micro_steps_total:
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

            # Strictly text-aligned Sparse Top-K Teacher KL (never corrupts mismatched subwords)
            kl_terms: list[torch.Tensor] = []
            if rec.teacher_top_logprobs:
                asst_ids = enc["input_ids"][asst_start:]
                student_asst_tokens = [
                    tokenizer.decode([tid], skip_special_tokens=False) for tid in asst_ids
                ]
                aligned_pairs = align_teacher_steps_to_student_tokens(
                    student_tokens=student_asst_tokens,
                    teacher_steps=rec.teacher_top_logprobs,
                )
                student_log_probs = torch_f.log_softmax(shift_logits[0] / temperature, dim=-1)
                for rel_idx, teacher_step in aligned_pairs:
                    pos = asst_start - 1 + rel_idx
                    if pos < 0 or pos >= shift_labels.shape[1]:
                        continue
                    mapped_ids: list[int] = []
                    mapped_lp: list[float] = []
                    for tok_txt, lp in teacher_step.top_logprobs.items():
                        enc_ids = tokenizer.encode(tok_txt, add_special_tokens=False)
                        if len(enc_ids) == 1 and 0 <= enc_ids[0] < shift_logits.size(-1):
                            mapped_ids.append(enc_ids[0])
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
                    aligned_kl_tokens += 1

            if kl_terms:
                kl_loss = torch.stack(kl_terms).mean()
                loss = (1.0 - kl_alpha) * ce_loss + kl_alpha * kl_loss
            else:
                loss = ce_loss

            (loss / max(1, grad_accum_steps)).backward()
            loss_sum += float(loss.item())
            micro_step += 1

            if micro_step % max(1, grad_accum_steps) == 0 or micro_step == micro_steps_total:
                torch.nn.utils.clip_grad_norm_(model.parameters(), 1.0)
                optimizer.step()
                scheduler.step()
                optimizer.zero_grad(set_to_none=True)
                opt_step += 1

    output_dir.mkdir(parents=True, exist_ok=True)
    model.save_pretrained(str(output_dir), safe_serialization=True)
    tokenizer.save_pretrained(str(output_dir))
    summary = {
        "micro_steps": micro_step,
        "optimizer_steps": opt_step,
        "aligned_kl_tokens": aligned_kl_tokens,
        "mean_loss": round(loss_sum / max(1, micro_step), 5),
        "student_output_dir": str(output_dir),
    }
    (output_dir / "distill_summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return summary


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="8B-teacher -> 0.8B Ultra-Edge Top-K logit collector & distillation trainer."
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_col = sub.add_parser(
        "collect-teacher-logits", help="Export Top-K logits from 8B vLLM teacher"
    )
    p_col.add_argument("--sft-jsonl", type=Path, required=True)
    p_col.add_argument("--out-jsonl", type=Path, required=True)
    p_col.add_argument("--teacher-base-url", required=True)
    p_col.add_argument("--teacher-model", default="mw-extract-safety-lora")
    p_col.add_argument("--api-key", default="EMPTY")
    p_col.add_argument("--top-k", type=int, default=16)
    p_col.add_argument("--max-samples", type=int, default=0)
    p_col.add_argument("--concurrency", type=int, default=8)

    p_tr = sub.add_parser("train", help="Run aligned Top-K logit distillation training")
    p_tr.add_argument("--student-model-dir", type=Path, required=True)
    p_tr.add_argument("--distill-jsonl", type=Path, required=True)
    p_tr.add_argument("--output-dir", type=Path, required=True)
    p_tr.add_argument("--epochs", type=float, default=3.0)
    p_tr.add_argument("--lr", type=float, default=3.0e-5)
    p_tr.add_argument("--temperature", type=float, default=2.0)
    p_tr.add_argument("--kl-alpha", type=float, default=0.6)
    p_tr.add_argument("--grad-accum", type=int, default=8)

    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    import asyncio

    args = _parse_args(argv)
    if args.command == "collect-teacher-logits":
        n = asyncio.run(
            collect_teacher_topk_logits(
                sft_jsonl=args.sft_jsonl,
                out_distill_jsonl=args.out_jsonl,
                teacher_base_url=args.teacher_base_url,
                teacher_model=args.teacher_model,
                api_key=args.api_key,
                top_k=args.top_k,
                max_samples=args.max_samples,
                concurrency=args.concurrency,
            )
        )
        print(json.dumps({"collected_records": n, "out_jsonl": str(args.out_jsonl)}))
        return 0

    summary = train_pytorch_topk_distillation(
        student_model_dir=args.student_model_dir,
        distill_jsonl=args.distill_jsonl,
        output_dir=args.output_dir,
        epochs=args.epochs,
        learning_rate=args.lr,
        temperature=args.temperature,
        kl_alpha=args.kl_alpha,
        grad_accum_steps=args.grad_accum,
    )
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
