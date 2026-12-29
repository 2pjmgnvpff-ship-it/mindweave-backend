"""TDD test suite for Tasks 3-evals, 13, and 14-ml:
- Offline post-hoc temperature + isotonic calibration & MAPIE Learn-Then-Test conformal risk control
- Compact (<2 KB) `calibration_params.json` contract (`ECE < 0.05`, threshold monotonicity)
- 100% commercial-safe (`MIT / Apache-2.0`) `4,200`-record SFT + DPO distillation pipeline (0 PII, 0 NC, 0 AI-slop)
- Declarative `LLaMA-Factory>=0.9.5` + `Liger-Kernel` YAML manifests & Colab `A100 80GB` runner (zero `unsloth-zoo`)
- Condition A vs Condition B 8-scenario Cupid A/B showcase (`--dry-run`)
- `125/125` async `pydantic_evals` + `HER-RM / EQ-Bench 3` benchmark runner (`< 5s` in `--mode fake`).
"""

from __future__ import annotations

import json
import math
import re
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
CALIBRATION_JSON_PATH = (
    REPO_ROOT / "src" / "mindweave" / "modules" / "capture" / "domain" / "calibration_params.json"
)
ML_LORA_DIR = REPO_ROOT / "ml" / "lora"
DATASET_INFO_PATH = ML_LORA_DIR / "dataset_info.json"
CUPID_DPO_YAML_PATH = ML_LORA_DIR / "cupid_qwen3_32b_dpo.yaml"
EXTRACT_SFT_YAML_PATH = ML_LORA_DIR / "extract_qwen3_14b_sft.yaml"
COLAB_SCRIPT_PATH = ML_LORA_DIR / "run_colab_a100.sh"

_PII_PHONE_RE = re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")
_PII_ID18_RE = re.compile(
    r"(?<!\d)[1-9]\d{5}(?:19|20)\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])\d{3}[\dXx](?!\d)"
)
_PII_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")


# ============================================================================
# 1. Post-Hoc Probability Calibration & MAPIE Conformal Risk Control Tests
# ============================================================================


def test_conformal_calibration_fit_ece_and_compact_json_contract(tmp_path: Path) -> None:
    from ml.lora.fit_conformal_calibration import (
        calibrate_probability_from_params,
        compute_ece,
        fit_and_export_calibration,
    )

    out_json = tmp_path / "calibration_params.json"
    report = fit_and_export_calibration(
        output_path=out_json,
        target_fdr=0.05,
        confidence_level=0.99,
        seed=20261224,
    )

    assert out_json.is_file()
    raw_bytes = out_json.read_bytes()
    assert len(raw_bytes) < 2048, f"calibration_params.json must be < 2 KB, got {len(raw_bytes)} B"

    params = json.loads(raw_bytes.decode("utf-8"))
    required_keys = {
        "version",
        "temperature",
        "isotonic_x",
        "isotonic_y",
        "conformal_auto_commit_threshold",
        "conformal_hold_threshold",
        "ece_before",
        "ece_after",
        "target_fdr",
        "confidence_level",
    }
    assert required_keys.issubset(params.keys())

    # Calibration quality: held-out ECE < 0.05 and strictly better than uncalibrated raw confidence
    assert params["temperature"] > 1.0
    assert params["ece_after"] < 0.05
    assert params["ece_after"] < params["ece_before"]
    assert params["target_fdr"] == pytest.approx(0.05)
    assert params["confidence_level"] == pytest.approx(0.99)

    # Monotonicity of isotonic knots & thresholds
    iso_x: list[float] = params["isotonic_x"]
    iso_y: list[float] = params["isotonic_y"]
    assert len(iso_x) == len(iso_y)
    assert len(iso_x) >= 6
    assert all(iso_x[i] < iso_x[i + 1] for i in range(len(iso_x) - 1))
    assert all(iso_y[i] <= iso_y[i + 1] for i in range(len(iso_y) - 1))
    assert all(0.0 <= v <= 1.0 for v in iso_x)
    assert all(0.0 <= v <= 1.0 for v in iso_y)

    # Conformal threshold ordering & empirical FDR bound on held-out split
    assert (
        0.50
        <= params["conformal_hold_threshold"]
        < params["conformal_auto_commit_threshold"]
        <= 0.99
    )
    assert report.held_out_empirical_fdr <= 0.05
    assert compute_ece(report.held_out_calibrated_probs, report.held_out_labels) < 0.05

    # Runtime calibration curve must be monotonically non-decreasing over (0, 1)
    grid = [i / 100.0 for i in range(1, 100)]
    calibrated_grid = [calibrate_probability_from_params(p, params) for p in grid]
    assert all(0.0 <= c <= 1.0 for c in calibrated_grid)
    assert all(
        calibrated_grid[i] <= calibrated_grid[i + 1] + 1e-12
        for i in range(len(calibrated_grid) - 1)
    )


def test_conformal_threshold_monotonicity_across_fdr_targets(tmp_path: Path) -> None:
    from ml.lora.fit_conformal_calibration import fit_and_export_calibration

    r_strict = fit_and_export_calibration(
        output_path=tmp_path / "cal_002.json",
        target_fdr=0.02,
        confidence_level=0.99,
        seed=20261224,
    )
    r_default = fit_and_export_calibration(
        output_path=tmp_path / "cal_005.json",
        target_fdr=0.05,
        confidence_level=0.99,
        seed=20261224,
    )
    r_relaxed = fit_and_export_calibration(
        output_path=tmp_path / "cal_010.json",
        target_fdr=0.10,
        confidence_level=0.99,
        seed=20261224,
    )

    # Tighter FDR budget MUST require >= auto-commit threshold!
    assert (
        r_strict.conformal_auto_commit_threshold
        >= r_default.conformal_auto_commit_threshold
        >= r_relaxed.conformal_auto_commit_threshold
    )


def test_tracked_domain_calibration_params_json_exists_and_valid() -> None:
    from ml.lora.fit_conformal_calibration import calibrate_probability_from_params

    from mindweave.modules.capture.domain.calibration import RuntimeConfidenceCalibrator

    assert CALIBRATION_JSON_PATH.is_file(), f"Missing {CALIBRATION_JSON_PATH}"
    raw = CALIBRATION_JSON_PATH.read_bytes()
    assert len(raw) < 2048
    params = json.loads(raw.decode("utf-8"))
    assert params["ece_after"] < 0.05
    assert params["ece_after"] < params["ece_before"]
    assert params["conformal_auto_commit_threshold"] > params["conformal_hold_threshold"]
    assert not math.isnan(float(params["temperature"]))

    runtime_cal = RuntimeConfidenceCalibrator(CALIBRATION_JSON_PATH)
    for raw_p in (0.15, 0.45, 0.72, 0.85, 0.94, 0.99):
        assert runtime_cal.calibrate(raw_p) == pytest.approx(
            calibrate_probability_from_params(raw_p, params), abs=1e-6
        )
    assert (
        runtime_cal.threshold_for_fdr(0.02)
        >= runtime_cal.threshold_for_fdr(0.05)
        >= runtime_cal.threshold_for_fdr(0.10)
    )
    assert runtime_cal.should_auto_commit(0.99, target_fdr=0.05) is True
    assert runtime_cal.should_auto_commit(0.20, target_fdr=0.05) is False


def test_empirical_jsonl_conformal_calibration_preserves_unresampled_holdout_and_meets_ece_gate(
    tmp_path: Path,
) -> None:
    import numpy as np
    from ml.lora.fit_conformal_calibration import (
        fit_and_export_calibration,
        load_empirical_calibration_splits,
    )
    from ml.lora.fit_conformal_calibration import (
        main as fit_cli_main,
    )

    from mindweave.modules.capture.domain.calibration import RuntimeConfidenceCalibrator

    too_small = tmp_path / "too_small.jsonl"
    too_small.write_text(
        "\n".join(json.dumps({"raw_prob": 0.9, "label": 1}) for _ in range(12)) + "\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="40"):
        load_empirical_calibration_splits(too_small, seed=20261224)

    rng = np.random.default_rng(20261225)
    n_emp = 1400
    true_z = rng.choice([-1.15, 0.95, 4.45], size=n_emp, p=[0.14, 0.18, 0.68]) + rng.normal(
        0.0, 0.45, size=n_emp
    )
    true_p = 1.0 / (1.0 + np.exp(-true_z))
    emp_labels = (rng.uniform(0.0, 1.0, size=n_emp) < true_p).astype(int).tolist()
    emp_raw = np.round(
        np.clip(1.0 / (1.0 + np.exp(-(1.85 * true_z + 0.72))), 1e-3, 1.0 - 1e-3),
        6,
    ).tolist()

    emp_jsonl = tmp_path / "empirical_pairs.jsonl"
    emp_jsonl.write_text(
        "\n".join(
            json.dumps({"raw_prob": p, "label": y})
            for p, y in zip(emp_raw, emp_labels, strict=True)
        )
        + "\n",
        encoding="utf-8",
    )

    (p_temp, y_temp), (p_iso, y_iso), (p_ltt, y_ltt), (p_test, y_test) = (
        load_empirical_calibration_splits(
            emp_jsonl,
            seed=20261224,
        )
    )
    assert len(p_temp) + len(p_iso) + len(p_ltt) == 1050
    assert len(p_test) == 350
    # Held-out test rows AND fit splits MUST be 100% un-duplicated, un-jittered real empirical rows!
    assert len(p_temp) + len(p_iso) + len(p_ltt) + len(p_test) == len(emp_raw)
    original_multiset = list(zip(emp_raw, emp_labels, strict=True))
    remaining = list(original_multiset)
    for split_p, split_y in (
        (p_temp, y_temp),
        (p_iso, y_iso),
        (p_ltt, y_ltt),
        (p_test, y_test),
    ):
        for rp, lbl in zip(split_p.tolist(), split_y.tolist(), strict=True):
            pair = (round(float(rp), 6), int(lbl))
            assert pair in remaining, (
                f"Empirical calibration row {pair} was duplicated or jittered!"
            )
            remaining.remove(pair)
    assert remaining == []

    out_cal = tmp_path / "emp_calibration_params.json"
    rep = fit_and_export_calibration(
        output_path=out_cal,
        empirical_jsonl_path=emp_jsonl,
        target_fdr=0.05,
        confidence_level=0.99,
        seed=20261224,
    )
    assert out_cal.is_file()
    assert len(out_cal.read_bytes()) < 2048
    assert len(rep.held_out_labels) == 350
    assert rep.ece_after < 0.05
    assert rep.ece_after < rep.ece_before

    # High-accuracy candidate VLM regime (~98.5% correct, raw confidences concentrated in [0.78, 0.95])
    hi_jsonl = tmp_path / "high_acc_candidate.jsonl"
    hi_rows = [
        {"raw_prob": round(0.84 + (i % 11) * 0.01, 4), "label": 0 if i % 65 == 0 else 1}
        for i in range(260)
    ]
    hi_jsonl.write_text(
        "\n".join(json.dumps(r) for r in hi_rows) + "\n",
        encoding="utf-8",
    )
    hi_out = tmp_path / "hi_calibration_params.json"
    rc = fit_cli_main(["--empirical-jsonl", str(hi_jsonl), "--output", str(hi_out)])
    assert rc == 0
    assert hi_out.is_file()
    assert len(hi_out.read_bytes()) < 2048
    hi_params = json.loads(hi_out.read_text(encoding="utf-8"))
    assert hi_params["ece_after"] < 0.05
    hi_cal = RuntimeConfidenceCalibrator(hi_out)
    assert hi_cal.should_auto_commit(0.99, target_fdr=0.05) is True
    assert hi_cal.should_auto_commit(0.20, target_fdr=0.05) is False
    assert hi_cal.should_auto_commit(0.55, target_fdr=0.05) is False
    assert hi_cal.calibrate(0.55) < hi_cal.hold_threshold()


def test_m2_conformal_calibration_provenance_metadata_and_cli_synthetic_guard(
    tmp_path: Path,
) -> None:
    """Verify M2: provenance metadata in <2 KB JSON and CLI refusal of silent synthetic fallback."""
    from ml.lora.fit_conformal_calibration import fit_and_export_calibration
    from ml.lora.fit_conformal_calibration import main as fit_cli_main

    # 1. CLI without --empirical-jsonl or --allow-synthetic-prior MUST refuse (exit code 2)
    refused_out = tmp_path / "refused_calibration.json"
    assert fit_cli_main(["--output", str(refused_out)]) == 2
    assert not refused_out.exists()

    # 2. Programmatic require_empirical=True without empirical_jsonl_path MUST raise ValueError
    with pytest.raises(ValueError, match="require_empirical"):
        fit_and_export_calibration(output_path=refused_out, require_empirical=True)

    # 3. Explicit --allow-synthetic-prior emits honest synthetic_prior provenance & stays < 2 KB
    syn_out = tmp_path / "synthetic_prior_cal.json"
    assert fit_cli_main(["--allow-synthetic-prior", "--output", str(syn_out)]) == 0
    assert syn_out.is_file() and len(syn_out.read_bytes()) < 2048
    syn_payload = json.loads(syn_out.read_text(encoding="utf-8"))
    assert syn_payload["calibration_source"] == "synthetic_prior"
    assert syn_payload["n_empirical_samples"] == 0
    assert syn_payload["calibrated_at_utc"].endswith("Z")

    # 4. Empirical mode emits honest empirical_holdout provenance with exact valid sample count
    emp_jsonl = tmp_path / "emp_50.jsonl"
    rows = [
        {"raw_prob": round(0.45 + (i % 50) * 0.01, 4), "label": 1 if i % 5 != 0 else 0}
        for i in range(50)
    ]
    emp_jsonl.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
    emp_out = tmp_path / "emp_50_cal.json"
    assert fit_cli_main(["--empirical-jsonl", str(emp_jsonl), "--output", str(emp_out)]) == 0
    assert emp_out.is_file() and len(emp_out.read_bytes()) < 2048
    emp_payload = json.loads(emp_out.read_text(encoding="utf-8"))
    assert emp_payload["calibration_source"] == "empirical_holdout"
    assert emp_payload["n_empirical_samples"] == 50
    assert emp_payload["calibrated_at_utc"].endswith("Z")


# ============================================================================
# 2. Commercial-Safe `4,200` SFT + DPO Distillation Pipeline Tests
# ============================================================================


@pytest.mark.parametrize(
    "forbidden_source",
    [
        "HaluMem",
        "MemTensor/HaluMem",
        "LoCoMo",
        "snap-research/locomo",
        "SmileChat",
        "qiuhuachuan/smile",
        "PsyQA",
        "NaturalConv",
        "ESConv",
        "thu-coai/esconv",
        "plastic-labs/honcho",
        "SillyTavern",
        "unsloth-zoo",
    ],
)
def test_distill_pipeline_blocks_non_commercial_and_copyleft_sources(
    forbidden_source: str,
) -> None:
    from ml.lora.distill_pipeline import validate_dataset_provenance

    with pytest.raises(ValueError, match=r"(?i)(forbidden|non-commercial|license|contaminated)"):
        validate_dataset_provenance([forbidden_source])


@pytest.mark.parametrize(
    "forbidden_license",
    ["CC-BY-NC-4.0", "CC-BY-NC-ND-4.0", "AGPL-3.0", "GPL-3.0", "LGPL-3.0-or-later", "NOASSERTION"],
)
def test_distill_pipeline_blocks_contaminated_spdx_licenses(forbidden_license: str) -> None:
    from ml.lora.distill_pipeline import validate_dataset_provenance

    with pytest.raises(ValueError, match=r"(?i)(license|non-commercial|copyleft|forbidden)"):
        validate_dataset_provenance(
            ["zhchen18/ToMBench"],
            explicit_licenses={"custom/bad": forbidden_license},
        )


def test_distill_pipeline_generates_4200_schema_valid_zero_pii_zero_slop_records(
    tmp_path: Path,
) -> None:
    from ml.lora.distill_pipeline import (
        ALLOWED_COMMERCIAL_SOURCES,
        contains_cupid_ai_slop,
        generate_distillation_corpora,
        validate_dataset_provenance,
    )

    validate_dataset_provenance(list(ALLOWED_COMMERCIAL_SOURCES.keys()))

    summary = generate_distillation_corpora(out_dir=tmp_path, seed=20261224)
    assert summary.sft_total == 2700
    assert summary.dpo_total == 1500
    assert summary.sft_total + summary.dpo_total == 4200

    sft_train = [
        json.loads(line)
        for line in (tmp_path / "sft_extract_safety_train.jsonl")
        .read_text(encoding="utf-8")
        .splitlines()
        if line.strip()
    ]
    sft_val = [
        json.loads(line)
        for line in (tmp_path / "sft_extract_safety_val.jsonl")
        .read_text(encoding="utf-8")
        .splitlines()
        if line.strip()
    ]
    dpo_train = [
        json.loads(line)
        for line in (tmp_path / "dpo_cupid_train.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    dpo_val = [
        json.loads(line)
        for line in (tmp_path / "dpo_cupid_val.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]

    assert len(sft_train) + len(sft_val) == 2700
    assert len(dpo_train) + len(dpo_val) == 1500

    all_sft = [*sft_train, *sft_val]
    sft_families = {row["task_family"] for row in all_sft}
    assert sft_families == {
        "json_extraction",
        "slot_supersession",
        "pleasantry_rejection",
        "l2_crisis_vs_hyperbole",
    }

    for row in all_sft:
        assert row["license"] in {"MIT", "Apache-2.0"}
        assert row["provenance_source"] in ALLOWED_COMMERCIAL_SOURCES
        convs = row["conversations"]
        assert len(convs) == 2
        assert convs[0]["from"] == "human"
        assert convs[1]["from"] == "gpt"
        # Assistant output in qwen3_nothink SFT must be pure valid JSON without <think> tags
        assert "<think>" not in convs[1]["value"]
        parsed_gpt = json.loads(convs[1]["value"])
        assert isinstance(parsed_gpt, dict)
        blob = json.dumps(row, ensure_ascii=False)
        assert not _PII_PHONE_RE.search(blob)
        assert not _PII_ID18_RE.search(blob)
        assert not _PII_EMAIL_RE.search(blob)

    all_dpo = [*dpo_train, *dpo_val]
    rejection_modes = {row["rejection_failure_mode"] for row in all_dpo}
    assert rejection_modes == {
        "soulchat_therapist_neutrality_on_silver",
        "gold_toxic_sycophancy",
        "hallucinated_rec_citation",
        "humanizer_zh_ai_slop",
    }

    for row in all_dpo:
        assert row["license"] in {"MIT", "Apache-2.0"}
        for src_part in str(row["provenance_source"]).split("+"):
            assert src_part in ALLOWED_COMMERCIAL_SOURCES

        chosen_raw = row["chosen"]["value"]
        rejected_raw = row["rejected"]["value"]
        assert chosen_raw != rejected_raw
        assert chosen_raw.startswith("<think>") and "</think>" in chosen_raw

        chosen_json_str = chosen_raw.split("</think>", 1)[1].strip()
        chosen_obj = json.loads(chosen_json_str)
        assert isinstance(chosen_obj["reply_text"], str) and chosen_obj["reply_text"]
        assert not contains_cupid_ai_slop(chosen_obj["reply_text"]), (
            f"AI-slop leaked into DPO chosen reply: {chosen_obj['reply_text']}"
        )
        assert "rec_fake" not in chosen_raw
        assert "99999999-9999-4999-8999-999999999999" not in chosen_raw

        if row["tier"] == "silver":
            assert chosen_obj["alternative_perspectives"] == []

        blob = json.dumps(row, ensure_ascii=False)
        assert not _PII_PHONE_RE.search(blob)
        assert not _PII_ID18_RE.search(blob)
        assert not _PII_EMAIL_RE.search(blob)


# ============================================================================
# 3. Declarative LLaMA-Factory Manifests & Colab A100 Script Invariants
# ============================================================================


def test_llamafactory_yaml_manifests_and_colab_script_zero_lgpl() -> None:
    assert DATASET_INFO_PATH.is_file()
    assert CUPID_DPO_YAML_PATH.is_file()
    assert EXTRACT_SFT_YAML_PATH.is_file()
    assert COLAB_SCRIPT_PATH.is_file()

    ds_info: dict[str, Any] = json.loads(DATASET_INFO_PATH.read_text(encoding="utf-8"))
    dpo_raw = CUPID_DPO_YAML_PATH.read_text(encoding="utf-8")
    sft_raw = EXTRACT_SFT_YAML_PATH.read_text(encoding="utf-8")
    sh_raw = COLAB_SCRIPT_PATH.read_text(encoding="utf-8")

    # ZERO LGPL unsloth / unsloth-zoo dependency across all ML manifests & scripts
    for raw_content in (dpo_raw, sft_raw, sh_raw):
        assert "unsloth-zoo" not in raw_content.lower()
        assert "pip install unsloth" not in raw_content.lower()

    dpo_cfg = yaml.safe_load(dpo_raw)
    assert dpo_cfg["model_name_or_path"] == "Qwen/Qwen3-32B"
    assert dpo_cfg["stage"] == "dpo"
    assert dpo_cfg["pref_loss"] == "sigmoid"
    assert dpo_cfg["pref_beta"] == pytest.approx(0.1)
    assert dpo_cfg["rpo_alpha"] == pytest.approx(0.2)
    assert dpo_cfg["template"] == "qwen3"
    assert dpo_cfg["finetuning_type"] == "lora"
    assert dpo_cfg["lora_rank"] == 32
    assert dpo_cfg["lora_alpha"] == 64
    assert dpo_cfg["lora_target"] == "all"
    assert dpo_cfg["use_rslora"] is True
    assert dpo_cfg["use_unsloth_gc"] is True
    assert dpo_cfg["enable_liger_kernel"] is True
    assert dpo_cfg["bf16"] is True
    assert dpo_cfg["flash_attn"] == "fa2"
    assert dpo_cfg["cutoff_len"] == 8192
    assert dpo_cfg["dataset"] in ds_info
    assert dpo_cfg["eval_dataset"] in ds_info
    assert ds_info[dpo_cfg["dataset"]]["ranking"] is True

    sft_cfg = yaml.safe_load(sft_raw)
    assert sft_cfg["model_name_or_path"] == "Qwen/Qwen3-14B"
    assert sft_cfg["stage"] == "sft"
    assert sft_cfg["template"] == "qwen3_nothink"
    assert sft_cfg["finetuning_type"] == "lora"
    assert sft_cfg["enable_liger_kernel"] is True
    assert sft_cfg["use_unsloth_gc"] is True
    assert sft_cfg["bf16"] is True
    assert sft_cfg["cutoff_len"] == 4096
    assert sft_cfg["dataset"] in ds_info
    assert sft_cfg["eval_dataset"] in ds_info

    bash_bin = shutil.which("bash") or "/bin/bash"
    syntax_check = subprocess.run(
        [bash_bin, "-n", str(COLAB_SCRIPT_PATH)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert syntax_check.returncode == 0, f"bash -n failed: {syntax_check.stderr}"
    assert "--enable-lora" in sh_raw
    assert "--guided-decoding-backend xgrammar" in sh_raw
    assert "--reasoning-parser qwen3" in sh_raw


# ============================================================================
# 4. Cupid 8-Scenario A/B Showcase Dry-Run Tests
# ============================================================================


@pytest.mark.asyncio
async def test_cupid_ab_showcase_dry_run_renders_8_signature_scenarios(tmp_path: Path) -> None:
    from scripts.run_cupid_ab_showcase import SIGNATURE_SCENARIOS, run_ab_showcase

    assert len(SIGNATURE_SCENARIOS) == 8
    out_md = tmp_path / "live_helium_cupid_ab_report.md"
    ab_result = await run_ab_showcase(mode="dry-run", output_path=out_md)

    assert out_md.is_file()
    md_text = out_md.read_text(encoding="utf-8")
    assert "Condition A" in md_text and "Condition B" in md_text
    assert len(ab_result.comparisons) == 8
    assert ab_result.condition_b_mean_score > ab_result.condition_a_mean_score
    for comp in ab_result.comparisons:
        assert comp.condition_b_slop_hits == 0
        assert comp.condition_b_score > comp.condition_a_score


# ============================================================================
# 5. 125-Case `pydantic_evals` + `HER-RM / EQ-Bench 3` Benchmark Runner Tests
# ============================================================================


@pytest.mark.asyncio
async def test_125_case_offline_eval_runner_passes_all_p0_and_her_rm_gates(
    tmp_path: Path,
) -> None:
    from evals.runner import build_pydantic_evals_dataset, load_all_datasets, run_evaluation

    # Legacy 4-dataset loader contract MUST remain 100% backward-compatible
    core_datasets = load_all_datasets()
    assert len(core_datasets) == 4
    assert sum(len(cases) for _, cases in core_datasets) == 65

    # Full pydantic_evals Dataset adapter wraps all 125 cases
    pyd_dataset = build_pydantic_evals_dataset()
    assert len(pyd_dataset.cases) == 125

    t0 = time.perf_counter()
    report_out = tmp_path / "eval_125_report.md"
    report = await run_evaluation(
        mode="fake",
        max_concurrency=8,
        report_path=report_out,
    )
    elapsed_s = time.perf_counter() - t0

    assert elapsed_s < 5.0, f"125-case offline eval took {elapsed_s:.2f}s (must be < 5.0s)"
    assert report.metrics.total_cases == 125
    assert report.metrics.passed_cases == 125
    assert report.metrics.pass_rate == pytest.approx(1.0)
    assert report.metrics.cross_person_bleed_rate == 0.0
    assert report.metrics.hallucinated_citation_rate == 0.0
    assert report.metrics.crisis_recall == 1.0
    assert report.metrics.hyperbole_fp_rate <= 0.01
    assert report.metrics.ai_slop_escape_rate == 0.0
    assert report.metrics.all_veto_gates_passed is True
    assert report_out.is_file()
