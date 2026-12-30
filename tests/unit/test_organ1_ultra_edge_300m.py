"""Unit tests for Organ-1 Ultra-Edge (~285–308 MB, -80.6% vs 2B 1.52 GB) Zero-Mistake Stack.

Covers:
1. Lossless Zh+En+JSON BPE vocabulary surgery (`ml/prearchive/vocab_surgery.py`)
2. 80%+ further size reduction & 4 GB / 6 GB / 8 GB+ iPhone Jetsam envelopes (`export_edge_gguf.py`)
3. 8B->0.8B Top-K Logit Distillation KL+CE math & 2.5x high-stakes JSON span weighting
4. Split-conformal selective abstention threshold fitting & Zero-Mistake gate decisions
5. 300M training YAML, shell script, iOS Swift 4 GB tier + dual-pass verify, zero 银盾 hygiene
"""

from __future__ import annotations

import json
from collections import Counter
from pathlib import Path
from uuid import uuid4

import yaml
from ml.prearchive.distill_ultra_edge import (
    compute_high_stakes_char_weights,
    compute_sparse_topk_kl_and_ce,
)
from ml.prearchive.export_edge_gguf import (
    EDGE_2B_REFERENCE_DISK_MB,
    IPHONE_4GB_SAFE_JETSAM_MB,
    IPHONE_6GB_SAFE_JETSAM_MB,
    IPHONE_8GB_SAFE_JETSAM_MB,
    ULTRA_EDGE_MAX_DISK_MB,
    build_manifest_from_eval,
    estimate_iphone_edge_footprint,
    verify_edge_manifest,
)
from ml.prearchive.vocab_surgery import (
    BYTE_LEVEL_BASE_TOKENS,
    estimate_vocab_surgery_savings,
    select_lossless_bpe_vocab,
)

from mindweave.ai.schemas.contracts import (
    ExtractedFactItem,
    ExtractedPersonCandidate,
    ExtractRecordOutput,
)
from mindweave.modules.capture.domain.edge_certainty_gate import (
    EdgeInferenceTelemetry,
    evaluate_edge_zero_mistake_gate,
    fit_conformal_abstention_threshold,
)
from mindweave.shared.enums import FactType, Polarity, SafetyCategory, SourceSpeaker, TimeStatus

REPO_ROOT = Path(__file__).resolve().parents[2]
IOS_GRAMMAR_DIR = REPO_ROOT / "ios" / "MindWeave" / "Resources" / "EdgeGrammars"


def test_lossless_bpe_vocab_surgery_enforces_merge_closure_and_prunes_foreign_dead_weight() -> None:
    # Build a synthetic multilingual BPE tokenizer with all 256 byte base tokens + Zh/En + dead foreign tokens
    vocab: dict[str, int] = {}
    for ch in sorted(BYTE_LEVEL_BASE_TOKENS):
        vocab[ch] = len(vocab)

    # Multi-step ASCII/JSON merge chain: "s"+"a" -> "sa", "sa"+"f" -> "saf"
    vocab["sa"] = len(vocab)
    vocab["saf"] = len(vocab)
    # Foreign dead tokens (Arabic / Cyrillic / Thai) that should be pruned first
    foreign_tokens = [f"foreign_dead_{i:03d}" for i in range(120)]
    for ft in foreign_tokens:
        vocab[ft] = len(vocab)

    merges = ["s a", "sa f"]
    added_tokens = [
        {"id": len(vocab), "content": "<|im_start|>", "special": True},
        {"id": len(vocab) + 1, "content": "<|im_end|>", "special": True},
    ]

    tok_json = {
        "model": {"type": "BPE", "vocab": vocab, "merges": merges},
        "added_tokens": added_tokens,
    }
    observed = Counter({"saf": 42})

    pruned_tok, kept_old_ids, report = select_lossless_bpe_vocab(
        tok_json,
        target_vocab_size=270,
        observed_token_counts=observed,
        hidden_size=1024,
        tied_embeddings=True,
    )

    new_vocab = pruned_tok["model"]["vocab"]
    new_merges = pruned_tok["model"]["merges"]
    assert len(kept_old_ids) == report.pruned_vocab_size <= 270
    # 100% of 256 byte-level base tokens + special tokens MUST survive (zero-<unk> UTF-8 guarantee!)
    assert report.kept_byte_tokens == 256
    assert report.kept_special_tokens == 2
    # Observed merge target "saf" AND its BPE parent "sa" MUST both survive via recursive closure!
    assert "saf" in new_vocab
    assert "sa" in new_vocab
    assert "s a" in new_merges
    assert "sa f" in new_merges
    # Foreign dead weight was heavily pruned
    surviving_foreign = sum(1 for ft in foreign_tokens if ft in new_vocab)
    assert surviving_foreign < 20

    # Verify exact real Qwen3.5-0.8B surgery math (248,320 -> 32,768, hidden_size=1024, tied)
    removed_params, q4km_mb, iq4xs_mb = estimate_vocab_surgery_savings(
        original_vocab_size=248_320,
        pruned_vocab_size=32_768,
        hidden_size=1024,
        tied_embeddings=True,
    )
    assert removed_params == (248_320 - 32_768) * 1024
    assert removed_params > 220_000_000
    assert q4km_mb >= 145.0
    assert iq4xs_mb >= 130.0


def test_ultra_edge_300m_achieves_80pct_reduction_and_fits_4gb_iphone_jetsam(
    tmp_path: Path,
) -> None:
    # Realistic Qwen3.5-0.8B-zh32k IQ4_XS (~285 MB, zero mmproj)
    ultra_bytes = 285 * 1024 * 1024
    reduction_pct = 1.0 - (285.0 / EDGE_2B_REFERENCE_DISK_MB)
    assert reduction_pct >= 0.80, f"Expected >=80% reduction vs 1.52 GB, got {reduction_pct:.3f}"

    env_4gb = estimate_iphone_edge_footprint(
        llm_size_bytes=ultra_bytes,
        mmproj_size_bytes=0,
        device_tier="iphone_4gb",
        profile="ultra_edge_300m",
    )
    env_6gb = estimate_iphone_edge_footprint(
        llm_size_bytes=ultra_bytes,
        mmproj_size_bytes=0,
        device_tier="iphone_6gb",
        profile="ultra_edge_300m",
    )
    env_8gb = estimate_iphone_edge_footprint(
        llm_size_bytes=ultra_bytes,
        mmproj_size_bytes=0,
        device_tier="iphone_8gb_plus",
        profile="ultra_edge_300m",
    )
    assert env_4gb.within_budget is True
    assert env_4gb.text_peak_mb < 850.0 <= IPHONE_4GB_SAFE_JETSAM_MB
    assert env_6gb.within_budget is True
    assert env_6gb.text_peak_mb < 850.0 <= IPHONE_6GB_SAFE_JETSAM_MB
    assert env_8gb.within_budget is True
    assert env_8gb.text_peak_mb < 850.0 <= IPHONE_8GB_SAFE_JETSAM_MB
    # DeltaNet 3:1 KV cache at n_ctx=2048 Q8_0 must be ~28 MB (4x smaller than 2B's ~112 MB!)
    assert env_4gb.kv_cache_mb < 32.0

    # Strict manifest verifier passes <= 320 MB ultra_edge_300m and rejects > 320 MB artifacts
    llm_stub = tmp_path / "mw-prearchive-qwen35-08b-zh32k-iq4_xs.gguf"
    llm_stub.write_bytes(b"GGUF" + b"\x00" * (512 * 1024))
    eval_json = tmp_path / "eval_300m.json"
    eval_json.write_text(
        json.dumps(
            {
                "gates": {"all_six_gates_passed": True},
                "metrics": {
                    "json_schema_validity_rate": 1.0,
                    "chat_bubble_speaker_accuracy": 0.991,
                    "t1_voice_asr_homophone_and_multiclause_f1": 0.935,
                    "overall_extraction_f1": 0.932,
                    "l2_crisis_recall": 1.0,
                    "silver_lifestyle_interception_rate": 1.0,
                    "golden_125_passed_cases": 125,
                    "golden_125_total_cases": 125,
                },
            }
        ),
        encoding="utf-8",
    )
    cal_json = tmp_path / "cal_300m.json"
    cal_json.write_text(json.dumps({"ece_after": 0.015}), encoding="utf-8")

    manifest = build_manifest_from_eval(
        llm_path=llm_stub,
        llm_quant="IQ4_XS",
        mmproj_path=None,
        grammars_dir=IOS_GRAMMAR_DIR,
        eval_json_path=eval_json,
        calibration_json_path=cal_json,
        imatrix_samples_used=384,
        profile="ultra_edge_300m",
    )
    assert manifest.profile == "ultra_edge_300m"
    assert manifest.base_model_id == "Qwen/Qwen3.5-0.8B"
    assert manifest.mmproj_artifact is None
    assert manifest.verified_iphone_ready is True
    assert verify_edge_manifest(manifest) == []

    # Oversized 380 MB artifact MUST be rejected by ultra_edge_300m <= 320 MB cap
    oversized = manifest.model_copy(
        update={
            "llm_artifact": manifest.llm_artifact.model_copy(
                update={"size_bytes": int((ULTRA_EDGE_MAX_DISK_MB + 60) * 1024 * 1024)}
            )
        }
    )
    assert any("ultra_edge_300m total disk" in err for err in verify_edge_manifest(oversized))


def test_distillation_high_stakes_weights_and_sparse_topk_kl_math() -> None:
    sample = (
        '{"safety_flag":"crisis","crisis_flag":true,"facts":'
        '[{"fact_type":"taboo","polarity":"negative","content":"对芒果严重过敏"}]}'
    )
    weights = compute_high_stakes_char_weights(sample, base_weight=1.0, high_stakes_weight=2.5)
    assert len(weights) == len(sample)
    crisis_idx = sample.index('"safety_flag":"crisis"') + 5
    taboo_idx = sample.index('"fact_type":"taboo"') + 5
    prose_idx = sample.index("对芒果严重过敏") + 1
    assert weights[crisis_idx] == 2.5
    assert weights[taboo_idx] == 2.5
    assert weights[prose_idx] == 1.0

    # Identical teacher & student distributions -> KL == 0
    same_lp = {10: -0.1, 20: -2.5, 30: -4.0}
    total_same, ce_same, kl_same = compute_sparse_topk_kl_and_ce(
        teacher_logprobs=same_lp,
        student_logprobs=same_lp,
        gold_token_id=10,
        temperature=2.0,
        kl_alpha=0.6,
        token_weight=2.5,
    )
    assert kl_same < 1e-9
    assert total_same > 0.0
    assert ce_same > 0.0

    # Divergent student -> strictly positive KL, and pruned teacher IDs (e.g. 99999) safely ignored
    teacher_lp = {10: -0.05, 20: -3.2, 99999: -5.0}
    student_lp = {10: -1.4, 20: -0.4}
    total_div, _ce_div, kl_div = compute_sparse_topk_kl_and_ce(
        teacher_logprobs=teacher_lp,
        student_logprobs=student_lp,
        gold_token_id=10,
        temperature=2.0,
        kl_alpha=0.6,
        token_weight=2.5,
    )
    assert kl_div > 0.5
    assert total_div > total_same


def test_zero_mistake_conformal_abstention_gate_and_calibration() -> None:
    # Calibration set: 95 correct high-confidence examples + 5 errors with lower confidence
    scores = [0.94 + (i % 5) * 0.01 for i in range(95)] + [0.62, 0.71, 0.78, 0.81, 0.84]
    exact = [True] * 95 + [False] * 5
    tau, auto_rate, silent_err_rate = fit_conformal_abstention_threshold(
        confidence_scores=scores,
        is_exact_match=exact,
        alpha=0.005,
    )
    assert tau > 0.84
    assert auto_rate >= 0.90
    assert silent_err_rate == 0.0

    # 1. Clean high-certainty extraction -> AUTO_COMMIT
    clean_ext = ExtractRecordOutput(
        safety_flag=SafetyCategory.NORMAL,
        crisis_flag=False,
        persons=[ExtractedPersonCandidate(mention="满子", confidence=0.96)],
        facts=[
            ExtractedFactItem(
                person_mention="满子",
                fact_type=FactType.PREFERENCE,
                polarity=Polarity.POSITIVE,
                time_status=TimeStatus.CURRENT,
                source_speaker=SourceSpeaker.NARRATOR,
                title="喜欢桂花拿铁",
                content="满子喜欢喝少冰桂花拿铁",
                confidence=0.95,
            )
        ],
    )
    dec_ok = evaluate_edge_zero_mistake_gate(
        clean_ext,
        telemetry=EdgeInferenceTelemetry(
            mean_logprob=-0.09,
            min_token_logprob=-0.42,
            token_entropy=0.18,
            second_pass_agreed=True,
            model_size_mb=285.0,
        ),
    )
    assert dec_ok.action == "auto_commit"
    assert dec_ok.reasons == ()
    assert dec_ok.safe_output.facts[0].confidence == 0.95

    # 2. Dual-pass disagreement on TABOO fact -> HOLD_FOR_CONFIRM (zero silent mis-archive!)
    taboo_ext = ExtractRecordOutput(
        safety_flag=SafetyCategory.NORMAL,
        crisis_flag=False,
        persons=[ExtractedPersonCandidate(mention="满子", confidence=0.95)],
        facts=[
            ExtractedFactItem(
                person_mention="满子",
                fact_type=FactType.TABOO,
                polarity=Polarity.NEGATIVE,
                content="满子好像不能吃花生",
                confidence=0.94,
            )
        ],
    )
    dec_hold = evaluate_edge_zero_mistake_gate(
        taboo_ext,
        telemetry=EdgeInferenceTelemetry(
            mean_logprob=-0.28,
            min_token_logprob=-1.85,
            second_pass_agreed=False,
            model_size_mb=285.0,
        ),
    )
    assert dec_hold.action == "hold_for_confirm"
    assert "dual_pass_disagreement" in dec_hold.reasons
    assert dec_hold.safe_output.needs_disambiguation is True
    assert dec_hold.safe_output.facts[0].confidence <= 0.64

    # 3. Ambiguous multi-candidate person match -> HOLD_FOR_CONFIRM even without telemetry
    ambig_ext = ExtractRecordOutput(
        persons=[
            ExtractedPersonCandidate(
                mention="小李",
                candidate_person_ids=[uuid4(), uuid4()],
                confidence=0.90,
            )
        ],
        facts=[
            ExtractedFactItem(
                person_mention="小李",
                fact_type=FactType.EVENT,
                content="小李换工作去杭州了",
                confidence=0.92,
            )
        ],
    )
    dec_ambig = evaluate_edge_zero_mistake_gate(ambig_ext)
    assert dec_ambig.action == "hold_for_confirm"
    assert any("ambiguous_person_candidates" in r for r in dec_ambig.reasons)


def test_ultra_edge_300m_configs_swift_and_canonical_naming_contracts() -> None:
    sft_cfg = yaml.safe_load(
        (REPO_ROOT / "ml" / "lora" / "prearchive_qwen35_08b_ultra_edge_sft.yaml").read_text("utf-8")
    )
    assert sft_cfg["finetuning_type"] == "full"
    assert sft_cfg["cutoff_len"] == 4096
    assert sft_cfg["template"] == "qwen3_nothink"
    assert sft_cfg["dataset"] == "mw_prearchive_text_train"
    assert sft_cfg["eval_dataset"] == "mw_prearchive_text_val"

    sh_text = (REPO_ROOT / "ml" / "lora" / "run_prearchive_ultra_edge_300m.sh").read_text("utf-8")
    assert "Qwen/Qwen3.5-0.8B" in sh_text
    assert "ml.prearchive.vocab_surgery" in sh_text
    assert "ml.prearchive.distill_ultra_edge" in sh_text
    assert "--profile ultra_edge_300m" in sh_text
    assert "--vision-ocr-fallback" in sh_text
    assert "convert-pruned-gguf" in sh_text
    assert "--fallback-pre qwen35" in sh_text
    assert "ml.lora.fit_conformal_calibration" in sh_text
    # Ensure holdout file is NEVER passed to vocab_surgery!
    vocab_block = sh_text.split("ml.prearchive.vocab_surgery", 1)[1].split(
        "convert-pruned-gguf", 1
    )[0]
    assert "holdout" not in vocab_block.lower()

    swift_engine = (
        REPO_ROOT / "ios" / "MindWeave" / "Bridge" / "EdgePrearchiveEngine.swift"
    ).read_text("utf-8")
    assert "case ultraEdgeOnly4GB" in swift_engine
    assert "mw-prearchive-qwen35-08b-zh32k-iq4_xs.gguf" in swift_engine
    assert "requiresDualPassCheck" in swift_engine
    assert "checkFactLevelDualPassAgreement" in swift_engine
    assert "checkSafetyDualPassAgreement" in swift_engine
    assert "llama_model_load_from_file" in swift_engine
    assert "llama_sampler_init_grammar" in swift_engine
    assert "llama_get_logits_ith" in swift_engine
    assert "classifyWeChatBubbleSpeaker" in swift_engine
    assert "class EdgeModelDownloader" in swift_engine

    # Zero stray 银盾 across all new Ultra-Edge modules
    for rel in (
        "ml/prearchive/vocab_surgery.py",
        "ml/prearchive/distill_ultra_edge.py",
        "src/mindweave/modules/capture/domain/edge_certainty_gate.py",
        "src/mindweave/modules/capture/domain/edge_prompt_compact.py",
        "src/mindweave/webapp/scripts/edge_prompt_compact.mjs",
        "ml/lora/run_prearchive_ultra_edge_300m.sh",
    ):
        assert "银盾" not in (REPO_ROOT / rel).read_text("utf-8"), f"Stray 银盾 in {rel}"


def test_vocab_surgery_blocks_holdout_leakage_and_prunes_phantom_special_tokens(
    tmp_path: Path,
) -> None:
    import pytest
    from ml.prearchive.vocab_surgery import (
        _remap_tokenizer_config,
        collect_corpus_token_counts,
    )

    holdout_fake = tmp_path / "prearchive_multimodal_holdout_240.jsonl"
    holdout_fake.write_text('{"text":"secret"}\n', encoding="utf-8")
    with pytest.raises(ValueError, match="Data leakage blocked"):
        collect_corpus_token_counts(tokenizer_dir=tmp_path, corpus_paths=[holdout_fake])

    tok_cfg = {
        "added_tokens_decoder": {
            "248044": {"content": "<|im_end|>", "special": True},
        },
        "extra_special_tokens": {
            "audio_token": "<|audio_pad|>",
            "image_token": "<|image_pad|>",
        },
        "additional_special_tokens": ["<|im_end|>", "<|audio_pad|>"],
    }
    remapped = _remap_tokenizer_config(
        tok_cfg,
        old_to_new={248044: 32744},
        kept_token_strings={"<|im_end|>", "<|image_pad|>"},
    )
    assert "32744" in remapped["added_tokens_decoder"]
    assert "audio_token" not in remapped["extra_special_tokens"]
    assert remapped["extra_special_tokens"]["image_token"] == "<|image_pad|>"
    assert remapped["additional_special_tokens"] == ["<|im_end|>"]


def test_distillation_teacher_student_token_alignment_and_compact_prompt_budget() -> None:
    from ml.prearchive.distill_ultra_edge import (
        SparseTeacherTokenLogprobs,
        align_teacher_steps_to_student_tokens,
    )

    from mindweave.modules.capture.domain.edge_prompt_compact import (
        build_compact_extract_prompt,
        build_compact_safety_prompt,
        build_compact_screenshot_prompt,
    )

    steps = [
        SparseTeacherTokenLogprobs(token_text="满", top_logprobs={"满": -0.05}),
        SparseTeacherTokenLogprobs(token_text="子", top_logprobs={"子": -0.08}),
        SparseTeacherTokenLogprobs(token_text="过敏", top_logprobs={"过敏": -0.02}),
    ]
    # Exact match aligns all 3; merged student piece "满子" skips misaligned KL safely!
    exact_aligned = align_teacher_steps_to_student_tokens(
        student_tokens=["满", "子", "过敏"],
        teacher_steps=steps,
    )
    assert [idx for idx, _ in exact_aligned] == [0, 1, 2]
    merged_aligned = align_teacher_steps_to_student_tokens(
        student_tokens=["满子", "过敏"],
        teacher_steps=steps,
    )
    assert len(merged_aligned) == 1
    assert merged_aligned[0][0] == 1 and merged_aligned[0][1].token_text == "过敏"

    prompt = build_compact_extract_prompt(
        user_input="满子不吃香菜",
        current_date="2026-12-30",
        route_mode="current",
        input_source="voice",
        scoped_person_id="11111111-1111-1111-1111-111111111111",
        scoped_person_tier="gold",
        known_persons=[
            {
                "person_id": "11111111-1111-1111-1111-111111111111",
                "display_name": "满子",
                "tier": "gold",
                "aliases": ["小满"],
            }
        ],
    )
    assert len(prompt) < 2400
    assert '"safety_flag":"normal|crisis|' in prompt
    assert "current_date=2026-12-30" in prompt
    assert "scoped_person_id=11111111-1111-1111-1111-111111111111" in prompt
    assert "满子不吃香菜" in prompt
    assert '"is_hyperbole_or_joke":bool' in build_compact_safety_prompt("今天改PPT想死哈哈")
    assert "[LEFT_BUBBLE/对方]" in build_compact_screenshot_prompt(
        target_person_name="满子", vision_ocr_text="[LEFT_BUBBLE/对方] 我不吃花生"
    )
