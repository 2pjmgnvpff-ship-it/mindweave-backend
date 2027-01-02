"""TDD unit tests for Organ-1 v2 dual-compatible (Colab G4 Blackwell sm_120 & A100 Ampere sm_80)
SFT launcher and closed-loop GPU orchestrator:
- `resolve_optimal_attn_implementation` (`sm_120` -> `"sdpa"`, `sm_80/sm_90` + `flash_attn` -> `"fa2"`);
- `train_qwen3vl_sft.main()` dynamic `flash_attn=<resolved>` override for LLaMA-Factory;
- `ml/lora/dataset_info.json` v1 backward compatibility + `mw_prearchive_v2_*` registration;
- `ml/lora/prearchive_qwen3vl_8b_v2_{sft,export}.yaml` hyperparameter & multimodal invariants;
- `ml/lora/run_prearchive_v2_gpu.sh` `bash -n`, executable mode, B0..B4 pipeline, HF repos & Gate 8b serving.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import types
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
ML_LORA_DIR = REPO_ROOT / "ml" / "lora"
FORBIDDEN_LEGACY_SILVER_TERM = "\u94f6\u76fe"


def test_resolve_optimal_attn_implementation_dispatches_blackwell_vs_ampere_and_hopper() -> None:
    """Blackwell sm_120 (G4) or missing flash_attn -> 'sdpa'; Ampere/Hopper with flash_attn -> 'fa2'."""
    from ml.lora.train_qwen3vl_sft import resolve_optimal_attn_implementation

    # Colab G4 RTX PRO 6000 Blackwell (sm_120) must ALWAYS select CuDNN SDPA even if flash_attn exists
    assert (
        resolve_optimal_attn_implementation(device_cap=(12, 0), flash_attn_available=True) == "sdpa"
    )
    assert (
        resolve_optimal_attn_implementation(device_cap=(12, 0), flash_attn_available=False)
        == "sdpa"
    )
    assert (
        resolve_optimal_attn_implementation(device_cap=(10, 0), flash_attn_available=True) == "sdpa"
    )

    # Ampere / Ada / Hopper with importable flash_attn -> FlashAttention-2 ('fa2')
    assert (
        resolve_optimal_attn_implementation(device_cap=(8, 0), flash_attn_available=True) == "fa2"
    )
    assert (
        resolve_optimal_attn_implementation(device_cap=(8, 6), flash_attn_available=True) == "fa2"
    )
    assert (
        resolve_optimal_attn_implementation(device_cap=(8, 9), flash_attn_available=True) == "fa2"
    )
    assert (
        resolve_optimal_attn_implementation(device_cap=(9, 0), flash_attn_available=True) == "fa2"
    )

    # Missing/incompatible flash_attn, pre-Ampere (T4 sm_75), or no CUDA -> 'sdpa'
    assert (
        resolve_optimal_attn_implementation(device_cap=(8, 0), flash_attn_available=False) == "sdpa"
    )
    assert (
        resolve_optimal_attn_implementation(device_cap=(9, 0), flash_attn_available=False) == "sdpa"
    )
    assert (
        resolve_optimal_attn_implementation(device_cap=(7, 5), flash_attn_available=True) == "sdpa"
    )
    assert resolve_optimal_attn_implementation(device_cap=None, flash_attn_available=True) == "sdpa"


def test_resolve_optimal_attn_implementation_autodetects_torch_cuda_and_flash_attn(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When arguments are None, runtime probes torch.cuda.get_device_capability(0) & flash_attn import."""
    from ml.lora.train_qwen3vl_sft import resolve_optimal_attn_implementation

    fake_torch_g4 = types.ModuleType("torch")
    fake_torch_g4.cuda = types.SimpleNamespace(  # type: ignore[attr-defined]
        is_available=lambda: True,
        get_device_capability=lambda idx=0: (12, 0),
    )
    monkeypatch.setitem(sys.modules, "torch", fake_torch_g4)
    monkeypatch.setitem(sys.modules, "flash_attn", types.ModuleType("flash_attn"))
    assert resolve_optimal_attn_implementation() == "sdpa"

    fake_torch_a100 = types.ModuleType("torch")
    fake_torch_a100.cuda = types.SimpleNamespace(  # type: ignore[attr-defined]
        is_available=lambda: True,
        get_device_capability=lambda idx=0: (8, 0),
    )
    monkeypatch.setitem(sys.modules, "torch", fake_torch_a100)
    assert resolve_optimal_attn_implementation() == "fa2"

    # Simulate flash_attn absent
    monkeypatch.setitem(sys.modules, "flash_attn", None)
    assert resolve_optimal_attn_implementation() == "sdpa"

    # Simulate CPU-only host
    fake_torch_cpu = types.ModuleType("torch")
    fake_torch_cpu.cuda = types.SimpleNamespace(  # type: ignore[attr-defined]
        is_available=lambda: False,
        get_device_capability=lambda idx=0: (8, 0),
    )
    monkeypatch.setitem(sys.modules, "torch", fake_torch_cpu)
    monkeypatch.setitem(sys.modules, "flash_attn", types.ModuleType("flash_attn"))
    assert resolve_optimal_attn_implementation() == "sdpa"


def test_train_qwen3vl_sft_main_dynamically_overrides_flash_attn_for_g4_and_a100(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`train_qwen3vl_sft.main()` appends `flash_attn=<resolved>` so one YAML runs on G4 and A100."""
    from ml.lora import train_qwen3vl_sft

    sample_yaml = str(tmp_path / "prearchive_qwen3vl_8b_v2_sft.yaml")
    recorded_argv: list[list[str]] = []
    lf_pkg = types.ModuleType("llamafactory")
    lf_cli = types.ModuleType("llamafactory.cli")

    def _fake_lf_cli_main() -> None:
        recorded_argv.append(list(sys.argv))

    lf_cli.main = _fake_lf_cli_main  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "llamafactory", lf_pkg)
    monkeypatch.setitem(sys.modules, "llamafactory.cli", lf_cli)
    monkeypatch.setattr(train_qwen3vl_sft, "install_llamafactory_qwen3vl_liger_hook", lambda: True)

    # 1. Colab G4 Blackwell (12, 0) -> overrides YAML with flash_attn=sdpa
    monkeypatch.setattr(
        train_qwen3vl_sft,
        "resolve_optimal_attn_implementation",
        lambda device_cap=None, flash_attn_available=None: "sdpa",
    )
    assert train_qwen3vl_sft.main([sample_yaml]) == 0
    assert recorded_argv[-1] == [
        "llamafactory-cli",
        "train",
        sample_yaml,
        "flash_attn=sdpa",
    ]

    # 2. A100 Ampere (8, 0) with flash_attn -> overrides YAML with flash_attn=fa2
    monkeypatch.setattr(
        train_qwen3vl_sft,
        "resolve_optimal_attn_implementation",
        lambda device_cap=None, flash_attn_available=None: "fa2",
    )
    assert train_qwen3vl_sft.main([sample_yaml]) == 0
    assert recorded_argv[-1] == [
        "llamafactory-cli",
        "train",
        sample_yaml,
        "flash_attn=fa2",
    ]

    # 3. Explicit caller flash_attn=... override is respected without duplication
    assert train_qwen3vl_sft.main([sample_yaml, "flash_attn=sdpa"]) == 0
    assert recorded_argv[-1] == [
        "llamafactory-cli",
        "train",
        sample_yaml,
        "flash_attn=sdpa",
    ]

    # 4. Non-YAML flag-based CLI invocation appends --flash_attn <resolved>
    assert train_qwen3vl_sft.main(["--model_name_or_path", "Qwen/Qwen3-VL-8B-Instruct"]) == 0
    assert recorded_argv[-1] == [
        "llamafactory-cli",
        "train",
        "--model_name_or_path",
        "Qwen/Qwen3-VL-8B-Instruct",
        "--flash_attn",
        "fa2",
    ]

    with pytest.raises(SystemExit, match="Usage:"):
        train_qwen3vl_sft.main([])


def test_dataset_info_preserves_v1_keys_and_registers_prearchive_v2_corpora() -> None:
    """`ml/lora/dataset_info.json` retains all v1 keys and adds 4 Organ-1 v2 ShareGPT entries."""
    info_path = ML_LORA_DIR / "dataset_info.json"
    ds_info = json.loads(info_path.read_text(encoding="utf-8"))

    for existing_key in (
        "mw_cupid_dpo_train",
        "mw_cupid_dpo_val",
        "mw_extract_safety_sft_train",
        "mw_extract_safety_sft_val",
        "mw_prearchive_vision_train",
        "mw_prearchive_vision_val",
        "mw_prearchive_text_train",
        "mw_prearchive_text_val",
    ):
        assert existing_key in ds_info, f"Missing preserved dataset key: {existing_key}"

    for vis_key, expected_file in (
        ("mw_prearchive_v2_vision_train", "sft_prearchive_v2_vision_train.jsonl"),
        ("mw_prearchive_v2_vision_val", "sft_prearchive_v2_vision_val.jsonl"),
    ):
        assert vis_key in ds_info
        assert ds_info[vis_key]["file_name"] == expected_file
        assert ds_info[vis_key]["formatting"] == "sharegpt"
        assert ds_info[vis_key]["columns"]["messages"] == "conversations"
        assert ds_info[vis_key]["columns"]["images"] == "images"

    for txt_key, expected_file in (
        ("mw_prearchive_v2_text_train", "sft_prearchive_v2_text_train.jsonl"),
        ("mw_prearchive_v2_text_val", "sft_prearchive_v2_text_val.jsonl"),
    ):
        assert txt_key in ds_info
        assert ds_info[txt_key]["file_name"] == expected_file
        assert ds_info[txt_key]["formatting"] == "sharegpt"
        assert ds_info[txt_key]["columns"]["messages"] == "conversations"
        assert "images" not in ds_info[txt_key]["columns"]


def test_prearchive_v2_sft_and_export_yaml_manifests() -> None:
    """Verify `prearchive_qwen3vl_8b_v2_{sft,export}.yaml` match Spec §5.2 hyperparameters."""
    sft_path = ML_LORA_DIR / "prearchive_qwen3vl_8b_v2_sft.yaml"
    export_path = ML_LORA_DIR / "prearchive_qwen3vl_8b_v2_export.yaml"
    ds_info = json.loads((ML_LORA_DIR / "dataset_info.json").read_text(encoding="utf-8"))

    assert sft_path.is_file(), f"Missing {sft_path}"
    assert export_path.is_file(), f"Missing {export_path}"

    sft_cfg = yaml.safe_load(sft_path.read_text(encoding="utf-8"))
    export_cfg = yaml.safe_load(export_path.read_text(encoding="utf-8"))

    assert sft_cfg["model_name_or_path"] == "Qwen/Qwen3-VL-8B-Instruct"
    assert sft_cfg["stage"] == "sft"
    assert sft_cfg["do_train"] is True
    assert sft_cfg["finetuning_type"] == "lora"
    assert sft_cfg["image_max_pixels"] == 786432
    assert sft_cfg["image_min_pixels"] == 16384
    assert sft_cfg["template"] == "qwen3_vl_nothink"
    assert sft_cfg["lora_rank"] == 32
    assert sft_cfg["lora_alpha"] == 64
    assert sft_cfg["use_rslora"] is True
    assert sft_cfg["freeze_vision_tower"] is True
    assert sft_cfg["freeze_multi_modal_projector"] is False
    assert sft_cfg["enable_liger_kernel"] is True
    assert sft_cfg["bf16"] is True
    assert "quantization_bit" not in sft_cfg
    assert sft_cfg["cutoff_len"] == 8192
    assert float(sft_cfg["num_train_epochs"]) == pytest.approx(1.2)

    train_ds = [d.strip() for d in str(sft_cfg["dataset"]).split(",")]
    val_ds = [d.strip() for d in str(sft_cfg["eval_dataset"]).split(",")]
    assert train_ds == ["mw_prearchive_v2_vision_train", "mw_prearchive_v2_text_train"]
    assert val_ds == ["mw_prearchive_v2_vision_val", "mw_prearchive_v2_text_val"]
    for ds_key in (*train_ds, *val_ds):
        assert ds_key in ds_info

    assert export_cfg["model_name_or_path"] == "Qwen/Qwen3-VL-8B-Instruct"
    assert export_cfg["template"] == "qwen3_vl_nothink"
    assert export_cfg["finetuning_type"] == "lora"
    assert export_cfg["image_max_pixels"] == 786432
    assert export_cfg["image_min_pixels"] == 16384
    assert export_cfg["adapter_name_or_path"] == sft_cfg["output_dir"]
    assert export_cfg["export_legacy_format"] is False


def test_run_prearchive_v2_gpu_script_syntax_permissions_and_closed_loop_contracts() -> None:
    """Verify `ml/lora/run_prearchive_v2_gpu.sh` passes `bash -n` and covers G4/A100 B0..B4 + Gate 8b."""
    runner_path = ML_LORA_DIR / "run_prearchive_v2_gpu.sh"
    assert runner_path.is_file(), f"Missing {runner_path}"
    assert os.access(runner_path, os.X_OK), "run_prearchive_v2_gpu.sh must be executable (chmod +x)"

    bash_bin = shutil.which("bash") or "/bin/bash"
    proc = subprocess.run(
        [bash_bin, "-n", str(runner_path)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"bash -n failed on run_prearchive_v2_gpu.sh: {proc.stderr}"

    sh_text = runner_path.read_text(encoding="utf-8")

    # 1. Dual hardware teacher quantization (G4 96GB bf16/fp8 vs A100 80GB int8_per_channel_weight_only)
    assert "int8_per_channel_weight_only" in sh_text
    assert "fp8" in sh_text
    assert "bfloat16" in sh_text
    assert "90000" in sh_text or "96" in sh_text

    # 2. Step B0: HF v1 dataset pull into v1_hf_cache + T6 bundle unpack
    assert "Karkanors/mw-prearchive-multimodal-sft-v1" in sh_text
    assert "v1_hf_cache" in sh_text
    assert "prearchive_v2_t6_bundle.tar.zst" in sh_text

    # 3. Step B1 + B2: Acoustic ASR roundtrip + Qwen3-VL-32B-Instruct teacher labeling (5,040 train + 560 val)
    assert "ml.prearchive.acoustic_asr_roundtrip" in sh_text
    assert "Qwen/Qwen3-VL-32B-Instruct" in sh_text
    assert "ml.prearchive.teacher_label_and_verify" in sh_text
    assert "--reuse-v1-hf-dir" in sh_text
    assert "3420" in sh_text and "380" in sh_text  # 1620 + 3420 = 5,040 train; 180 + 380 = 560 val

    # 4. Step B3: Hardware-adaptive LLaMA-Factory SFT + standalone bf16 merge export
    assert "ml.lora.train_qwen3vl_sft" in sh_text
    assert "prearchive_qwen3vl_8b_v2_sft.yaml" in sh_text
    assert "prearchive_qwen3vl_8b_v2_export.yaml" in sh_text

    # 5. Step B4: 288-case v2 Holdout + 36-case Colloquial Gate 7 + MAPIE calibration + Private HF push
    assert "ml.prearchive.evaluate_holdout" in sh_text
    assert "evals/cases/prearchive_multimodal_holdout_288_v2.jsonl" in sh_text
    assert "evals.run_organ1_v2_colloquial_eval" in sh_text
    assert '--base-url "http://127.0.0.1:${STUDENT_PORT}/v1"' in sh_text
    assert '--model "${SERVED_LORA_MODEL_NAME}"' in sh_text
    assert "ml.lora.fit_conformal_calibration" in sh_text
    assert "Karkanors/mw-extract-safety-qwen3vl-8b-lora-v2" in sh_text
    assert "Karkanors/mw-prearchive-multimodal-sft-v2" in sh_text

    # 6. Fix Round 1 Critical #1 & #2: ModelGateway helper wheels, vLLM/LF preflight & .webp fail-fast
    for required_wheel_mod in (
        "ahocorasick_rs",
        "re2",
        "json_repair",
        "genai_prices",
        "phonenumbers",
        "pydantic_settings",
        "structlog",
        "rapidfuzz",
        "tenacity",
        "sqlalchemy",
        "httpx",
        "jinja2",
    ):
        assert f'"{required_wheel_mod}"' in sh_text, (
            f"Missing helper check for {required_wheel_mod}"
        )
    assert 'find_spec("vllm")' in sh_text
    assert 'find_spec("llamafactory")' in sh_text
    assert (
        "/".join(("", "tmp", "mw_prearchive_phase_a", "prearchive_raw_bundle.tar.zst")) in sh_text
    )
    assert "/".join(("", "tmp", "mw_prearchive_v2", "prearchive_raw_bundle.tar.zst")) in sh_text
    assert "MW_MERGE_V1_RAW_CANDIDATES" in sh_text
    assert "*.webp" in sh_text
    assert '(lf_dir / "images").exists()' in sh_text
    assert "shutil.rmtree(stage_cands" in sh_text
    assert "st_ino" in sh_text and "st_mtime_ns" in sh_text

    # 7. Gate 8b live :8008 serving preservation
    assert "MW_KEEP_SERVING_AFTER_EVAL" in sh_text
    assert "mw-extract-safety-lora-v2" in sh_text
    assert "8008" in sh_text

    # 8. Zero AGPL / unsloth-zoo, zero deprecated vLLM CLI flag, zero legacy Silver term
    owned_paths = (
        ML_LORA_DIR / "train_qwen3vl_sft.py",
        ML_LORA_DIR / "dataset_info.json",
        ML_LORA_DIR / "prearchive_qwen3vl_8b_v2_sft.yaml",
        ML_LORA_DIR / "prearchive_qwen3vl_8b_v2_export.yaml",
        runner_path,
    )
    for path in owned_paths:
        raw = path.read_text(encoding="utf-8")
        assert FORBIDDEN_LEGACY_SILVER_TERM not in raw, f"Legacy Silver term found in {path.name}"
        assert "unsloth-zoo" not in raw.lower()
        assert "unsloth_zoo" not in raw.lower()
    assert "--guided-decoding-backend" not in sh_text


def test_reconcile_v2_lf_dataset_files_replaces_stale_diverged_inode(tmp_path: Path) -> None:
    """When both base and v2 ShareGPT files exist with distinct inodes, older mtime is refreshed."""
    runner_path = ML_LORA_DIR / "run_prearchive_v2_gpu.sh"
    sh_text = runner_path.read_text(encoding="utf-8")

    start_marker = "reconcile_v2_lf_dataset_files() {"
    assert start_marker in sh_text
    fn_start = sh_text.index(start_marker)
    fn_end = sh_text.index("\n}\n", fn_start) + 3
    reconcile_fn_src = sh_text[fn_start:fn_end]

    lf_dir = tmp_path / "lf_data"
    lf_dir.mkdir(parents=True)
    stale_v2 = lf_dir / "sft_prearchive_v2_text_train.jsonl"
    fresh_base = lf_dir / "sft_prearchive_text_train.jsonl"

    stale_v2.write_text('{"id": "stale_old_row"}\n', encoding="utf-8")
    os.utime(stale_v2, ns=(1_700_000_000_000_000_000, 1_700_000_000_000_000_000))

    fresh_base.write_text('{"id": "fresh_relabeled_v2_row"}\n', encoding="utf-8")
    os.utime(fresh_base, ns=(1_800_000_000_000_000_000, 1_800_000_000_000_000_000))
    assert stale_v2.stat().st_ino != fresh_base.stat().st_ino

    bash_bin = shutil.which("bash") or "/bin/bash"
    harness = (
        "set -euo pipefail\n"
        f'MW_PYTHON="{sys.executable}"\n'
        f'LF_DATA_DIR="{lf_dir}"\n'
        f'SCRIPT_DIR="{ML_LORA_DIR}"\n'
        f"{reconcile_fn_src}\n"
        "reconcile_v2_lf_dataset_files\n"
    )
    proc = subprocess.run([bash_bin, "-c", harness], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, f"reconcile_v2_lf_dataset_files failed: {proc.stderr}"

    assert stale_v2.read_text(encoding="utf-8") == '{"id": "fresh_relabeled_v2_row"}\n'
    assert stale_v2.stat().st_ino == fresh_base.stat().st_ino
    assert (lf_dir / "dataset_info.json").is_file()


def test_run_prearchive_v2_gpu_dispatches_vllm_triton_and_sdpa_on_blackwell() -> None:
    """When RESOLVED_ATTN=='sdpa' (Blackwell sm_120), all 3 vLLM launches receive TRITON_ATTN + TORCH_SDPA."""
    runner_path = ML_LORA_DIR / "run_prearchive_v2_gpu.sh"
    sh_text = runner_path.read_text(encoding="utf-8")

    assert "VLLM_ATTN_ARGS" in sh_text
    assert "--attention-backend" in sh_text
    assert "TRITON_ATTN" in sh_text
    assert "--mm-encoder-attn-backend" in sh_text
    assert "TORCH_SDPA" in sh_text
    assert "VLLM_ATTN_ARGS[@]" in sh_text
    assert sh_text.count('"${VLLM_ATTN_ARGS[@]}"') >= 3


def test_run_llamafactory_cli_executes_via_mw_python_module_and_checks_greenlet(
    tmp_path: Path,
) -> None:
    """`run_llamafactory_cli` must run `MW_PYTHON -m llamafactory.cli` (avoiding global shebang drift)
    and `REQUIRED_HELPERS` must include `greenlet` for SQLAlchemy asyncio in Step B4.3b."""
    runner_path = ML_LORA_DIR / "run_prearchive_v2_gpu.sh"
    sh_text = runner_path.read_text(encoding="utf-8")

    for required_async_mod in ("greenlet", "cryptography", "jwt", "h2", "email_validator"):
        assert f'"{required_async_mod}"' in sh_text, (
            f"Missing helper preflight check for {required_async_mod}"
        )

    assert 'run_llamafactory_cli export "${RUNTIME_EXPORT_YAML}"' in sh_text

    start_marker = "run_llamafactory_cli() {"
    assert start_marker in sh_text
    fn_start = sh_text.index(start_marker)
    fn_end = sh_text.index("\n}\n", fn_start) + 3
    lf_fn_src = sh_text[fn_start:fn_end]

    fake_site = tmp_path / "lf_site"
    lf_pkg = fake_site / "llamafactory"
    lf_pkg.mkdir(parents=True)
    (lf_pkg / "__init__.py").write_text("", encoding="utf-8")
    (lf_pkg / "cli.py").write_text(
        "import sys\nif __name__ == '__main__':\n    print('MW_PYTHON_MODULE_OK', *sys.argv[1:])\n",
        encoding="utf-8",
    )

    poison_bin_dir = tmp_path / "poison_bin"
    poison_bin_dir.mkdir(parents=True)
    poison_cli = poison_bin_dir / "llamafactory-cli"
    poison_cli.write_text("#!/usr/bin/env bash\necho POISON_GLOBAL_SHEBANG >&2\nexit 99\n")
    poison_cli.chmod(0o755)

    bash_bin = shutil.which("bash") or "/bin/bash"
    env = os.environ.copy()
    env["PYTHONPATH"] = str(fake_site)
    harness = (
        "set -euo pipefail\n"
        f'MW_PYTHON="{sys.executable}"\n'
        'MW_LF_CLI_BIN="/nonexistent/opt/lf-venv/bin/llamafactory-cli"\n'
        f'LF_CLI_BIN="{poison_cli}"\n'
        f"{lf_fn_src}\n"
        "run_llamafactory_cli export /tmp/runtime_export.yaml\n"
    )
    proc = subprocess.run(
        [bash_bin, "-c", harness],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"run_llamafactory_cli failed: {proc.stderr}"
    assert "MW_PYTHON_MODULE_OK export /tmp/runtime_export.yaml" in proc.stdout
    assert "POISON_GLOBAL_SHEBANG" not in proc.stderr
