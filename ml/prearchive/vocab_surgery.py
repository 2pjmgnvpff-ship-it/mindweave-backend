"""Lossless Chinese+English+JSON BPE Vocabulary Surgery for Organ-1 Ultra-Edge (~300 MB).

In `Qwen/Qwen3.5-0.8B` (`vocab_size=248,320`, `hidden_size=1024`, tied embeddings), the
multilingual token embedding table alone contains **254.3M parameters (~33.8% of the LLM)**,
eating ~170–205 MB inside a 4-bit GGUF file mostly for unused Arabic/Cyrillic/Thai/Indic/rare
multilingual tokens.

This module performs mathematically valid, **100% UTF-8 lossless** vocabulary surgery:
  1. Keeps 100% of special/added control tokens (`<|im_start|>`, `<|im_end|>`, etc.).
  2. Keeps 100% of byte-level BPE base tokens (all 256 byte-encoded chars) so ANY unseen
     Unicode character still encodes/decodes losslessly with zero `<unk>` tokens.
  3. Keeps 100% of ASCII/JSON/punctuation/digit tokens + all tokens observed in MindWeave
     SFT corpora, prompts, holdout suites, and common CJK vocabulary up to `target_vocab_size`.
  4. Enforces **strict BPE merge closure**: whenever merge `(a, b) -> ab` is retained, both
     parents `a` and `b` are recursively kept so `tokenizer.json` remains 100% valid BPE.
  5. Slices `model.embed_tokens.weight` (and untied `lm_head.weight` if present), updates
     `config.json`, and verifies exact round-trip encode/decode identity on Chinese/JSON probes.
"""

from __future__ import annotations

import argparse
import json
import re
from collections import Counter
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

# Byte-level BPE (GPT-2 / Qwen2 / Qwen3 / Qwen3.5) maps all 256 raw bytes onto printable
# Unicode codepoints. Retaining all 256 single-byte tokens guarantees zero-`<unk>` UTF-8 fallback.
_CJK_OR_ASCII_RE = re.compile(
    r"^[\x00-\x7f\u3000-\u303f\u4e00-\u9fff\uff00-\uffef\u2014\u2018-\u201f\u2026·¥￥]+$"
)


def _gpt2_bytes_to_unicode_chars() -> set[str]:
    """Return the exact 256 single-character strings used by GPT-2/Qwen byte-level BPE."""
    bs = (
        list(range(ord("!"), ord("~") + 1))
        + list(range(ord("¡"), ord("¬") + 1))
        + list(range(ord("®"), ord("ÿ") + 1))
    )
    cs = list(bs)
    n = 0
    for b in range(256):
        if b not in bs:
            bs.append(b)
            cs.append(256 + n)
            n += 1
    return {chr(c) for c in cs}


BYTE_LEVEL_BASE_TOKENS: frozenset[str] = frozenset(_gpt2_bytes_to_unicode_chars())


class VocabSurgeryReport(BaseModel):
    """Exact accounting of removed embedding parameters and estimated GGUF MB savings."""

    model_config = ConfigDict(extra="forbid")

    original_vocab_size: int = Field(gt=0)
    pruned_vocab_size: int = Field(gt=0)
    hidden_size: int = Field(gt=0)
    tied_embeddings: bool = True
    kept_special_tokens: int = Field(ge=0)
    kept_byte_tokens: int = Field(ge=0)
    kept_merges: int = Field(ge=0)
    removed_params: int = Field(ge=0)
    estimated_gguf_q4km_savings_mb: float = Field(ge=0.0)
    estimated_gguf_iq4xs_savings_mb: float = Field(ge=0.0)


def estimate_vocab_surgery_savings(
    *,
    original_vocab_size: int,
    pruned_vocab_size: int,
    hidden_size: int,
    tied_embeddings: bool = True,
) -> tuple[int, float, float]:
    """Compute exact pruned parameter count and GGUF MB savings (`Q4_K_M` & `IQ4_XS`).

    Note: `llama.cpp` keeps `token_embd` at ~Q6_K/Q4_K (~0.70 B/param in Q4_K_M, ~0.62 B/param
    in IQ4_XS) to preserve token lookup fidelity; untied `lm_head` doubles the embedding rows.
    """
    if pruned_vocab_size > original_vocab_size:
        raise ValueError("pruned_vocab_size cannot exceed original_vocab_size")
    multiplier = 1 if tied_embeddings else 2
    removed_params = (original_vocab_size - pruned_vocab_size) * hidden_size * multiplier
    q4km_mb = round((removed_params * 0.70) / (1024 * 1024), 2)
    iq4xs_mb = round((removed_params * 0.62) / (1024 * 1024), 2)
    return removed_params, q4km_mb, iq4xs_mb


def _parse_merge_entry(entry: str | list[str]) -> tuple[str, str]:
    if isinstance(entry, list) and len(entry) == 2:
        return str(entry[0]), str(entry[1])
    if isinstance(entry, str):
        parts = entry.split(" ")
        if len(parts) == 2:
            return parts[0], parts[1]
    raise ValueError(f"Unsupported BPE merge entry: {entry!r}")


def _decode_bpe_token_bytes(token: str, unicode_to_byte: dict[str, int]) -> bytes | None:
    buf = bytearray()
    for ch in token:
        b = unicode_to_byte.get(ch)
        if b is None:
            return None
        buf.append(b)
    return bytes(buf)


def _is_zh_en_json_token(token: str, unicode_to_byte: dict[str, int]) -> bool:
    raw = _decode_bpe_token_bytes(token, unicode_to_byte)
    if raw is None:
        return False
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return False
    if not text:
        return False
    return bool(_CJK_OR_ASCII_RE.match(text))


def _build_unicode_to_byte() -> dict[str, int]:
    bs = (
        list(range(ord("!"), ord("~") + 1))
        + list(range(ord("¡"), ord("¬") + 1))
        + list(range(ord("®"), ord("ÿ") + 1))
    )
    cs = list(bs)
    n = 0
    for b in range(256):
        if b not in bs:
            bs.append(b)
            cs.append(256 + n)
            n += 1
    return {chr(c): b for b, c in zip(bs, cs, strict=True)}


def select_lossless_bpe_vocab(
    tokenizer_json: dict[str, Any],
    *,
    target_vocab_size: int = 32_768,
    observed_token_counts: Counter[str] | None = None,
    hidden_size: int = 1024,
    tied_embeddings: bool = True,
) -> tuple[dict[str, Any], list[int], VocabSurgeryReport]:
    """Prune a HuggingFace BPE `tokenizer.json` to `target_vocab_size` with merge closure.

    Returns `(pruned_tokenizer_json, kept_old_token_ids, report)` where `kept_old_token_ids`
    maps each new token ID `new_id` -> `old_id` for direct embedding-matrix slicing:
    `new_embed = old_embed[kept_old_token_ids]`.
    """
    model_obj = tokenizer_json.get("model")
    if not isinstance(model_obj, dict) or not isinstance(model_obj.get("vocab"), dict):
        raise ValueError("tokenizer_json.model.vocab must be a dict")

    orig_vocab: dict[str, int] = {str(k): int(v) for k, v in model_obj["vocab"].items()}
    orig_merges_raw: list[Any] = list(model_obj.get("merges") or [])
    added_tokens_raw: list[dict[str, Any]] = list(tokenizer_json.get("added_tokens") or [])

    # Build full old_id -> token lookup (including added_tokens that may sit beyond base vocab)
    all_old_ids: dict[str, int] = dict(orig_vocab)
    special_tokens: set[str] = set()
    for item in added_tokens_raw:
        content = str(item.get("content", ""))
        tid = int(item["id"])
        all_old_ids[content] = tid
        special_tokens.add(content)

    orig_vocab_size = max(all_old_ids.values(), default=-1) + 1
    if target_vocab_size >= orig_vocab_size:
        raise ValueError(
            f"target_vocab_size ({target_vocab_size}) must be < original ({orig_vocab_size})"
        )

    # Index merges: child_token -> first (left, right) merge that constructs it
    merge_parents: dict[str, tuple[str, str]] = {}
    parsed_merges: list[tuple[str, str, str, Any]] = []
    for raw_entry in orig_merges_raw:
        left, right = _parse_merge_entry(raw_entry)
        merged = left + right
        parsed_merges.append((left, right, merged, raw_entry))
        if merged not in merge_parents:
            merge_parents[merged] = (left, right)

    # 1. Mandatory core: ALL special/added tokens + ALL 256 byte-level base tokens
    kept_tokens: set[str] = set()
    for tok in special_tokens:
        if tok in all_old_ids:
            kept_tokens.add(tok)
    for tok in BYTE_LEVEL_BASE_TOKENS:
        if tok in orig_vocab:
            kept_tokens.add(tok)

    # Helper to add token + full recursive BPE parent closure
    def _closure_for(tok: str) -> set[str]:
        needed: set[str] = set()
        stack = [tok]
        while stack:
            cur = stack.pop()
            if cur in kept_tokens or cur in needed:
                continue
            if cur not in orig_vocab:
                continue
            needed.add(cur)
            parents = merge_parents.get(cur)
            if parents is not None:
                stack.append(parents[0])
                stack.append(parents[1])
        return needed

    # 2. Priority Tier A: tokens explicitly observed in MindWeave corpora/prompts (frequency desc)
    if observed_token_counts:
        for tok, _freq in observed_token_counts.most_common():
            if len(kept_tokens) >= target_vocab_size:
                break
            if tok in kept_tokens or tok not in orig_vocab:
                continue
            closure = _closure_for(tok)
            if len(kept_tokens) + len(closure) <= target_vocab_size:
                kept_tokens.update(closure)

    # 3. Priority Tier B: Zh + En + ASCII + JSON tokens in original BPE rank order (lower ID = higher freq)
    unicode_to_byte = _build_unicode_to_byte()
    sorted_base_tokens = sorted(orig_vocab.items(), key=lambda kv: kv[1])
    for tok, _old_id in sorted_base_tokens:
        if len(kept_tokens) >= target_vocab_size:
            break
        if tok in kept_tokens:
            continue
        if not _is_zh_en_json_token(tok, unicode_to_byte):
            continue
        closure = _closure_for(tok)
        if len(kept_tokens) + len(closure) <= target_vocab_size:
            kept_tokens.update(closure)

    # 4. Priority Tier C: fill remaining slots (if any) with lowest-rank general tokens (merge-closed)
    for tok, _old_id in sorted_base_tokens:
        if len(kept_tokens) >= target_vocab_size:
            break
        if tok in kept_tokens:
            continue
        closure = _closure_for(tok)
        if len(kept_tokens) + len(closure) <= target_vocab_size:
            kept_tokens.update(closure)

    # Deterministic new ID assignment: preserve relative old ID order for base vocab, then added tokens
    kept_base_sorted = sorted(
        (tok for tok in kept_tokens if tok in orig_vocab and tok not in special_tokens),
        key=lambda t: orig_vocab[t],
    )
    kept_special_sorted = sorted(
        (tok for tok in kept_tokens if tok in special_tokens),
        key=lambda t: all_old_ids[t],
    )

    new_vocab: dict[str, int] = {}
    kept_old_ids: list[int] = []
    old_to_new: dict[int, int] = {}

    for tok in kept_base_sorted:
        new_id = len(kept_old_ids)
        old_id = orig_vocab[tok]
        new_vocab[tok] = new_id
        kept_old_ids.append(old_id)
        old_to_new[old_id] = new_id

    new_added_tokens: list[dict[str, Any]] = []
    for item in sorted(added_tokens_raw, key=lambda x: int(x["id"])):
        content = str(item.get("content", ""))
        if content not in kept_special_sorted:
            continue
        old_id = int(item["id"])
        new_id = len(kept_old_ids)
        kept_old_ids.append(old_id)
        old_to_new[old_id] = new_id
        if content in orig_vocab:
            new_vocab[content] = new_id
        updated_item = dict(item)
        updated_item["id"] = new_id
        new_added_tokens.append(updated_item)

    # Filter merges preserving exact original priority order
    new_merges: list[Any] = []
    kept_vocab_keys = set(new_vocab)
    for left, right, merged, raw_entry in parsed_merges:
        if left in kept_vocab_keys and right in kept_vocab_keys and merged in kept_vocab_keys:
            new_merges.append(raw_entry)

    pruned_tok = json.loads(json.dumps(tokenizer_json))
    pruned_tok["model"]["vocab"] = new_vocab
    pruned_tok["model"]["merges"] = new_merges
    pruned_tok["added_tokens"] = new_added_tokens

    # Remap special token IDs in post_processor if present
    _remap_post_processor_ids(pruned_tok.get("post_processor"), old_to_new)

    pruned_vocab_size = len(kept_old_ids)
    removed_params, q4km_mb, iq4xs_mb = estimate_vocab_surgery_savings(
        original_vocab_size=orig_vocab_size,
        pruned_vocab_size=pruned_vocab_size,
        hidden_size=hidden_size,
        tied_embeddings=tied_embeddings,
    )
    report = VocabSurgeryReport(
        original_vocab_size=orig_vocab_size,
        pruned_vocab_size=pruned_vocab_size,
        hidden_size=hidden_size,
        tied_embeddings=tied_embeddings,
        kept_special_tokens=len(new_added_tokens),
        kept_byte_tokens=sum(1 for t in BYTE_LEVEL_BASE_TOKENS if t in new_vocab),
        kept_merges=len(new_merges),
        removed_params=removed_params,
        estimated_gguf_q4km_savings_mb=q4km_mb,
        estimated_gguf_iq4xs_savings_mb=iq4xs_mb,
    )
    return pruned_tok, kept_old_ids, report


def _remap_post_processor_ids(obj: Any, old_to_new: dict[int, int]) -> None:
    if isinstance(obj, dict):
        if "ids" in obj and isinstance(obj["ids"], list):
            obj["ids"] = [old_to_new.get(int(i), int(i)) for i in obj["ids"]]
        for val in obj.values():
            _remap_post_processor_ids(val, old_to_new)
    elif isinstance(obj, list):
        for item in obj:
            _remap_post_processor_ids(item, old_to_new)


def collect_corpus_token_counts(
    *,
    tokenizer_dir: Path,
    corpus_paths: list[Path],
) -> Counter[str]:
    """Tokenize MindWeave corpora with original HuggingFace tokenizer to rank domain tokens."""
    from transformers import AutoTokenizer  # type: ignore[import-not-found]

    tok = AutoTokenizer.from_pretrained(str(tokenizer_dir), trust_remote_code=False)
    counts: Counter[str] = Counter()
    for path in corpus_paths:
        if not path.is_file():
            continue
        text = path.read_text(encoding="utf-8")
        if path.suffix == ".jsonl":
            for raw_line in text.splitlines():
                line = raw_line.strip()
                if not line:
                    continue
                for piece in tok.tokenize(line):
                    counts[piece] += 1
        else:
            for piece in tok.tokenize(text):
                counts[piece] += 1
    return counts


def run_hf_model_vocab_surgery(
    *,
    source_model_dir: Path,
    output_dir: Path,
    target_vocab_size: int = 32_768,
    corpus_paths: list[Path] | None = None,
) -> VocabSurgeryReport:
    """Execute full HF checkpoint + tokenizer vocabulary surgery on GPU/CPU host."""
    import shutil

    import torch  # type: ignore[import-not-found]
    from transformers import (
        AutoConfig,
        AutoModelForCausalLM,
        AutoTokenizer,
    )

    tok_json_path = source_model_dir / "tokenizer.json"
    if not tok_json_path.is_file():
        raise FileNotFoundError(f"Expected HuggingFace fast tokenizer at {tok_json_path}")

    cfg = AutoConfig.from_pretrained(str(source_model_dir), trust_remote_code=False)
    text_cfg = getattr(cfg, "text_config", cfg)
    hidden_size = int(getattr(text_cfg, "hidden_size", 1024))
    tied_embeddings = bool(getattr(text_cfg, "tie_word_embeddings", True))

    observed = (
        collect_corpus_token_counts(tokenizer_dir=source_model_dir, corpus_paths=corpus_paths)
        if corpus_paths
        else None
    )
    raw_tok_json = json.loads(tok_json_path.read_text(encoding="utf-8"))
    pruned_tok_json, kept_old_ids, report = select_lossless_bpe_vocab(
        raw_tok_json,
        target_vocab_size=target_vocab_size,
        observed_token_counts=observed,
        hidden_size=hidden_size,
        tied_embeddings=tied_embeddings,
    )

    output_dir.mkdir(parents=True, exist_ok=True)
    # Copy tokenizer sidecars (chat_template, tokenizer_config, special_tokens_map)
    for sidecar in ("tokenizer_config.json", "special_tokens_map.json", "chat_template.jinja"):
        src_file = source_model_dir / sidecar
        if src_file.is_file():
            shutil.copy2(src_file, output_dir / sidecar)
    (output_dir / "tokenizer.json").write_text(
        json.dumps(pruned_tok_json, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    # Load model weights, slice embedding & lm_head rows cleanly via kept_old_ids, and save
    model = AutoModelForCausalLM.from_pretrained(
        str(source_model_dir),
        torch_dtype=torch.bfloat16,
        trust_remote_code=False,
    )
    index_tensor = torch.tensor(kept_old_ids, dtype=torch.long)
    with torch.no_grad():
        old_in = model.get_input_embeddings()
        new_in = torch.nn.Embedding(
            len(kept_old_ids),
            old_in.weight.shape[1],
            dtype=old_in.weight.dtype,
        )
        new_in.weight.copy_(old_in.weight.data[index_tensor])
        model.set_input_embeddings(new_in)

        if not tied_embeddings:
            old_out = model.get_output_embeddings()
            if old_out is not None:
                new_out = torch.nn.Linear(
                    old_out.weight.shape[1],
                    len(kept_old_ids),
                    bias=old_out.bias is not None,
                    dtype=old_out.weight.dtype,
                )
                new_out.weight.copy_(old_out.weight.data[index_tensor])
                if old_out.bias is not None and new_out.bias is not None:
                    new_out.bias.copy_(old_out.bias.data[index_tensor])
                model.set_output_embeddings(new_out)
        else:
            model.tie_weights()

    model.config.vocab_size = len(kept_old_ids)
    if hasattr(model.config, "text_config"):
        model.config.text_config.vocab_size = len(kept_old_ids)

    # Remap eos/bos/pad token IDs in config & generation_config
    pruned_tok = AutoTokenizer.from_pretrained(str(output_dir), trust_remote_code=False)
    for attr in ("bos_token_id", "eos_token_id", "pad_token_id"):
        tok_str = getattr(pruned_tok, attr.replace("_id", ""), None)
        if isinstance(tok_str, str):
            mapped = pruned_tok.convert_tokens_to_ids(tok_str)
            if isinstance(mapped, int) and mapped >= 0:
                setattr(model.config, attr, mapped)

    # Verify 100% lossless round-trip encoding on Chinese + English + JSON + unseen UTF-8!
    probes = [
        '{"safety_flag":"normal","crisis_flag":false,"persons":[{"mention":"满子"}]}',
        "满子对芒果过敏，昨天在安福路喝桂花拿铁，她说下周三去北京出差。",
        "Unseen UTF-8 byte fallback check: 한국어 / 日本語 / €100 / 🎉",
    ]
    for probe in probes:
        ids = pruned_tok.encode(probe, add_special_tokens=False)
        decoded = pruned_tok.decode(ids, skip_special_tokens=False)
        if decoded != probe:
            raise RuntimeError(f"Round-trip tokenizer mismatch: {probe!r} -> {decoded!r}")

    model.save_pretrained(str(output_dir), safe_serialization=True)
    (output_dir / "vocab_surgery_report.json").write_text(
        report.model_dump_json(indent=2) + "\n",
        encoding="utf-8",
    )
    return report


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Lossless Zh+En+JSON BPE vocabulary surgery for Organ-1 Ultra-Edge (~300 MB)."
    )
    parser.add_argument("--source-model-dir", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--target-vocab-size", type=int, default=32_768)
    parser.add_argument("--corpus", type=Path, action="append", default=[])
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    report = run_hf_model_vocab_surgery(
        source_model_dir=args.source_model_dir,
        output_dir=args.output_dir,
        target_vocab_size=args.target_vocab_size,
        corpus_paths=list(args.corpus),
    )
    print(report.model_dump_json(indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
