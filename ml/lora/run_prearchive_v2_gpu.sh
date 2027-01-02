#!/usr/bin/env bash
# MindWeave Organ-1 v2 Dual-Compatible (Colab G4 96GB Blackwell sm_120 & A100 80GB Ampere sm_80)
# Zero-API Multimodal Pre-Archive VLM-LoRA Closed-Loop Orchestrator
# Steps:
#   B0: Hardware profile check + HF pull of Karkanors/mw-prearchive-multimodal-sft-v1 into v1_hf_cache
#       + unpack prearchive_v2_t6_bundle.tar.zst (and optional v1 raw images/candidates if present)
#   B1: GPU acoustic TTS -> restaurant/subway/street reverb & noise -> zero-hotword faster-whisper on T6
#   B2: vLLM Qwen/Qwen3-VL-32B-Instruct teacher (G4 96GB: bf16/fp8; A100 80GB: int8_per_channel_weight_only)
#       Guided JSON v2 labeling via ml.prearchive.teacher_label_and_verify --reuse-v1-hf-dir (5,040 Train + 560 Val)
#   B3: Hardware-adaptive python -m ml.lora.train_qwen3vl_sft (bf16 rsLoRA r=32, alpha=64, unfrozen projector,
#       Liger fused CE, auto sdpa on sm_120 / fa2 on sm_80) + llamafactory-cli export standalone bf16 weights
#   B4: Bare 8B vs merged fine-tuned mw-extract-safety-lora-v2 across 288-case v2 Holdout + Golden-125
#       + 36-case Colloquial Multi-Person Gate 7 + MAPIE conformal calibration + Private HF push to
#       Karkanors/mw-extract-safety-qwen3vl-8b-lora-v2 & Karkanors/mw-prearchive-multimodal-sft-v2
#       (keeps :8008 vLLM running when MW_KEEP_SERVING_AFTER_EVAL=1 for Gate 8b live iOS Simulator E2E!)
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/../.." && pwd)"

export HF_HOME="${HF_HOME:-/mnt/local-scratch/hf_cache}"
export HF_XET_HIGH_PERFORMANCE="${HF_XET_HIGH_PERFORMANCE:-1}"
export PYTHONPATH="${REPO_ROOT}/src:${REPO_ROOT}${PYTHONPATH:+:${PYTHONPATH}}"
export PYTORCH_CUDA_ALLOC_CONF="${PYTORCH_CUDA_ALLOC_CONF:-expandable_segments:True}"

if [[ -z "${MW_PYTHON:-}" ]] && [[ -x "/opt/lf-venv/bin/python" ]]; then
  MW_PYTHON="/opt/lf-venv/bin/python"
else
  MW_PYTHON="${MW_PYTHON:-/usr/bin/python3}"
fi
if [[ ! -x "${MW_PYTHON}" ]]; then
  MW_PYTHON="$(command -v python3)"
fi
VLLM_BIN="${MW_VLLM_BIN:-/usr/local/bin/vllm}"
if [[ ! -x "${VLLM_BIN}" ]] && [[ -x "/opt/vllm-venv/bin/vllm" ]]; then
  VLLM_BIN="/opt/vllm-venv/bin/vllm"
elif [[ ! -x "${VLLM_BIN}" ]]; then
  VLLM_BIN="$(command -v vllm || echo vllm)"
fi
LF_CLI_BIN="${MW_LF_CLI_BIN:-/usr/local/bin/llamafactory-cli}"
if [[ -z "${MW_LF_CLI_BIN:-}" ]] && [[ -x "/opt/lf-venv/bin/llamafactory-cli" ]]; then
  LF_CLI_BIN="/opt/lf-venv/bin/llamafactory-cli"
elif [[ ! -x "${LF_CLI_BIN}" ]]; then
  LF_CLI_BIN="$(command -v llamafactory-cli || echo llamafactory-cli)"
fi

run_llamafactory_cli() {
  if "${MW_PYTHON}" -c "import importlib.util, sys; sys.exit(0 if importlib.util.find_spec('llamafactory') is not None and importlib.util.find_spec('llamafactory.cli') is not None else 1)" >/dev/null 2>&1; then
    "${MW_PYTHON}" -m llamafactory.cli "$@"
  elif [[ -n "${MW_LF_CLI_BIN:-}" ]] && [[ -x "${MW_LF_CLI_BIN}" ]]; then
    "${MW_LF_CLI_BIN}" "$@"
  else
    "${LF_CLI_BIN}" "$@"
  fi
}

MW_WORK_DIR="${MW_WORK_DIR:-/mnt/local-scratch/mw_prearchive_v2_work}"
MW_PERSIST_DIR="${MW_PERSIST_DIR:-/mnt/local-scratch/mw_persist/prearchive-vl-v2}"
GDRIVE_PERSIST_DIR="${MW_GDRIVE_PERSIST_DIR:-/content/drive/MyDrive/mindweave-artifacts/prearchive-vl-v2}"
V1_GDRIVE_PERSIST_DIR="${MW_V1_GDRIVE_PERSIST_DIR:-/content/drive/MyDrive/mindweave-artifacts/prearchive-vl-v1}"

V1_HF_DATASET_REPO="${MW_V1_HF_DATASET_REPO:-Karkanors/mw-prearchive-multimodal-sft-v1}"
HF_MODEL_V2_REPO="${MW_HF_MODEL_V2_REPO:-Karkanors/mw-extract-safety-qwen3vl-8b-lora-v2}"
HF_DATASET_V2_REPO="${MW_HF_DATASET_V2_REPO:-Karkanors/mw-prearchive-multimodal-sft-v2}"

V1_HF_CACHE_DIR="${MW_V1_HF_CACHE_DIR:-${MW_WORK_DIR}/v1_hf_cache}"
RAW_BUNDLE_DIR="${MW_WORK_DIR}/raw_bundle"
V1_RAW_BUNDLE_DIR="${MW_WORK_DIR}/v1_raw_bundle"
LF_DATA_DIR="${MW_WORK_DIR}/lf_data"
ADAPTER_DIR="${MW_WORK_DIR}/checkpoints/mw-extract-safety-qwen3vl-8b-lora-v2"
MERGED_DIR="${MW_WORK_DIR}/merged/mw-extract-safety-qwen3vl-8b-v2-merged"
LOG_DIR="${MW_WORK_DIR}/logs"

T6_BUNDLE_ARCHIVE="${MW_PREARCHIVE_V2_T6_BUNDLE_PATH:-/tmp/mw_prearchive_v2/prearchive_v2_t6_bundle.tar.zst}"
for cand_t6_bundle in \
  "${T6_BUNDLE_ARCHIVE}" \
  "${MW_WORK_DIR}/prearchive_v2_t6_bundle.tar.zst" \
  "/mnt/local-scratch/mw_work/prearchive_v2_t6_bundle.tar.zst" \
  "${GDRIVE_PERSIST_DIR}/prearchive_v2_t6_bundle.tar.zst"; do
  if [[ -f "${cand_t6_bundle}" ]]; then
    T6_BUNDLE_ARCHIVE="${cand_t6_bundle}"
    break
  fi
done

V1_RAW_BUNDLE_ARCHIVE="${MW_PREARCHIVE_V1_BUNDLE_PATH:-}"
if [[ -z "${V1_RAW_BUNDLE_ARCHIVE}" ]]; then
  for cand_v1_bundle in \
    "/tmp/mw_prearchive_phase_a/prearchive_raw_bundle.tar.zst" \
    "/tmp/mw_prearchive_v2/prearchive_raw_bundle.tar.zst" \
    "/mnt/local-scratch/mw_work/prearchive_raw_bundle.tar.zst" \
    "${MW_WORK_DIR}/prearchive_raw_bundle.tar.zst" \
    "${V1_GDRIVE_PERSIST_DIR}/prearchive_raw_bundle.tar.zst"; do
    if [[ -f "${cand_v1_bundle}" ]]; then
      V1_RAW_BUNDLE_ARCHIVE="${cand_v1_bundle}"
      break
    fi
  done
fi

HOLDOUT_CASES_PATH="${REPO_ROOT}/evals/cases/prearchive_multimodal_holdout_288_v2.jsonl"
HOLDOUT_REPORT_MD="${REPO_ROOT}/evals/reports/live_prearchive_qwen3vl_8b_v2_report.md"
COLLOQUIAL_GATE7_REPORT_MD="${REPO_ROOT}/evals/reports/live_organ1_v2_colloquial_lora_report.md"
CALIBRATION_JSON="${REPO_ROOT}/src/mindweave/modules/capture/domain/calibration_params.json"
BASELINE_EVAL_JSON="${MW_WORK_DIR}/eval_baseline_8b_v2.json"
CANDIDATE_EVAL_JSON="${MW_WORK_DIR}/eval_candidate_8b_v2.json"
EMPIRICAL_CAL_JSONL="${MW_WORK_DIR}/empirical_calibration_pairs_v2.jsonl"

TEACHER_PORT="${MW_TEACHER_PORT:-18008}"
STUDENT_PORT="${MW_STUDENT_PORT:-8008}"
SERVED_LORA_MODEL_NAME="mw-extract-safety-lora-v2"
KEEP_SERVING_AFTER_EVAL="${MW_KEEP_SERVING_AFTER_EVAL:-0}"
ACTIVE_VLLM_PID=""

stop_vllm_server() {
  local pattern="${1:-}"
  if [[ -n "${ACTIVE_VLLM_PID}" ]]; then
    kill "${ACTIVE_VLLM_PID}" >/dev/null 2>&1 || true
    ACTIVE_VLLM_PID=""
  fi
  pkill -f "vllm" >/dev/null 2>&1 || true
  pkill -f "VLLM::EngineCore" >/dev/null 2>&1 || true
  if [[ -n "${pattern}" ]]; then
    pkill -f "${pattern}" >/dev/null 2>&1 || true
  fi
}

cleanup_on_exit() {
  local exit_code=$?
  if [[ "${exit_code}" -ne 0 ]] || [[ "${KEEP_SERVING_AFTER_EVAL}" != "1" ]]; then
    if [[ -n "${ACTIVE_VLLM_PID}" ]]; then
      stop_vllm_server
    fi
  fi
}
trap cleanup_on_exit EXIT

wait_for_vllm_ready() {
  local url="$1"
  local timeout_s="${2:-420}"
  local elapsed=0
  while (( elapsed < timeout_s )); do
    if curl -sf "${url}" >/dev/null 2>&1; then
      echo "[Organ-1 v2 GPU] vLLM ready at ${url} (${elapsed}s)."
      return 0
    fi
    if [[ -n "${ACTIVE_VLLM_PID}" ]] && ! kill -0 "${ACTIVE_VLLM_PID}" >/dev/null 2>&1; then
      echo "[Organ-1 v2 GPU] ERROR: vLLM process ${ACTIVE_VLLM_PID} exited early before ${url} was ready." >&2
      return 1
    fi
    sleep 3
    elapsed=$(( elapsed + 3 ))
  done
  echo "[Organ-1 v2 GPU] ERROR: Timed out after ${timeout_s}s waiting for ${url}" >&2
  return 1
}

wait_for_vram_below_mib() {
  local target_mib="${1:-3500}"
  local timeout_s="${2:-90}"
  local pattern="${3:-}"
  if ! command -v nvidia-smi >/dev/null 2>&1; then
    return 0
  fi
  local elapsed=0
  while (( elapsed < timeout_s )); do
    local used_mib
    used_mib="$(nvidia-smi --query-gpu=memory.used --format=csv,noheader,nounits | head -n1 | tr -d '[:space:]')"
    if [[ -n "${used_mib}" ]] && (( used_mib < target_mib )); then
      echo "[Organ-1 v2 GPU] GPU VRAM clear (${used_mib} MiB < ${target_mib} MiB)."
      return 0
    fi
    if (( elapsed >= 20 )); then
      pkill -9 -f "VLLM::EngineCore" >/dev/null 2>&1 || true
      pkill -9 -f "vllm" >/dev/null 2>&1 || true
      if [[ -n "${pattern}" ]]; then
        pkill -9 -f "${pattern}" >/dev/null 2>&1 || true
      fi
      local gpu_pids
      gpu_pids="$(nvidia-smi --query-compute-apps=pid --format=csv,noheader 2>/dev/null | tr -d '[:space:]' || true)"
      if [[ -n "${gpu_pids}" ]]; then
        while IFS= read -r gpid; do
          if [[ -n "${gpid}" ]] && [[ "${gpid}" =~ ^[0-9]+$ ]]; then
            kill -9 "${gpid}" >/dev/null 2>&1 || true
          fi
        done < <(nvidia-smi --query-compute-apps=pid --format=csv,noheader 2>/dev/null | tr -d ' ')
      fi
    fi
    sleep 3
    elapsed=$(( elapsed + 3 ))
  done
  echo "[Organ-1 v2 GPU] ERROR: GPU VRAM remained >= ${target_mib} MiB after ${timeout_s}s." >&2
  nvidia-smi >&2 || true
  return 1
}

sync_persist_to_gdrive() {
  if [[ -d "/content/drive/MyDrive" ]]; then
    mkdir -p "${GDRIVE_PERSIST_DIR}"
    cp -rf "${MW_PERSIST_DIR}/." "${GDRIVE_PERSIST_DIR}/"
  fi
}

copy_clean_adapter_without_checkpoints() {
  local src_dir="$1"
  local dst_dir="$2"
  "${MW_PYTHON}" - "${src_dir}" "${dst_dir}" <<'PY'
import shutil
import sys
from pathlib import Path

src = Path(sys.argv[1])
dst = Path(sys.argv[2])
dst.mkdir(parents=True, exist_ok=True)
for stale in dst.glob("checkpoint-*"):
    if stale.is_dir():
        shutil.rmtree(stale)
for item in src.iterdir():
    if item.name.startswith("checkpoint-"):
        continue
    target = dst / item.name
    if item.is_dir():
        if target.exists():
            shutil.rmtree(target)
        shutil.copytree(item, target)
    else:
        shutil.copy2(item, target)
PY
}

reconcile_v2_lf_dataset_files() {
  "${MW_PYTHON}" - "${LF_DATA_DIR}" "${SCRIPT_DIR}/dataset_info.json" <<'PY'
import os
import shutil
import sys
from pathlib import Path

lf_dir = Path(sys.argv[1])
ds_info_src = Path(sys.argv[2])
lf_dir.mkdir(parents=True, exist_ok=True)
shutil.copy2(ds_info_src, lf_dir / "dataset_info.json")


def _link_or_copy(src: Path, dst: Path) -> None:
    if dst.exists() or dst.is_symlink():
        dst.unlink()
    try:
        os.link(src, dst)
    except OSError:
        shutil.copy2(src, dst)


FILE_PAIRS = (
    ("sft_prearchive_vision_train.jsonl", "sft_prearchive_v2_vision_train.jsonl"),
    ("sft_prearchive_vision_val.jsonl", "sft_prearchive_v2_vision_val.jsonl"),
    ("sft_prearchive_text_train.jsonl", "sft_prearchive_v2_text_train.jsonl"),
    ("sft_prearchive_text_val.jsonl", "sft_prearchive_v2_text_val.jsonl"),
)
for base_name, v2_name in FILE_PAIRS:
    base_p = lf_dir / base_name
    v2_p = lf_dir / v2_name
    base_exists = base_p.is_file()
    v2_exists = v2_p.is_file()
    if v2_exists and not base_exists:
        _link_or_copy(v2_p, base_p)
    elif base_exists and not v2_exists:
        _link_or_copy(base_p, v2_p)
    elif base_exists and v2_exists:
        base_st = base_p.stat()
        v2_st = v2_p.stat()
        if base_st.st_ino != v2_st.st_ino:
            if base_st.st_mtime_ns >= v2_st.st_mtime_ns:
                _link_or_copy(base_p, v2_p)
            else:
                _link_or_copy(v2_p, base_p)
PY
}

mkdir -p \
  "${MW_WORK_DIR}" \
  "${MW_PERSIST_DIR}/reports" \
  "${V1_HF_CACHE_DIR}" \
  "${RAW_BUNDLE_DIR}" \
  "${LF_DATA_DIR}" \
  "${LOG_DIR}" \
  "${HF_HOME}" \
  "${REPO_ROOT}/evals/reports"

# Preemption recovery from Google Drive if mounted
if [[ -d "${GDRIVE_PERSIST_DIR}" ]]; then
  cp -rn "${GDRIVE_PERSIST_DIR}/." "${MW_PERSIST_DIR}/" 2>/dev/null || true
fi

# ---------------------------------------------------------------------------
# Hardware Auto-Detection: Colab G4 (96GB Blackwell sm_120) vs A100 (80GB Ampere sm_80)
# ---------------------------------------------------------------------------
echo "[Organ-1 v2 GPU] Inspecting GPU hardware & compute capability..."
GPU_TOTAL_MIB=80000
GPU_NAME="Unknown-GPU"
if command -v nvidia-smi >/dev/null 2>&1; then
  nvidia-smi --query-gpu=name,memory.total,memory.used --format=csv,noheader
  RAW_MIB="$(nvidia-smi --query-gpu=memory.total --format=csv,noheader,nounits | head -n1 | tr -d '[:space:]')"
  if [[ "${RAW_MIB}" =~ ^[0-9]+$ ]]; then
    GPU_TOTAL_MIB="${RAW_MIB}"
  fi
  GPU_NAME="$(nvidia-smi --query-gpu=name --format=csv,noheader | head -n1)"
fi

RESOLVED_ATTN="$("${MW_PYTHON}" - <<'PY'
from ml.lora.train_qwen3vl_sft import resolve_optimal_attn_implementation

print(resolve_optimal_attn_implementation())
PY
)"

if [[ -n "${MW_TEACHER_QUANT:-}" ]]; then
  TEACHER_QUANT_MODE="${MW_TEACHER_QUANT}"
elif (( GPU_TOTAL_MIB >= 90000 )); then
  # Colab G4 (RTX PRO 6000 Blackwell 96GB): unquantized full bfloat16 (or set MW_TEACHER_QUANT=fp8)
  TEACHER_QUANT_MODE="bf16"
else
  # A100 80GB Ampere: int8_per_channel_weight_only fits 32B teacher + 8K multimodal KV cleanly
  TEACHER_QUANT_MODE="int8_per_channel_weight_only"
fi

VLLM_ATTN_ARGS=()
if [[ -n "${MW_VLLM_ATTN_BACKEND:-}" ]]; then
  VLLM_ATTN_ARGS+=(--attention-backend "${MW_VLLM_ATTN_BACKEND}")
elif [[ "${RESOLVED_ATTN}" == "sdpa" ]]; then
  # Blackwell sm_120 (Colab G4 CUDA 13.0): Triton JIT paged attention avoids FA2 PTX version mismatch
  VLLM_ATTN_ARGS+=(--attention-backend TRITON_ATTN)
  export VLLM_USE_FLASHINFER_SAMPLER="${VLLM_USE_FLASHINFER_SAMPLER:-0}"
fi
if [[ -n "${MW_VLLM_MM_ENCODER_ATTN_BACKEND:-}" ]]; then
  VLLM_ATTN_ARGS+=(--mm-encoder-attn-backend "${MW_VLLM_MM_ENCODER_ATTN_BACKEND}")
elif [[ "${RESOLVED_ATTN}" == "sdpa" ]]; then
  VLLM_ATTN_ARGS+=(--mm-encoder-attn-backend TORCH_SDPA)
fi
echo "[Organ-1 v2 GPU] Detected ${GPU_NAME} (${GPU_TOTAL_MIB} MiB) -> teacher_quant=${TEACHER_QUANT_MODE}, student_flash_attn=${RESOLVED_ATTN}, vllm_attn_args=(${VLLM_ATTN_ARGS[*]:-auto})"

echo "[Organ-1 v2 GPU] Verifying vLLM, LLaMA-Factory & pure-Python helper wheels (pinning CUDA torch/transformers)..."
"${MW_PYTHON}" - "${VLLM_BIN}" "${LF_CLI_BIN}" <<'PY'
import ctypes
import importlib.util
from pathlib import Path
import shutil
import subprocess
import sys

vllm_bin, lf_cli_bin = sys.argv[1:3]
vllm_ok = (
    importlib.util.find_spec("vllm") is not None
    or shutil.which(vllm_bin) is not None
    or Path(vllm_bin).is_file()
)
if not vllm_ok:
    raise SystemExit(
        "[Step B0] ERROR: 'vllm' is required for Qwen3-VL-32B teacher labeling and 8B evaluation."
    )
lf_ok = (
    importlib.util.find_spec("llamafactory") is not None
    or shutil.which(lf_cli_bin) is not None
    or Path(lf_cli_bin).is_file()
)
if not lf_ok:
    raise SystemExit(
        "[Step B0] ERROR: 'llamafactory' (llamafactory-cli) is required for Qwen3-VL-8B SFT and merge export."
    )

constraints_path = Path("/tmp/mw_prearchive_v2_constraints.txt")
pinned_lines: list[str] = []
for core_pkg in ("torch", "transformers"):
    if importlib.util.find_spec(core_pkg) is not None:
        mod = __import__(core_pkg)
        ver = getattr(mod, "__version__", "")
        if ver:
            pinned_lines.append(f"{core_pkg}=={ver}")
constraints_path.write_text(
    "\n".join(pinned_lines) + ("\n" if pinned_lines else ""),
    encoding="utf-8",
)
constraint_args = ["-c", str(constraints_path)] if pinned_lines else []

REQUIRED_HELPERS = [
    ("zstandard", "zstandard>=0.23.0"),
    ("edge_tts", "edge-tts>=7.0.0"),
    ("rjieba", "rjieba>=0.2.2"),
    ("pypinyin", "pypinyin>=0.53.0"),
    ("cn2an", "cn2an>=0.5.22"),
    ("lunar_python", "lunar-python>=1.3.8"),
    ("faster_whisper", "faster-whisper>=1.1.0"),
    ("mapie", "mapie>=1.0.0"),
    ("sklearn", "scikit-learn>=1.5.0"),
    ("huggingface_hub", "huggingface_hub[hf_xet]>=0.27.0"),
    ("ahocorasick_rs", "ahocorasick-rs>=0.22.0"),
    ("re2", "google-re2>=1.1"),
    ("json_repair", "json-repair>=0.30.0"),
    ("genai_prices", "genai-prices>=0.0.15"),
    ("phonenumbers", "phonenumberslite>=8.13.0"),
    ("pydantic_settings", "pydantic-settings>=2.6.0"),
    ("structlog", "structlog>=24.4.0"),
    ("rapidfuzz", "rapidfuzz>=3.9.0"),
    ("tenacity", "tenacity>=9.0.0"),
    ("greenlet", "greenlet>=3.0.0"),
    ("sqlalchemy", "sqlalchemy[asyncio]>=2.0.36"),
    ("cryptography", "cryptography>=43.0.0"),
    ("jwt", "pyjwt[crypto]>=2.9.0"),
    ("httpx", "httpx[http2]>=0.27.2"),
    ("h2", "httpx[http2]>=0.27.2"),
    ("email_validator", "email-validator>=2.2.0"),
    ("ebmlite", "ebmlite>=3.3.0"),
    ("tinytag", "tinytag>=2.0.0"),
    ("filetype", "filetype>=1.2.0"),
    ("multipart", "python-multipart>=0.0.12"),
    ("sse_starlette", "sse-starlette>=2.1.0"),
    ("jinja2", "Jinja2>=3.1.4"),
    ("yaml", "pyyaml>=6.0.2"),
    ("PIL", "pillow>=10.0.0"),
    ("pydantic_evals", "pydantic-evals>=2.84.0"),
]
try:
    ctypes.CDLL("libcublas.so.12")
except OSError:
    REQUIRED_HELPERS.extend(
        [
            ("nvidia.cublas", "nvidia-cublas-cu12"),
            ("nvidia.cudnn", "nvidia-cudnn-cu12"),
        ]
    )
missing = [spec for mod, spec in REQUIRED_HELPERS if importlib.util.find_spec(mod) is None]
if missing:
    print(f"[Organ-1 v2 GPU] Installing missing helper wheels: {missing}")
    subprocess.check_call(
        [sys.executable, "-m", "pip", "install", "--quiet", *constraint_args, *missing]
    )

import evals.run_organ1_v2_colloquial_eval  # noqa: F401
import ml.lora.fit_conformal_calibration  # noqa: F401
import ml.prearchive.evaluate_holdout  # noqa: F401
PY

# ---------------------------------------------------------------------------
# Step B0: Pull Karkanors/mw-prearchive-multimodal-sft-v1 + Unpack prearchive_v2_t6_bundle.tar.zst
# ---------------------------------------------------------------------------
if [[ ! -f "${V1_HF_CACHE_DIR}/sft_prearchive_vision_train.jsonl" ]] || [[ ! -f "${V1_HF_CACHE_DIR}/sft_prearchive_text_train.jsonl" ]]; then
  echo "[Step B0] Pulling ${V1_HF_DATASET_REPO} into ${V1_HF_CACHE_DIR} via HF Hub..."
  "${MW_PYTHON}" - "${V1_HF_DATASET_REPO}" "${V1_HF_CACHE_DIR}" <<'PY'
import os
import sys
from pathlib import Path
from huggingface_hub import snapshot_download

repo_id = sys.argv[1]
dest_dir = Path(sys.argv[2])
dest_dir.mkdir(parents=True, exist_ok=True)
tok = os.environ.get("HF_TOKEN", "").strip() or None
snapshot_download(
    repo_id=repo_id,
    repo_type="dataset",
    local_dir=str(dest_dir),
    token=tok,
)
print(f"[Step B0] Downloaded {repo_id} into {dest_dir}")
PY
fi

if [[ ! -f "${RAW_BUNDLE_DIR}/bundle_manifest.json" ]]; then
  if [[ ! -f "${T6_BUNDLE_ARCHIVE}" ]]; then
    echo "[Step B0] ERROR: Missing T6 bundle archive at ${T6_BUNDLE_ARCHIVE}" >&2
    exit 1
  fi
  echo "[Step B0] Unpacking ${T6_BUNDLE_ARCHIVE} into ${RAW_BUNDLE_DIR}..."
  "${MW_PYTHON}" - "${T6_BUNDLE_ARCHIVE}" "${RAW_BUNDLE_DIR}" <<'PY'
import sys
import tarfile
from pathlib import Path
import zstandard as zstd

archive_path = Path(sys.argv[1])
dest_dir = Path(sys.argv[2])
dest_dir.mkdir(parents=True, exist_ok=True)
dctx = zstd.ZstdDecompressor()
with archive_path.open("rb") as fh:
    with dctx.stream_reader(fh) as reader:
        with tarfile.open(fileobj=reader, mode="r|") as tf:
            tf.extractall(dest_dir, filter="data")
PY
fi

if [[ "${MW_REFRESH_AUX_CANDIDATES:-0}" == "1" ]]; then
  echo "[Step B0] Refreshing auxiliary v2 deterministic alignment candidates into ${RAW_BUNDLE_DIR}/candidates/..."
  "${MW_PYTHON}" - "${RAW_BUNDLE_DIR}" <<'PY'
import sys
from pathlib import Path
from ml.prearchive.build_v2_t6_seeds import generate_auxiliary_v2_alignment_candidates

cands_dir = Path(sys.argv[1]) / "candidates"
cands_dir.mkdir(parents=True, exist_ok=True)
aux = generate_auxiliary_v2_alignment_candidates()
for sp in ("train", "val"):
    payload = "".join(c.model_dump_json() + "\n" for c in aux[sp])
    (cands_dir / f"aux_{sp}.jsonl").write_text(payload, encoding="utf-8")
print(
    f"[Step B0] Wrote refreshed aux_train.jsonl ({len(aux['train'])}) and aux_val.jsonl ({len(aux['val'])})."
)
PY
fi

# Extract/symlink vision images/ from V1_RAW_BUNDLE_ARCHIVE when not bundled inside T6_BUNDLE_ARCHIVE
# (WITHOUT merging raw V1..T5 candidates unless MW_MERGE_V1_RAW_CANDIDATES=1 to avoid redundant T1 ASR!)
if [[ -n "${V1_RAW_BUNDLE_ARCHIVE}" ]] && [[ -f "${V1_RAW_BUNDLE_ARCHIVE}" ]] && [[ ! -d "${RAW_BUNDLE_DIR}/images" || "${MW_MERGE_V1_RAW_CANDIDATES:-0}" == "1" ]]; then
  echo "[Step B0] Provisioning vision images/ from ${V1_RAW_BUNDLE_ARCHIVE} (merge_v1_candidates=${MW_MERGE_V1_RAW_CANDIDATES:-0})..."
  "${MW_PYTHON}" - "${V1_RAW_BUNDLE_ARCHIVE}" "${V1_RAW_BUNDLE_DIR}" "${RAW_BUNDLE_DIR}" "${MW_MERGE_V1_RAW_CANDIDATES:-0}" <<'PY'
import json
import os
import shutil
import sys
import tarfile
from pathlib import Path
import zstandard as zstd

v1_archive = Path(sys.argv[1])
v1_dir = Path(sys.argv[2])
raw_dir = Path(sys.argv[3])
merge_v1_cands = sys.argv[4] == "1"

need_unpack = not (v1_dir / "images").is_dir() or (
    merge_v1_cands and not (v1_dir / "candidates").is_dir()
)
if need_unpack:
    v1_dir.mkdir(parents=True, exist_ok=True)
    dctx = zstd.ZstdDecompressor()
    with v1_archive.open("rb") as fh:
        with dctx.stream_reader(fh) as reader:
            with tarfile.open(fileobj=reader, mode="r|") as tf:
                for member in tf:
                    norm_name = member.name.lstrip("./")
                    if merge_v1_cands or norm_name == "images" or norm_name.startswith("images/"):
                        tf.extract(member, path=v1_dir, filter="data")

if (v1_dir / "images").is_dir() and not (raw_dir / "images").exists():
    try:
        os.symlink(v1_dir / "images", raw_dir / "images")
    except OSError:
        shutil.copytree(v1_dir / "images", raw_dir / "images")

if merge_v1_cands:
    v1_cands_dir = v1_dir / "candidates"
    raw_cands_dir = raw_dir / "candidates"
    raw_cands_dir.mkdir(parents=True, exist_ok=True)
    for split in ("train", "val", "holdout"):
        v1_sp = v1_cands_dir / f"{split}.jsonl"
        raw_sp = raw_cands_dir / f"{split}.jsonl"
        if not v1_sp.is_file():
            continue
        existing_lines = (
            [ln for ln in raw_sp.read_text(encoding="utf-8").splitlines() if ln.strip()]
            if raw_sp.is_file()
            else []
        )
        seen_ids = {json.loads(ln)["candidate_id"] for ln in existing_lines}
        merged_lines = list(existing_lines)
        for ln in v1_sp.read_text(encoding="utf-8").splitlines():
            if not ln.strip():
                continue
            cid = json.loads(ln).get("candidate_id")
            if cid and cid not in seen_ids:
                seen_ids.add(cid)
                merged_lines.append(ln)
        raw_sp.write_text("\n".join(merged_lines) + "\n", encoding="utf-8")
PY
fi

# Hard Step B0 fail-fast check: vision .webp assets MUST exist before Step B1 starts
if [[ ! -d "${RAW_BUNDLE_DIR}/images" ]]; then
  echo "[Step B0] ERROR: Missing ${RAW_BUNDLE_DIR}/images directory (neither ${T6_BUNDLE_ARCHIVE} nor V1_RAW_BUNDLE_ARCHIVE supplied vision images)." >&2
  exit 1
fi
WEBP_ASSET_COUNT="$(find -L "${RAW_BUNDLE_DIR}/images" -type f -name '*.webp' 2>/dev/null | wc -l | tr -d '[:space:]')"
if [[ -z "${WEBP_ASSET_COUNT}" ]] || (( WEBP_ASSET_COUNT == 0 )); then
  echo "[Step B0] ERROR: Found 0 .webp vision assets under ${RAW_BUNDLE_DIR}/images!" >&2
  exit 1
fi
echo "[Step B0] Verified ${WEBP_ASSET_COUNT} .webp vision assets under ${RAW_BUNDLE_DIR}/images."

# ---------------------------------------------------------------------------
# Step B1 & Step B2 Fast-Skip Check (if complete 5,600-row v2 SFT dataset exists: 5,040 Train + 560 Val)
# ---------------------------------------------------------------------------
if [[ ! -f "${LF_DATA_DIR}/labeling_manifest.json" ]] && [[ -f "${MW_PERSIST_DIR}/lf_data/labeling_manifest.json" ]]; then
  cp -rf "${MW_PERSIST_DIR}/lf_data/." "${LF_DATA_DIR}/"
fi
if [[ ! -e "${LF_DATA_DIR}/images" ]] && [[ -d "${RAW_BUNDLE_DIR}/images" ]]; then
  ln -s "${RAW_BUNDLE_DIR}/images" "${LF_DATA_DIR}/images"
fi
reconcile_v2_lf_dataset_files

B1_B2_COMPLETE=0
if [[ "${MW_FORCE_RELABEL:-0}" != "1" ]]; then
  if "${MW_PYTHON}" - "${LF_DATA_DIR}" <<'PY'
import json
import sys
from pathlib import Path

lf_dir = Path(sys.argv[1])
manifest_path = lf_dir / "labeling_manifest.json"
if not manifest_path.is_file() or not (lf_dir / "images").exists():
    raise SystemExit(1)
manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
expected = {
    "sft_prearchive_v2_vision_train.jsonl": ("vision_train_count", 1620),
    "sft_prearchive_v2_vision_val.jsonl": ("vision_val_count", 180),
    "sft_prearchive_v2_text_train.jsonl": ("text_train_count", 3420),
    "sft_prearchive_v2_text_val.jsonl": ("text_val_count", 380),
}
for fname, (mkey, min_count) in expected.items():
    fpath = lf_dir / fname
    if not fpath.is_file() or int(manifest.get(mkey, 0)) < min_count:
        raise SystemExit(1)
PY
  then
    B1_B2_COMPLETE=1
  fi
fi

if [[ "${B1_B2_COMPLETE}" == "1" ]]; then
  echo "[Step B1 & B2] Complete 5,600-row v2 SFT dataset (5,040 Train + 560 Val) verified at ${LF_DATA_DIR} — fast-skipping B1 & B2."
  stop_vllm_server "Qwen3-VL-32B-Instruct"
  wait_for_vram_below_mib 3500 60 "Qwen3-VL-32B-Instruct"
else
  if ! curl -sf "http://127.0.0.1:${TEACHER_PORT}/v1/models" >/dev/null 2>&1; then
    stop_vllm_server
    wait_for_vram_below_mib 3500 60
  fi
  # ---------------------------------------------------------------------------
  # Step B1: GPU Acoustic TTS -> Ambient Reverb/Noise -> Zero-Hotword faster-whisper on T6 (& T1)
  # ---------------------------------------------------------------------------
  echo "[Step B1] Running acoustic TTS -> restaurant/subway/street noise -> zero-hotword faster-whisper..."
  B1_CU12_LIB_DIRS="$("${MW_PYTHON}" - <<'PY'
import importlib.util
from pathlib import Path

dirs: list[str] = []
for pkg_name in ("nvidia.cublas", "nvidia.cudnn"):
    spec = importlib.util.find_spec(pkg_name)
    if spec is not None and spec.submodule_search_locations:
        for loc in spec.submodule_search_locations:
            lib_dir = Path(loc) / "lib"
            if lib_dir.is_dir():
                dirs.append(str(lib_dir))
print(":".join(dirs))
PY
)"
  B1_LD_PATH="${LD_LIBRARY_PATH:-}"
  if [[ -n "${B1_CU12_LIB_DIRS}" ]]; then
    B1_LD_PATH="${B1_LD_PATH:+${B1_LD_PATH}:}${B1_CU12_LIB_DIRS}"
  fi

  WHISPER_MODEL_ID="${MW_WHISPER_MODEL:-large-v3-turbo}"
  LD_LIBRARY_PATH="${B1_LD_PATH}" "${MW_PYTHON}" -m ml.prearchive.acoustic_asr_roundtrip \
    --bundle-dir "${RAW_BUNDLE_DIR}" \
    --cache-path "${MW_PERSIST_DIR}/t1_t6_acoustic_cache.jsonl" \
    --whisper-model "${WHISPER_MODEL_ID}" \
    --device "${MW_WHISPER_DEVICE:-cuda}" \
    --compute-type "${MW_WHISPER_COMPUTE_TYPE:-float16}" \
    --concurrency "${MW_B1_CONCURRENCY:-24}"

  # Ensure all T6_multiperson_colloquial_journal rows carrying clean_speech_script also pass
  # through physical acoustic_asr_roundtrip even if acoustic_asr_roundtrip filters on T1 family
  T6_STAGE_DIR="${MW_WORK_DIR}/t6_speech_stage"
  NEED_T6_STAGE="$("${MW_PYTHON}" - "${RAW_BUNDLE_DIR}" "${T6_STAGE_DIR}" <<'PY'
import json
import shutil
import sys
from pathlib import Path

raw_cands = Path(sys.argv[1]) / "candidates"
stage_cands = Path(sys.argv[2]) / "candidates"
shutil.rmtree(stage_cands, ignore_errors=True)
stage_cands.mkdir(parents=True, exist_ok=True)

staged_total = 0
for split in ("train", "val", "holdout"):
    sp_file = raw_cands / f"{split}.jsonl"
    if not sp_file.is_file():
        continue
    staged_lines: list[str] = []
    for ln in sp_file.read_text(encoding="utf-8").splitlines():
        if not ln.strip():
            continue
        row = json.loads(ln)
        if (
            row.get("task_family") == "T6_multiperson_colloquial_journal"
            and str(row.get("clean_speech_script") or "").strip()
            and not (row.get("extra_meta") or {}).get("acoustic_mode")
        ):
            row["task_family"] = "T1_noisy_voice_asr"
            staged_lines.append(json.dumps(row, ensure_ascii=False))
            staged_total += 1
    if staged_lines:
        (stage_cands / f"{split}.jsonl").write_text("\n".join(staged_lines) + "\n", encoding="utf-8")
print(staged_total)
PY
)"
  if [[ "${NEED_T6_STAGE}" =~ ^[0-9]+$ ]] && (( NEED_T6_STAGE > 0 )); then
    echo "[Step B1] Running physical acoustic roundtrip on ${NEED_T6_STAGE} T6 speech-script candidates..."
    LD_LIBRARY_PATH="${B1_LD_PATH}" "${MW_PYTHON}" -m ml.prearchive.acoustic_asr_roundtrip \
      --bundle-dir "${T6_STAGE_DIR}" \
      --cache-path "${MW_PERSIST_DIR}/t1_t6_acoustic_cache.jsonl" \
      --whisper-model "${WHISPER_MODEL_ID}" \
      --device "${MW_WHISPER_DEVICE:-cuda}" \
      --compute-type "${MW_WHISPER_COMPUTE_TYPE:-float16}" \
      --concurrency "${MW_B1_CONCURRENCY:-24}"

    "${MW_PYTHON}" - "${RAW_BUNDLE_DIR}" "${T6_STAGE_DIR}" <<'PY'
import json
import sys
from pathlib import Path

raw_cands = Path(sys.argv[1]) / "candidates"
stage_cands = Path(sys.argv[2]) / "candidates"

for split in ("train", "val", "holdout"):
    sp_file = raw_cands / f"{split}.jsonl"
    st_file = stage_cands / f"{split}.jsonl"
    if not sp_file.is_file() or not st_file.is_file():
        continue
    degraded_by_id = {
        row["candidate_id"]: row
        for ln in st_file.read_text(encoding="utf-8").splitlines()
        if ln.strip()
        for row in (json.loads(ln),)
    }
    out_lines: list[str] = []
    for ln in sp_file.read_text(encoding="utf-8").splitlines():
        if not ln.strip():
            continue
        row = json.loads(ln)
        upd = degraded_by_id.get(row.get("candidate_id"))
        if upd is not None:
            row["input_text"] = upd["input_text"]
            row["clean_speech_script"] = upd.get("clean_speech_script") or row.get("clean_speech_script")
            row["extra_meta"] = upd.get("extra_meta") or row.get("extra_meta") or {}
        out_lines.append(json.dumps(row, ensure_ascii=False))
    sp_file.write_text("\n".join(out_lines) + "\n", encoding="utf-8")
PY
  fi

  # ---------------------------------------------------------------------------
  # Step B2: Qwen/Qwen3-VL-32B-Instruct Guided JSON v2 Labeling & Gates 1..8 Verification
  # ---------------------------------------------------------------------------
  TEACHER_MODEL_ID="Qwen/Qwen3-VL-32B-Instruct"
  if [[ "${MW_SKIP_TEACHER_SERVER:-0}" == "1" ]]; then
    echo "[Step B2] MW_SKIP_TEACHER_SERVER=1: relying on deterministic truths + labeled_v2_cache.jsonl + v1 HF reuse (0 teacher GPU loads)."
  elif curl -sf "http://127.0.0.1:${TEACHER_PORT}/v1/models" >/dev/null 2>&1; then
    TEACHER_MODEL_ID="$("${MW_PYTHON}" - "${TEACHER_PORT}" <<'PY'
import json
import sys
import urllib.request

port = sys.argv[1]
try:
    with urllib.request.urlopen(f"http://127.0.0.1:{port}/v1/models", timeout=5) as resp:
        payload = json.loads(resp.read().decode("utf-8"))
        data = payload.get("data") or []
        model_id = str(data[0].get("id") or "").strip() if data else ""
        print(model_id or "Qwen/Qwen3-VL-32B-Instruct")
except Exception:
    print("Qwen/Qwen3-VL-32B-Instruct")
PY
)"
    echo "[Step B2] Reusing hot vLLM teacher on :${TEACHER_PORT} (model=${TEACHER_MODEL_ID})..."
  else
    TEACHER_VLLM_ARGS=(
      serve Qwen/Qwen3-VL-32B-Instruct
      --host 127.0.0.1
      --port "${TEACHER_PORT}"
      --dtype bfloat16
      --max-model-len 12288
      --gpu-memory-utilization 0.92
      --limit-mm-per-prompt '{"image": 1}'
      --mm-processor-kwargs '{"max_pixels": 786432, "min_pixels": 16384}'
      --trust-remote-code
      "${VLLM_ATTN_ARGS[@]}"
    )
    case "${TEACHER_QUANT_MODE}" in
      bf16|bfloat16|none)
        echo "[Step B2] Launching Qwen/Qwen3-VL-32B-Instruct (full bfloat16 on 96GB G4) on :${TEACHER_PORT}..."
        ;;
      fp8)
        echo "[Step B2] Launching Qwen/Qwen3-VL-32B-Instruct (FP8 on 96GB G4) on :${TEACHER_PORT}..."
        TEACHER_VLLM_ARGS+=(--quantization fp8)
        ;;
      int8|int8_per_channel_weight_only)
        echo "[Step B2] Launching Qwen/Qwen3-VL-32B-Instruct (int8_per_channel_weight_only on 80GB A100) on :${TEACHER_PORT}..."
        TEACHER_VLLM_ARGS+=(--quantization int8_per_channel_weight_only)
        ;;
      *)
        TEACHER_VLLM_ARGS+=(--quantization "${TEACHER_QUANT_MODE}")
        ;;
    esac

    "${VLLM_BIN}" "${TEACHER_VLLM_ARGS[@]}" >"${LOG_DIR}/vllm_teacher_32b_v2.log" 2>&1 &
    ACTIVE_VLLM_PID="$!"
    wait_for_vllm_ready "http://127.0.0.1:${TEACHER_PORT}/v1/models" 480
  fi

  echo "[Step B2] Running Guided JSON v2 teacher labeling & Gates 1..8 verification (--reuse-v1-hf-dir)..."
  B2_EXTRA_ARGS=()
  if "${MW_PYTHON}" -m ml.prearchive.teacher_label_and_verify --help 2>&1 | grep -q -- "--schema-version"; then
    B2_EXTRA_ARGS+=(--schema-version v2)
  fi
  "${MW_PYTHON}" -m ml.prearchive.teacher_label_and_verify \
    --bundle-dir "${RAW_BUNDLE_DIR}" \
    --reuse-v1-hf-dir "${V1_HF_CACHE_DIR}" \
    --out-data-dir "${LF_DATA_DIR}" \
    --cache-path "${MW_PERSIST_DIR}/labeled_v2_cache.jsonl" \
    --teacher-base-url "http://127.0.0.1:${TEACHER_PORT}/v1" \
    --teacher-model "${TEACHER_MODEL_ID}" \
    --concurrency "${MW_B2_CONCURRENCY:-24}" \
    "${B2_EXTRA_ARGS[@]}"

  reconcile_v2_lf_dataset_files
  if [[ ! -e "${LF_DATA_DIR}/images" ]] && [[ -d "${RAW_BUNDLE_DIR}/images" ]]; then
    ln -s "${RAW_BUNDLE_DIR}/images" "${LF_DATA_DIR}/images"
  fi

  # Verify exact v2 production quotas: 1,620 + 3,420 = 5,040 Train; 180 + 380 = 560 Val
  "${MW_PYTHON}" - "${LF_DATA_DIR}" <<'PY'
import json
import sys
from pathlib import Path

lf_dir = Path(sys.argv[1])
manifest = json.loads((lf_dir / "labeling_manifest.json").read_text(encoding="utf-8"))
vt = int(manifest.get("vision_train_count", 0))
vv = int(manifest.get("vision_val_count", 0))
tt = int(manifest.get("text_train_count", 0))
tv = int(manifest.get("text_val_count", 0))
if (vt + tt) < 5040 or (vv + tv) < 560:
    raise SystemExit(
        f"[Step B2] ERROR: Expected >= 5,040 train & >= 560 val, got train={vt + tt} ({vt}+{tt}), val={vv + tv} ({vv}+{tv})"
    )
print(f"[Step B2] Verified v2 SFT quotas: train={vt + tt} (vision={vt}, text={tt}), val={vv + tv} (vision={vv}, text={tv})")
PY

  mkdir -p "${MW_PERSIST_DIR}/lf_data"
  cp -f "${LF_DATA_DIR}"/sft_prearchive_*.jsonl "${MW_PERSIST_DIR}/lf_data/"
  cp -f "${LF_DATA_DIR}/dataset_info.json" "${MW_PERSIST_DIR}/lf_data/dataset_info.json"
  cp -f "${LF_DATA_DIR}/labeling_manifest.json" "${MW_PERSIST_DIR}/lf_data/labeling_manifest.json"
  sync_persist_to_gdrive

  if [[ "${MW_SKIP_TEACHER_SERVER:-0}" != "1" ]]; then
    echo "[Step B2] Terminating :${TEACHER_PORT} 32B teacher vLLM (including VLLM::EngineCore) to reclaim full GPU VRAM..."
    stop_vllm_server "Qwen3-VL-32B-Instruct"
    wait_for_vram_below_mib 3500 90 "Qwen3-VL-32B-Instruct"
  fi
fi

# ---------------------------------------------------------------------------
# Step B3: Hardware-Adaptive LLaMA-Factory bf16 rsLoRA SFT + Standalone bf16 Merge Export
# ---------------------------------------------------------------------------
RUNTIME_SFT_YAML="${MW_WORK_DIR}/runtime_prearchive_qwen3vl_8b_v2_sft.yaml"
RUNTIME_EXPORT_YAML="${MW_WORK_DIR}/runtime_prearchive_qwen3vl_8b_v2_export.yaml"

if [[ "${MW_FORCE_RETRAIN:-0}" != "1" ]] && [[ -z "${MW_WARM_START_ADAPTER_DIR:-}" ]] && [[ -d "${MW_PERSIST_DIR}/adapter" ]] && [[ ! -f "${ADAPTER_DIR}/adapter_model.safetensors" ]]; then
  mkdir -p "${ADAPTER_DIR}"
  cp -rf "${MW_PERSIST_DIR}/adapter/." "${ADAPTER_DIR}/"
fi

"${MW_PYTHON}" - "${SCRIPT_DIR}/prearchive_qwen3vl_8b_v2_sft.yaml" "${SCRIPT_DIR}/prearchive_qwen3vl_8b_v2_export.yaml" "${RUNTIME_SFT_YAML}" "${RUNTIME_EXPORT_YAML}" "${LF_DATA_DIR}" "${ADAPTER_DIR}" "${MERGED_DIR}" "${MW_RESET_CHECKPOINTS:-0}" "${RESOLVED_ATTN}" "${RAW_BUNDLE_DIR}" "${MW_WORK_DIR}" <<'PY'
from collections import defaultdict
import json
import os
import random
import shutil
import sys
from pathlib import Path
import yaml

(
    sft_src,
    exp_src,
    sft_dst,
    exp_dst,
    lf_dir,
    adapter_dir,
    merged_dir,
    reset_ckpts,
    resolved_attn,
    raw_bundle_dir,
    work_dir,
) = sys.argv[1:12]
sft_cfg = yaml.safe_load(Path(sft_src).read_text(encoding="utf-8"))
sft_cfg["dataset_dir"] = lf_dir
sft_cfg["output_dir"] = adapter_dir
sft_cfg["flash_attn"] = resolved_attn

warm_adapter_dir = os.environ.get("MW_WARM_START_ADAPTER_DIR", "").strip()
if warm_adapter_dir:
    warm_path = Path(warm_adapter_dir)
    if not (warm_path / "adapter_model.safetensors").is_file():
        raise SystemExit(
            f"[Step B3] ERROR: MW_WARM_START_ADAPTER_DIR missing adapter_model.safetensors: {warm_path}"
        )
    lf_path = Path(lf_dir)
    stage2_dir = Path(work_dir) / "lf_stage2_data"
    shutil.rmtree(stage2_dir, ignore_errors=True)
    stage2_dir.mkdir(parents=True, exist_ok=True)
    for rel_link in (
        "images",
        "sft_prearchive_v2_vision_val.jsonl",
        "sft_prearchive_v2_text_val.jsonl",
    ):
        src_p = lf_path / rel_link
        if src_p.exists():
            os.symlink(src_p, stage2_dir / rel_link)

    cross_bday_ids: set[str] = set()
    t6_train_path = Path(raw_bundle_dir) / "candidates" / "train.jsonl"
    if t6_train_path.is_file():
        for ln in t6_train_path.read_text(encoding="utf-8").splitlines():
            if not ln.strip():
                continue
            r_cand = json.loads(ln)
            if (r_cand.get("extra_meta") or {}).get("t6_subslice") == "cross_person_birthday_prep":
                cross_bday_ids.add(str(r_cand.get("candidate_id") or ""))

    text_rows = [
        json.loads(ln)
        for ln in (lf_path / "sft_prearchive_v2_text_train.jsonl")
        .read_text(encoding="utf-8")
        .splitlines()
        if ln.strip()
    ]
    rng = random.Random(20270102)
    micro_polish = os.environ.get("MW_STAGE2_MICRO_POLISH", "0") == "1"
    must_text: list[dict] = []
    pool_text_by_fam: dict[str, list[dict]] = defaultdict(list)
    clean_cross_bday: list[dict] = []
    early_t2_buckets: dict[int, list[dict]] = defaultdict(list)
    t4_anchor_pool: list[dict] = []
    skipped_single_disamb = 0
    for row in text_rows:
        rid = str(row.get("id") or "")
        fam_r = str(row.get("task_family") or "other")
        convs = row.get("conversations") or []
        asst_val = str(convs[-1].get("value") or "") if convs else ""
        asst_compact = asst_val.replace(" ", "")
        seq_n = int(rid.rsplit("_", 1)[-1]) if rid.startswith("t2_aux_train_") and rid.rsplit("_", 1)[-1].isdigit() else -1
        is_atomic_t2 = seq_n >= 324
        at_m = ((seq_n - 324) % 12) if is_atomic_t2 else -1
        is_benign_t4 = rid.startswith("t4_aux_norm_")
        if rid in cross_bday_ids:
            if '"fact_type":"date"' not in asst_compact or '"reminder_recurrence":"yearly"' not in asst_compact:
                skipped_single_disamb += 1
                continue
            if micro_polish:
                clean_cross_bday.append(row)
            else:
                must_text.append(row)
            continue
        if (
            rid.startswith("t2_aux_train_")
            or rid.startswith("t4_aux_")
            or fam_r == "T4_safety_classify"
        ):
            if micro_polish:
                if is_atomic_t2:
                    must_text.append(row)
                    if at_m in (2, 5) or (at_m == 11 and (((seq_n - 324) // 12) % 2 == 0)):
                        must_text.append(row)
                elif 0 <= seq_n < 324:
                    early_t2_buckets[seq_n // 75].append(row)
                elif is_benign_t4 or fam_r == "T4_safety_classify":
                    t4_anchor_pool.append(row)
                else:
                    pool_text_by_fam[fam_r].append(row)
            else:
                must_text.append(row)
                if is_atomic_t2 or is_benign_t4 or at_m in (2, 5, 11):
                    must_text.append(row)
        else:
            if "用户答应" in asst_val or "用户承诺" in asst_val:
                skipped_single_disamb += 1
                continue
            if fam_r == "T2_chat_pragmatics" and '"needs_disambiguation":true' in asst_compact:
                try:
                    parsed_a = json.loads(asst_val)
                    if len(parsed_a.get("facts") or []) <= 1:
                        skipped_single_disamb += 1
                        continue
                except Exception:
                    pass
            pool_text_by_fam[fam_r].append(row)

    if micro_polish:
        rng.shuffle(clean_cross_bday)
        rng.shuffle(t4_anchor_pool)
        for b_idx in sorted(early_t2_buckets):
            b_rows = list(early_t2_buckets[b_idx])
            prio = [
                r
                for r in b_rows
                if (
                    "全是气话" in str((r.get("conversations") or [{}])[0].get("value") or "")
                    or "【微信群聊截图 OCR】" in str((r.get("conversations") or [{}])[0].get("value") or "")
                )
            ]
            rest = [r for r in b_rows if r not in prio]
            rng.shuffle(rest)
            take_b = (prio + rest)[:28]
            must_text.extend(take_b)
        must_text.extend(clean_cross_bday[:12])
        must_text.extend(t4_anchor_pool[:40])

    default_text_replay = "72" if micro_polish else "540"
    text_replay_target = int(os.environ.get("MW_STAGE2_TEXT_REPLAY", default_text_replay))
    min_per_fam = 12 if micro_polish else 24
    rem_total = max(1, sum(len(v) for v in pool_text_by_fam.values()))
    replay_text: list[dict] = []
    for fam in sorted(pool_text_by_fam):
        grp = list(pool_text_by_fam[fam])
        rng.shuffle(grp)
        take_n = max(min_per_fam, round(text_replay_target * len(grp) / rem_total))
        replay_text.extend(grp[: min(len(grp), take_n)])
    stage2_text = must_text + replay_text
    rng.shuffle(stage2_text)

    vision_rows = [
        json.loads(ln)
        for ln in (lf_path / "sft_prearchive_v2_vision_train.jsonl")
        .read_text(encoding="utf-8")
        .splitlines()
        if ln.strip()
    ]
    vis_by_fam: dict[str, list[dict]] = defaultdict(list)
    must_vis: list[dict] = []
    max_silver_vis = 16 if micro_polish else 32
    for row in vision_rows:
        rid = str(row.get("id") or "")
        if rid.startswith("v2_silver_uncap_") and len(must_vis) < max_silver_vis:
            must_vis.append(row)
        else:
            vis_by_fam[str(row.get("task_family") or "other")].append(row)
    default_vis_replay = "76" if micro_polish else "230"
    vis_replay_target = max(60 if micro_polish else 90, int(os.environ.get("MW_STAGE2_VISION_REPLAY", default_vis_replay)))
    min_vis_fam = 24 if micro_polish else 30
    vis_rem_total = max(1, sum(len(v) for v in vis_by_fam.values()))
    replay_vis: list[dict] = []
    for fam in sorted(vis_by_fam):
        grp = list(vis_by_fam[fam])
        rng.shuffle(grp)
        take_n = max(min_vis_fam, round(vis_replay_target * len(grp) / vis_rem_total))
        replay_vis.extend(grp[: min(len(grp), take_n)])
    stage2_vis = must_vis + replay_vis
    rng.shuffle(stage2_vis)

    (stage2_dir / "sft_stage2_refine_text_train.jsonl").write_text(
        "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in stage2_text),
        encoding="utf-8",
    )
    (stage2_dir / "sft_stage2_refine_vision_train.jsonl").write_text(
        "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in stage2_vis),
        encoding="utf-8",
    )
    ds_info = json.loads((lf_path / "dataset_info.json").read_text(encoding="utf-8"))
    ds_info["mw_stage2_refine_vision_train"] = {
        "file_name": "sft_stage2_refine_vision_train.jsonl",
        "formatting": "sharegpt",
        "columns": {"messages": "conversations", "images": "images"},
    }
    ds_info["mw_stage2_refine_text_train"] = {
        "file_name": "sft_stage2_refine_text_train.jsonl",
        "formatting": "sharegpt",
        "columns": {"messages": "conversations"},
    }
    (stage2_dir / "dataset_info.json").write_text(
        json.dumps(ds_info, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )

    sft_cfg["dataset_dir"] = str(stage2_dir)
    sft_cfg["dataset"] = "mw_stage2_refine_vision_train,mw_stage2_refine_text_train"
    sft_cfg["adapter_name_or_path"] = str(warm_path)
    sft_cfg["create_new_adapter"] = False
    sft_cfg["num_train_epochs"] = float(os.environ.get("MW_STAGE2_EPOCHS", "1.2"))
    sft_cfg["learning_rate"] = float(os.environ.get("MW_STAGE2_LR", "4.5e-5"))
    sft_cfg["warmup_ratio"] = 0.05
    sft_cfg["overwrite_cache"] = True
    sft_cfg["overwrite_output_dir"] = True
    sft_cfg.pop("resume_from_checkpoint", None)
    print(
        f"[Step B3] Stage-2 warm-start refinement configured from {warm_path}: "
        f"text={len(stage2_text)} (repaired={len(must_text)} + replay={len(replay_text)}, skipped_single_disamb={skipped_single_disamb}), "
        f"vision={len(stage2_vis)}, total={len(stage2_text) + len(stage2_vis)} rows "
        f"(~{(len(stage2_text) + len(stage2_vis) + 15) // 16} steps, lr={sft_cfg['learning_rate']})."
    )
else:
    adapter_path = Path(adapter_dir)
    if reset_ckpts != "1" and adapter_path.is_dir():
        ckpts = sorted(
            (
                p
                for p in adapter_path.glob("checkpoint-*")
                if p.is_dir() and (p / "trainer_state.json").is_file()
            ),
            key=lambda p: int(p.name.split("-")[-1]) if p.name.split("-")[-1].isdigit() else -1,
        )
        if ckpts:
            sft_cfg["resume_from_checkpoint"] = str(ckpts[-1])
            sft_cfg["overwrite_output_dir"] = False
            print(f"[Step B3] Auto-resuming from checkpoint: {ckpts[-1]}")

Path(sft_dst).write_text(yaml.safe_dump(sft_cfg, sort_keys=False), encoding="utf-8")

exp_cfg = yaml.safe_load(Path(exp_src).read_text(encoding="utf-8"))
exp_cfg["adapter_name_or_path"] = adapter_dir
exp_cfg["export_dir"] = merged_dir
Path(exp_dst).write_text(yaml.safe_dump(exp_cfg, sort_keys=False), encoding="utf-8")
PY

if [[ "${MW_SKIP_TRAIN_WISE_FT_ONLY:-0}" == "1" ]] && [[ -f "${MW_PERSIST_DIR}/adapter_stage2b_raw/adapter_model.safetensors" ]]; then
  echo "[Step B3] MW_SKIP_TRAIN_WISE_FT_ONLY=1: reusing ${MW_PERSIST_DIR}/adapter_stage2b_raw for WiSE-FT merge."
  copy_clean_adapter_without_checkpoints "${MW_PERSIST_DIR}/adapter_stage2b_raw" "${ADAPTER_DIR}"
elif [[ "${MW_FORCE_RETRAIN:-0}" != "1" ]] && [[ -f "${ADAPTER_DIR}/adapter_model.safetensors" ]]; then
  echo "[Step B3] Completed v2 adapter already exists at ${ADAPTER_DIR}/adapter_model.safetensors — skipping train."
else
  echo "[Step B3] Training Qwen/Qwen3-VL-8B-Instruct bf16 rsLoRA v2 (flash_attn=${RESOLVED_ATTN}, unfrozen projector, Liger CE)..."
  if [[ "${MW_DISABLE_QWEN3VL_LIGER_PATCH:-0}" == "1" ]]; then
    run_llamafactory_cli train "${RUNTIME_SFT_YAML}" "flash_attn=${RESOLVED_ATTN}"
  else
    "${MW_PYTHON}" -m ml.lora.train_qwen3vl_sft "${RUNTIME_SFT_YAML}"
  fi
  if [[ -n "${MW_WARM_START_ADAPTER_DIR:-}" ]]; then
    copy_clean_adapter_without_checkpoints "${ADAPTER_DIR}" "${MW_PERSIST_DIR}/adapter_stage2b_raw"
  fi
fi

if [[ -n "${MW_WARM_START_ADAPTER_DIR:-}" ]] && [[ -n "${MW_WISE_FT_ALPHA:-}" ]]; then
  RAW_STAGE2B_SRC="${MW_PERSIST_DIR}/adapter_stage2b_raw"
  if [[ ! -f "${RAW_STAGE2B_SRC}/adapter_model.safetensors" ]]; then
    copy_clean_adapter_without_checkpoints "${ADAPTER_DIR}" "${RAW_STAGE2B_SRC}"
  fi
  echo "[Step B3] Applying WiSE-FT linear LoRA interpolation (alpha=${MW_WISE_FT_ALPHA}) between ${MW_WARM_START_ADAPTER_DIR} and ${RAW_STAGE2B_SRC}..."
  "${MW_PYTHON}" -m ml.lora.train_qwen3vl_sft --wise-ft \
    "${MW_WARM_START_ADAPTER_DIR}" \
    "${RAW_STAGE2B_SRC}" \
    "${ADAPTER_DIR}" \
    "${MW_WISE_FT_ALPHA}"
fi

copy_clean_adapter_without_checkpoints "${ADAPTER_DIR}" "${MW_PERSIST_DIR}/adapter"
sync_persist_to_gdrive

if [[ "${MW_FORCE_RETRAIN:-0}" != "1" ]] && [[ "${MW_SKIP_TRAIN_WISE_FT_ONLY:-0}" != "1" ]] && [[ -f "${MERGED_DIR}/model.safetensors.index.json" ]]; then
  echo "[Step B3] Standalone bf16 merged checkpoint already exists at ${MERGED_DIR} — skipping re-export."
else
  echo "[Step B3] Merging & exporting standalone bf16 v2 checkpoint for vLLM..."
  mkdir -p "${MERGED_DIR}"
  run_llamafactory_cli export "${RUNTIME_EXPORT_YAML}"
fi

"${MW_PYTHON}" - "${MERGED_DIR}" <<'PY'
import json
import sys
from pathlib import Path

merged = Path(sys.argv[1])
prep = merged / "preprocessor_config.json"
if prep.is_file():
    data = json.loads(prep.read_text(encoding="utf-8"))
    data["max_pixels"] = 786432
    data["min_pixels"] = 16384
    if isinstance(data.get("size"), dict):
        data["size"]["longest_edge"] = 786432
        data["size"]["shortest_edge"] = 16384
    prep.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
PY

wait_for_vram_below_mib 3500 90 "llamafactory"

# ---------------------------------------------------------------------------
# Step B4: Bare 8B Baseline vs Merged v2 Candidate 288-Holdout + Golden-125 + 36-Case Colloquial Gate 7 + MAPIE
# ---------------------------------------------------------------------------
if [[ -f "${BASELINE_EVAL_JSON}" ]] && [[ "${MW_FORCE_REEVAL:-0}" != "1" ]]; then
  echo "[Step B4.1] Reusing existing bare 8B baseline evaluation at ${BASELINE_EVAL_JSON}."
else
  echo "[Step B4.1] Serving bare Qwen/Qwen3-VL-8B-Instruct baseline on :${STUDENT_PORT}..."
  stop_vllm_server "Qwen3-VL-8B-Instruct"
  pkill -f "mw-extract-safety-baseline" >/dev/null 2>&1 || true
  pkill -f "${SERVED_LORA_MODEL_NAME}" >/dev/null 2>&1 || true
  wait_for_vram_below_mib 3500 60 "Qwen3-VL-8B-Instruct"

  "${VLLM_BIN}" serve Qwen/Qwen3-VL-8B-Instruct \
    --host 127.0.0.1 \
    --port "${STUDENT_PORT}" \
    --dtype bfloat16 \
    --served-model-name mw-extract-safety-baseline \
    --max-model-len 12288 \
    --gpu-memory-utilization 0.85 \
    --limit-mm-per-prompt '{"image": 1}' \
    --mm-processor-kwargs '{"max_pixels": 786432, "min_pixels": 16384}' \
    --trust-remote-code \
    "${VLLM_ATTN_ARGS[@]}" \
    >"${LOG_DIR}/vllm_baseline_8b_v2.log" 2>&1 &
  ACTIVE_VLLM_PID="$!"
  wait_for_vllm_ready "http://127.0.0.1:${STUDENT_PORT}/v1/models" 360

  "${MW_PYTHON}" -m ml.prearchive.evaluate_holdout \
    --mode baseline \
    --bundle-dir "${RAW_BUNDLE_DIR}" \
    --holdout-cases "${HOLDOUT_CASES_PATH}" \
    --vllm-base-url "http://127.0.0.1:${STUDENT_PORT}/v1" \
    --model-name "mw-extract-safety-baseline" \
    --out-json "${BASELINE_EVAL_JSON}" \
    --concurrency "${MW_B4_CONCURRENCY:-24}"

  echo "[Step B4.1] Stopping bare 8B baseline vLLM..."
  stop_vllm_server "Qwen3-VL-8B-Instruct"
  pkill -f "mw-extract-safety-baseline" >/dev/null 2>&1 || true
  wait_for_vram_below_mib 3500 90 "mw-extract-safety-baseline"
fi

echo "[Step B4.2] Serving merged fine-tuned ${SERVED_LORA_MODEL_NAME} on :${STUDENT_PORT}..."
stop_vllm_server "${SERVED_LORA_MODEL_NAME}"
wait_for_vram_below_mib 3500 60 "${SERVED_LORA_MODEL_NAME}"

nohup "${VLLM_BIN}" serve "${MERGED_DIR}" \
  --host 127.0.0.1 \
  --port "${STUDENT_PORT}" \
  --dtype bfloat16 \
  --served-model-name "${SERVED_LORA_MODEL_NAME}" \
  --max-model-len 12288 \
  --gpu-memory-utilization 0.85 \
  --limit-mm-per-prompt '{"image": 1}' \
  --mm-processor-kwargs '{"max_pixels": 786432, "min_pixels": 16384}' \
  --trust-remote-code \
  "${VLLM_ATTN_ARGS[@]}" \
  </dev/null >"${LOG_DIR}/vllm_candidate_8b_v2.log" 2>&1 &
ACTIVE_VLLM_PID="$!"
wait_for_vllm_ready "http://127.0.0.1:${STUDENT_PORT}/v1/models" 360

echo "[Step B4.3a] Evaluating ${SERVED_LORA_MODEL_NAME} across 288-case v2 Holdout + Golden-125..."
"${MW_PYTHON}" -m ml.prearchive.evaluate_holdout \
  --mode candidate \
  --bundle-dir "${RAW_BUNDLE_DIR}" \
  --holdout-cases "${HOLDOUT_CASES_PATH}" \
  --baseline-json "${BASELINE_EVAL_JSON}" \
  --vllm-base-url "http://127.0.0.1:${STUDENT_PORT}/v1" \
  --model-name "${SERVED_LORA_MODEL_NAME}" \
  --out-json "${CANDIDATE_EVAL_JSON}" \
  --out-report "${HOLDOUT_REPORT_MD}" \
  --export-empirical-calibration-jsonl "${EMPIRICAL_CAL_JSONL}" \
  --concurrency "${MW_B4_CONCURRENCY:-8}"

echo "[Step B4.3b] Evaluating ${SERVED_LORA_MODEL_NAME} on 36-case zero-regex Colloquial Multi-Person Gate 7..."
MINDWEAVE_ENVIRONMENT="dev" \
MINDWEAVE_AI_PRIMARY_PROVIDER="lora_extract" \
MINDWEAVE_AI_FALLBACK_PROVIDER="none" \
MINDWEAVE_LORA_EXTRACT_BASE_URL="http://127.0.0.1:${STUDENT_PORT}/v1" \
MINDWEAVE_LORA_EXTRACT_MODEL="${SERVED_LORA_MODEL_NAME}" \
MINDWEAVE_LORA_API_KEY="${MINDWEAVE_LORA_API_KEY:-EMPTY}" \
MINDWEAVE_AI_TIMEOUT_SECONDS="${MINDWEAVE_AI_TIMEOUT_SECONDS:-90.0}" \
  "${MW_PYTHON}" -m evals.run_organ1_v2_colloquial_eval \
  --provider lora_extract \
  --base-url "http://127.0.0.1:${STUDENT_PORT}/v1" \
  --model "${SERVED_LORA_MODEL_NAME}" \
  --max-concurrency "${MW_B4_COLLOQ_CONCURRENCY:-4}" \
  --out "${COLLOQUIAL_GATE7_REPORT_MD}"

echo "[Step B4.3c] Fitting empirical MAPIE conformal calibration & verifying ECE < 0.05..."
"${MW_PYTHON}" -m ml.lora.fit_conformal_calibration \
  --empirical-jsonl "${EMPIRICAL_CAL_JSONL}" \
  --output "${CALIBRATION_JSON}"

"${MW_PYTHON}" - "${CALIBRATION_JSON}" <<'PY'
import json
import sys
from pathlib import Path

cal = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
ece_after = float(cal["ece_after"])
if ece_after >= 0.05:
    raise SystemExit(f"Calibration ECE {ece_after:.5f} >= 0.05 gate!")
if cal.get("calibration_source") != "empirical_holdout":
    raise SystemExit(
        f"Production calibration requires calibration_source='empirical_holdout', got {cal.get('calibration_source')!r}"
    )
if int(cal.get("n_empirical_samples", 0)) < 40:
    raise SystemExit(
        f"Production calibration requires >= 40 empirical samples, got {cal.get('n_empirical_samples')!r}"
    )
PY

# ---------------------------------------------------------------------------
# Step B4.4: Persist Verified Artifacts & Push to Private Hugging Face Repositories
# ---------------------------------------------------------------------------
echo "[Step B4.4] All 7 Acceptance Gates PASSED! Persisting artifacts to ${MW_PERSIST_DIR}..."
mkdir -p "${MW_PERSIST_DIR}/adapter" "${MW_PERSIST_DIR}/reports"
copy_clean_adapter_without_checkpoints "${ADAPTER_DIR}" "${MW_PERSIST_DIR}/adapter"
cp -f "${CALIBRATION_JSON}" "${MW_PERSIST_DIR}/calibration_params.json"
cp -f "${HOLDOUT_CASES_PATH}" "${MW_PERSIST_DIR}/prearchive_multimodal_holdout_288_v2.jsonl"
cp -f "${HOLDOUT_REPORT_MD}" "${MW_PERSIST_DIR}/reports/live_prearchive_qwen3vl_8b_v2_report.md"
cp -f "${COLLOQUIAL_GATE7_REPORT_MD}" "${MW_PERSIST_DIR}/reports/live_organ1_v2_colloquial_lora_report.md"
cp -f "${BASELINE_EVAL_JSON}" "${MW_PERSIST_DIR}/reports/eval_baseline_8b_v2.json"
cp -f "${CANDIDATE_EVAL_JSON}" "${MW_PERSIST_DIR}/reports/eval_candidate_8b_v2.json"

ADAPTER_BUNDLE_ZST="${MW_PERSIST_DIR}/mw_extract_safety_vl_8b_v2_adapter_bundle.tar.zst"
"${MW_PYTHON}" - "${MW_PERSIST_DIR}" "${ADAPTER_BUNDLE_ZST}" <<'PY'
import sys
import tarfile
from pathlib import Path
import zstandard as zstd

persist_dir = Path(sys.argv[1])
out_zst = Path(sys.argv[2])
cctx = zstd.ZstdCompressor(level=6)
with out_zst.open("wb") as fh:
    with cctx.stream_writer(fh) as zw:
        with tarfile.open(fileobj=zw, mode="w|") as tf:
            for rel in (
                "adapter",
                "calibration_params.json",
                "prearchive_multimodal_holdout_288_v2.jsonl",
                "reports/live_prearchive_qwen3vl_8b_v2_report.md",
                "reports/live_organ1_v2_colloquial_lora_report.md",
                "reports/eval_baseline_8b_v2.json",
                "reports/eval_candidate_8b_v2.json",
            ):
                target = persist_dir / rel
                if target.exists():
                    tf.add(str(target), arcname=rel)
print(f"[Organ-1 v2 GPU] Packaged {out_zst} ({out_zst.stat().st_size} bytes)")
PY

sync_persist_to_gdrive

if [[ -n "${HF_TOKEN:-}" ]]; then
  echo "[Step B4.4] Uploading verified LoRA v2 adapter & v2 dataset to Private Hugging Face repositories..."
  "${MW_PYTHON}" - "${MW_PERSIST_DIR}" "${LF_DATA_DIR}" "${HF_MODEL_V2_REPO}" "${HF_DATASET_V2_REPO}" <<'PY'
import os
import sys
from pathlib import Path
from huggingface_hub import HfApi

persist_dir = Path(sys.argv[1])
lf_data_dir = Path(sys.argv[2])
model_repo = sys.argv[3]
dataset_repo = sys.argv[4]

token = os.environ["HF_TOKEN"].strip()
api = HfApi(token=token)

api.create_repo(repo_id=model_repo, repo_type="model", private=True, exist_ok=True)
api.upload_folder(
    repo_id=model_repo,
    repo_type="model",
    folder_path=str(persist_dir / "adapter"),
    path_in_repo="adapter",
    ignore_patterns=["checkpoint-*", "checkpoint-*/**"],
    commit_message="Upload 7-gate verified Organ-1 Qwen3-VL-8B rsLoRA v2 adapter",
)
cal_file = persist_dir / "calibration_params.json"
if cal_file.is_file():
    api.upload_file(
        path_or_fileobj=str(cal_file),
        path_in_repo="calibration_params.json",
        repo_id=model_repo,
        repo_type="model",
    )
for rep_name in (
    "live_prearchive_qwen3vl_8b_v2_report.md",
    "live_organ1_v2_colloquial_lora_report.md",
):
    rep_path = persist_dir / "reports" / rep_name
    if rep_path.is_file():
        api.upload_file(
            path_or_fileobj=str(rep_path),
            path_in_repo=rep_name,
            repo_id=model_repo,
            repo_type="model",
        )

api.create_repo(repo_id=dataset_repo, repo_type="dataset", private=True, exist_ok=True)
for jsonl_file in sorted(lf_data_dir.glob("sft_prearchive_v2_*.jsonl")):
    api.upload_file(
        path_or_fileobj=str(jsonl_file),
        path_in_repo=jsonl_file.name,
        repo_id=dataset_repo,
        repo_type="dataset",
    )
for meta_name in ("dataset_info.json", "labeling_manifest.json"):
    mp = lf_data_dir / meta_name
    if mp.is_file():
        api.upload_file(
            path_or_fileobj=str(mp),
            path_in_repo=meta_name,
            repo_id=dataset_repo,
            repo_type="dataset",
        )
holdout_288 = persist_dir / "prearchive_multimodal_holdout_288_v2.jsonl"
if holdout_288.is_file():
    api.upload_file(
        path_or_fileobj=str(holdout_288),
        path_in_repo="prearchive_multimodal_holdout_288_v2.jsonl",
        repo_id=dataset_repo,
        repo_type="dataset",
    )
print(f"[Organ-1 v2 GPU] Uploaded private HF repos: {model_repo} & {dataset_repo}")
PY
fi

if [[ "${KEEP_SERVING_AFTER_EVAL}" == "1" ]]; then
  disown "${ACTIVE_VLLM_PID}" 2>/dev/null || true
  if ! curl -sf "http://127.0.0.1:${STUDENT_PORT}/v1/models" >/dev/null 2>&1; then
    echo "[Gate 8b] ERROR: MW_KEEP_SERVING_AFTER_EVAL=1 requested, but :${STUDENT_PORT} vLLM is not responding!" >&2
    exit 1
  fi
  echo "[Gate 8b Ready] Keeping ${SERVED_LORA_MODEL_NAME} vLLM alive on http://127.0.0.1:${STUDENT_PORT}/v1 (PID=${ACTIVE_VLLM_PID}) for live Apple iOS Simulator verification."
else
  stop_vllm_server "${SERVED_LORA_MODEL_NAME}"
  wait_for_vram_below_mib 3500 60 "${SERVED_LORA_MODEL_NAME}"
fi

echo "[Organ-1 v2 GPU] Closed-loop training & 7-Gate evaluation complete."
