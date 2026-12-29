#!/usr/bin/env bash
# MindWeave Phase B (A100 80GB) Zero-API Multimodal Pre-Archive VLM-LoRA Closed-Loop Runner
# Steps:
#   B1: Acoustic TTS -> room reverb / restaurant & subway noise -> zero-hotword GPU faster-whisper
#   B2: vLLM 0.28.0 int8_per_channel_weight_only Qwen3-VL-32B-Instruct teacher + 7-gate filtering
#   B3: LLaMA-Factory full bf16 Qwen3-VL-8B-Instruct SFT (unfrozen projector) + bf16 merge export
#   B4: Bare 8B baseline vs merged fine-tuned 8B 240-case holdout + 125-case golden Organ-1/L2 eval
#       + MAPIE conformal calibration + persistent bundle & Private Hugging Face push ($HF_TOKEN)
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/../.." && pwd)"

export HF_HOME="${HF_HOME:-/mnt/local-scratch/hf_cache}"
export PYTHONPATH="${REPO_ROOT}/src:${REPO_ROOT}${PYTHONPATH:+:${PYTHONPATH}}"
export PYTORCH_CUDA_ALLOC_CONF="${PYTORCH_CUDA_ALLOC_CONF:-expandable_segments:True}"

MW_PYTHON="${MW_PYTHON:-/usr/bin/python3}"
if [[ ! -x "${MW_PYTHON}" ]]; then
  MW_PYTHON="$(command -v python3)"
fi
VLLM_BIN="${MW_VLLM_BIN:-/usr/local/bin/vllm}"
if [[ ! -x "${VLLM_BIN}" ]]; then
  VLLM_BIN="$(command -v vllm || echo vllm)"
fi
LF_CLI_BIN="${MW_LF_CLI_BIN:-/usr/local/bin/llamafactory-cli}"
if [[ ! -x "${LF_CLI_BIN}" ]]; then
  LF_CLI_BIN="$(command -v llamafactory-cli || echo llamafactory-cli)"
fi

MW_WORK_DIR="${MW_WORK_DIR:-/mnt/local-scratch/mw_work}"
MW_PERSIST_DIR="${MW_PERSIST_DIR:-/mnt/local-scratch/mw_persist/prearchive-vl-v1}"
GDRIVE_PERSIST_DIR="${MW_GDRIVE_PERSIST_DIR:-/content/drive/MyDrive/mindweave-artifacts/prearchive-vl-v1}"

RAW_BUNDLE_ARCHIVE="${MW_PREARCHIVE_BUNDLE_PATH:-${MW_WORK_DIR}/prearchive_raw_bundle.tar.zst}"
RAW_BUNDLE_DIR="${MW_WORK_DIR}/raw_bundle"
LF_DATA_DIR="${MW_WORK_DIR}/lf_data"
ADAPTER_DIR="${MW_WORK_DIR}/checkpoints/mw-extract-safety-qwen3vl-8b-lora"
MERGED_DIR="${MW_WORK_DIR}/merged/mw-extract-safety-qwen3vl-8b-merged"
LOG_DIR="${MW_WORK_DIR}/logs"

HOLDOUT_CASES_PATH="${REPO_ROOT}/evals/cases/prearchive_multimodal_holdout_240.jsonl"
HOLDOUT_REPORT_MD="${REPO_ROOT}/evals/reports/live_prearchive_qwen3vl_8b_report.md"
CALIBRATION_JSON="${REPO_ROOT}/src/mindweave/modules/capture/domain/calibration_params.json"
BASELINE_EVAL_JSON="${MW_WORK_DIR}/eval_baseline_8b.json"
CANDIDATE_EVAL_JSON="${MW_WORK_DIR}/eval_candidate_8b.json"

TEACHER_PORT="${MW_TEACHER_PORT:-18008}"
STUDENT_PORT="${MW_STUDENT_PORT:-8008}"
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
  if [[ "${KEEP_SERVING_AFTER_EVAL}" != "1" ]] && [[ -n "${ACTIVE_VLLM_PID}" ]]; then
    stop_vllm_server
  fi
}
trap cleanup_on_exit EXIT

wait_for_vllm_ready() {
  local url="$1"
  local timeout_s="${2:-360}"
  local elapsed=0
  while (( elapsed < timeout_s )); do
    if curl -sf "${url}" >/dev/null 2>&1; then
      echo "[MindWeave A100] vLLM ready at ${url} (${elapsed}s)."
      return 0
    fi
    sleep 3
    elapsed=$(( elapsed + 3 ))
  done
  echo "[MindWeave A100] ERROR: Timed out after ${timeout_s}s waiting for ${url}" >&2
  return 1
}

wait_for_vram_below_mib() {
  local target_mib="${1:-3000}"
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
      echo "[MindWeave A100] GPU VRAM clear (${used_mib} MiB < ${target_mib} MiB)."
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
  echo "[MindWeave A100] ERROR: GPU VRAM remained >= ${target_mib} MiB after ${timeout_s}s." >&2
  nvidia-smi >&2 || true
  return 1
}

mkdir -p "${MW_WORK_DIR}" "${MW_PERSIST_DIR}" "${RAW_BUNDLE_DIR}" "${LF_DATA_DIR}" "${LOG_DIR}"

echo "[MindWeave A100] Checking GPU hardware..."
if command -v nvidia-smi >/dev/null 2>&1; then
  nvidia-smi --query-gpu=name,memory.total,memory.used --format=csv,noheader
fi

echo "[MindWeave A100] Verifying pure-Python helper wheels (preserving existing CUDA/vLLM/LLaMA-Factory)..."
"${MW_PYTHON}" - <<'PY'
import ctypes
import importlib.util
import subprocess
import sys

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
    ("huggingface_hub", "huggingface_hub>=0.26.0"),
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
    print(f"[MindWeave A100] Installing missing helper wheels: {missing}")
    subprocess.check_call([sys.executable, "-m", "pip", "install", "--quiet", *missing])
PY

# ---------------------------------------------------------------------------
# Step B0: Unpack prearchive_raw_bundle.tar.zst
# ---------------------------------------------------------------------------
if [[ ! -f "${RAW_BUNDLE_DIR}/bundle_manifest.json" ]]; then
  if [[ ! -f "${RAW_BUNDLE_ARCHIVE}" ]]; then
    echo "[MindWeave A100] ERROR: Missing raw bundle archive at ${RAW_BUNDLE_ARCHIVE}" >&2
    exit 1
  fi
  echo "[Step B0] Unpacking ${RAW_BUNDLE_ARCHIVE} into ${RAW_BUNDLE_DIR}..."
  "${MW_PYTHON}" - "${RAW_BUNDLE_ARCHIVE}" "${RAW_BUNDLE_DIR}" <<'PY'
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

# ---------------------------------------------------------------------------
# Step B1 & Step B2 Fast-Skip Check (if complete 4,700-row SFT dataset exists)
# ---------------------------------------------------------------------------
if [[ ! -f "${LF_DATA_DIR}/labeling_manifest.json" ]] && [[ -f "${MW_PERSIST_DIR}/lf_data/labeling_manifest.json" ]]; then
  cp -f "${MW_PERSIST_DIR}/lf_data/"* "${LF_DATA_DIR}/"
fi
if [[ ! -e "${LF_DATA_DIR}/images" ]] && [[ -d "${RAW_BUNDLE_DIR}/images" ]]; then
  ln -s "${RAW_BUNDLE_DIR}/images" "${LF_DATA_DIR}/images"
fi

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
    "sft_prearchive_vision_train.jsonl": ("vision_train_count", 1620),
    "sft_prearchive_vision_val.jsonl": ("vision_val_count", 180),
    "sft_prearchive_text_train.jsonl": ("text_train_count", 2610),
    "sft_prearchive_text_val.jsonl": ("text_val_count", 290),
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
  echo "[Step B1 & B2] Complete 4,700-row SFT dataset verified at ${LF_DATA_DIR} — fast-skipping B1 & B2."
  stop_vllm_server "Qwen3-VL-32B-Instruct"
  wait_for_vram_below_mib 3000 60 "Qwen3-VL-32B-Instruct"
else
  # ---------------------------------------------------------------------------
  # Step B1: GPU Acoustic TTS -> Ambient Reverb/Noise -> Zero-Hotword faster-whisper
  # ---------------------------------------------------------------------------
  echo "[Step B1] Running acoustic TTS -> restaurant/subway noise -> zero-hotword faster-whisper..."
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
  LD_LIBRARY_PATH="${B1_LD_PATH}" "${MW_PYTHON}" -m ml.prearchive.acoustic_asr_roundtrip \
    --bundle-dir "${RAW_BUNDLE_DIR}" \
    --cache-path "${MW_PERSIST_DIR}/t1_acoustic_cache.jsonl" \
    --whisper-model "Systran/faster-whisper-medium" \
    --device "${MW_WHISPER_DEVICE:-cuda}" \
    --compute-type "${MW_WHISPER_COMPUTE_TYPE:-float16}" \
    --concurrency "${MW_B1_CONCURRENCY:-24}"

  # ---------------------------------------------------------------------------
  # Step B2: Qwen3-VL-32B-Instruct Teacher Labeling & 7-Gate Verification
  # ---------------------------------------------------------------------------
  TEACHER_MODEL_ID="Qwen/Qwen3-VL-32B-Instruct"
  if curl -sf http://127.0.0.1:18008/v1/models >/dev/null 2>&1; then
    TEACHER_PORT=18008
    TEACHER_MODEL_ID="$("${MW_PYTHON}" - <<'PY'
import json
import urllib.request

try:
    with urllib.request.urlopen("http://127.0.0.1:18008/v1/models", timeout=5) as resp:
        payload = json.loads(resp.read().decode("utf-8"))
        data = payload.get("data") or []
        model_id = str(data[0].get("id") or "").strip() if data else ""
        print(model_id or "Qwen/Qwen3-VL-32B-Instruct")
except Exception:
    print("Qwen/Qwen3-VL-32B-Instruct")
PY
)"
    echo "[Step B2] Reusing hot vLLM server on :18008 (model=${TEACHER_MODEL_ID})..."
  else
    echo "[Step B2] Launching Qwen/Qwen3-VL-32B-Instruct (int8_per_channel_weight_only) on :${TEACHER_PORT}..."
    "${VLLM_BIN}" serve Qwen/Qwen3-VL-32B-Instruct \
      --host 127.0.0.1 \
      --port "${TEACHER_PORT}" \
      --dtype bfloat16 \
      --quantization int8_per_channel_weight_only \
      --max-model-len 8192 \
      --gpu-memory-utilization 0.90 \
      --limit-mm-per-prompt '{"image": 1}' \
      --mm-processor-kwargs '{"max_pixels": 786432, "min_pixels": 16384}' \
      --trust-remote-code \
      >"${LOG_DIR}/vllm_teacher_32b.log" 2>&1 &
    ACTIVE_VLLM_PID="$!"
    wait_for_vllm_ready "http://127.0.0.1:${TEACHER_PORT}/v1/models" 480
  fi

  echo "[Step B2] Running Best-of-3 teacher labeling & Gates 1..7 truth verification..."
  "${MW_PYTHON}" -m ml.prearchive.teacher_label_and_verify \
    --bundle-dir "${RAW_BUNDLE_DIR}" \
    --out-data-dir "${LF_DATA_DIR}" \
    --cache-path "${MW_PERSIST_DIR}/labeled_cache.jsonl" \
    --teacher-base-url "http://127.0.0.1:${TEACHER_PORT}/v1" \
    --teacher-model "${TEACHER_MODEL_ID}" \
    --concurrency "${MW_B2_CONCURRENCY:-24}"

  mkdir -p "${MW_PERSIST_DIR}/lf_data"
  cp -f "${LF_DATA_DIR}"/sft_prearchive_*.jsonl "${MW_PERSIST_DIR}/lf_data/"
  cp -f "${LF_DATA_DIR}/dataset_info.json" "${MW_PERSIST_DIR}/lf_data/dataset_info.json"
  cp -f "${LF_DATA_DIR}/labeling_manifest.json" "${MW_PERSIST_DIR}/lf_data/labeling_manifest.json"

  echo "[Step B2] Terminating :${TEACHER_PORT} 32B teacher vLLM (including VLLM::EngineCore) to reclaim full 80 GiB VRAM..."
  stop_vllm_server "Qwen3-VL-32B-Instruct"
  wait_for_vram_below_mib 3000 90 "Qwen3-VL-32B-Instruct"
fi

# ---------------------------------------------------------------------------
# Step B3: LLaMA-Factory Full bf16 LoRA SFT + Standalone bf16 Merge Export
# ---------------------------------------------------------------------------
RUNTIME_SFT_YAML="${MW_WORK_DIR}/runtime_prearchive_qwen3vl_8b_sft.yaml"
RUNTIME_EXPORT_YAML="${MW_WORK_DIR}/runtime_prearchive_qwen3vl_8b_export.yaml"

"${MW_PYTHON}" - "${SCRIPT_DIR}/prearchive_qwen3vl_8b_sft.yaml" "${SCRIPT_DIR}/prearchive_qwen3vl_8b_export.yaml" "${RUNTIME_SFT_YAML}" "${RUNTIME_EXPORT_YAML}" "${LF_DATA_DIR}" "${ADAPTER_DIR}" "${MERGED_DIR}" "${MW_RESET_CHECKPOINTS:-0}" <<'PY'
import sys
from pathlib import Path
import yaml

sft_src, exp_src, sft_dst, exp_dst, lf_dir, adapter_dir, merged_dir, reset_ckpts = sys.argv[1:9]
sft_cfg = yaml.safe_load(Path(sft_src).read_text(encoding="utf-8"))
sft_cfg["dataset_dir"] = lf_dir
sft_cfg["output_dir"] = adapter_dir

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

if [[ "${MW_FORCE_RETRAIN:-0}" != "1" ]] && [[ -f "${ADAPTER_DIR}/adapter_model.safetensors" ]]; then
  echo "[Step B3] Completed adapter already exists at ${ADAPTER_DIR}/adapter_model.safetensors — skipping train."
else
  echo "[Step B3] Training Qwen/Qwen3-VL-8B-Instruct bf16 LoRA + unfrozen multimodal projector..."
  if [[ "${MW_DISABLE_QWEN3VL_LIGER_PATCH:-0}" == "1" ]]; then
    "${LF_CLI_BIN}" train "${RUNTIME_SFT_YAML}"
  else
    "${MW_PYTHON}" -m ml.lora.train_qwen3vl_sft "${RUNTIME_SFT_YAML}"
  fi
fi

mkdir -p "${MW_PERSIST_DIR}/adapter"
cp -rf "${ADAPTER_DIR}/." "${MW_PERSIST_DIR}/adapter/"

echo "[Step B3] Merging & exporting standalone bf16 checkpoint for vLLM..."
mkdir -p "${MERGED_DIR}"
"${LF_CLI_BIN}" export "${RUNTIME_EXPORT_YAML}"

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

wait_for_vram_below_mib 3000 90 "llamafactory"

# ---------------------------------------------------------------------------
# Step B4: Bare 8B Baseline vs Merged Candidate 240-Holdout + 125-Golden + MAPIE Calibration
# ---------------------------------------------------------------------------
echo "[Step B4.1] Serving bare Qwen/Qwen3-VL-8B-Instruct baseline on :${STUDENT_PORT}..."
stop_vllm_server "Qwen3-VL-8B-Instruct"
pkill -f "mw-extract-safety-baseline" >/dev/null 2>&1 || true
pkill -f "mw-extract-safety-lora" >/dev/null 2>&1 || true
wait_for_vram_below_mib 3000 60 "Qwen3-VL-8B-Instruct"

"${VLLM_BIN}" serve Qwen/Qwen3-VL-8B-Instruct \
  --host 127.0.0.1 \
  --port "${STUDENT_PORT}" \
  --dtype bfloat16 \
  --served-model-name mw-extract-safety-baseline \
  --max-model-len 8192 \
  --gpu-memory-utilization 0.85 \
  --limit-mm-per-prompt '{"image": 1}' \
  --mm-processor-kwargs '{"max_pixels": 786432, "min_pixels": 16384}' \
  --trust-remote-code \
  >"${LOG_DIR}/vllm_baseline_8b.log" 2>&1 &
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
wait_for_vram_below_mib 3000 90 "mw-extract-safety-baseline"

echo "[Step B4.2] Serving merged fine-tuned mw-extract-safety-lora on :${STUDENT_PORT}..."
"${VLLM_BIN}" serve "${MERGED_DIR}" \
  --host 127.0.0.1 \
  --port "${STUDENT_PORT}" \
  --dtype bfloat16 \
  --served-model-name mw-extract-safety-lora \
  --max-model-len 8192 \
  --gpu-memory-utilization 0.85 \
  --limit-mm-per-prompt '{"image": 1}' \
  --mm-processor-kwargs '{"max_pixels": 786432, "min_pixels": 16384}' \
  --trust-remote-code \
  >"${LOG_DIR}/vllm_candidate_8b.log" 2>&1 &
ACTIVE_VLLM_PID="$!"
wait_for_vllm_ready "http://127.0.0.1:${STUDENT_PORT}/v1/models" 360

EMPIRICAL_CAL_JSONL="${MW_WORK_DIR}/empirical_calibration_pairs.jsonl"

echo "[Step B4.3] Evaluating merged candidate across all 6 Spec Section-7 gates + 125 golden benchmark..."
"${MW_PYTHON}" -m ml.prearchive.evaluate_holdout \
  --mode candidate \
  --bundle-dir "${RAW_BUNDLE_DIR}" \
  --holdout-cases "${HOLDOUT_CASES_PATH}" \
  --baseline-json "${BASELINE_EVAL_JSON}" \
  --vllm-base-url "http://127.0.0.1:${STUDENT_PORT}/v1" \
  --model-name "mw-extract-safety-lora" \
  --out-json "${CANDIDATE_EVAL_JSON}" \
  --out-report "${HOLDOUT_REPORT_MD}" \
  --export-empirical-calibration-jsonl "${EMPIRICAL_CAL_JSONL}" \
  --concurrency "${MW_B4_CONCURRENCY:-24}"

echo "[Step B4.3] Fitting empirical MAPIE conformal calibration & verifying ECE < 0.05..."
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
# Step B4.4: Persist Verified Artifacts & Optional Private Hugging Face Push
# ---------------------------------------------------------------------------
echo "[Step B4.4] All 6 Acceptance Gates PASSED! Persisting artifacts to ${MW_PERSIST_DIR}..."
mkdir -p "${MW_PERSIST_DIR}/adapter" "${MW_PERSIST_DIR}/reports"
cp -rf "${ADAPTER_DIR}/." "${MW_PERSIST_DIR}/adapter/"
cp -f "${CALIBRATION_JSON}" "${MW_PERSIST_DIR}/calibration_params.json"
cp -f "${HOLDOUT_CASES_PATH}" "${MW_PERSIST_DIR}/prearchive_multimodal_holdout_240.jsonl"
cp -f "${HOLDOUT_REPORT_MD}" "${MW_PERSIST_DIR}/reports/live_prearchive_qwen3vl_8b_report.md"
cp -f "${BASELINE_EVAL_JSON}" "${MW_PERSIST_DIR}/reports/eval_baseline_8b.json"
cp -f "${CANDIDATE_EVAL_JSON}" "${MW_PERSIST_DIR}/reports/eval_candidate_8b.json"

ADAPTER_BUNDLE_ZST="${MW_PERSIST_DIR}/mw_extract_safety_vl_8b_adapter_bundle.tar.zst"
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
                "prearchive_multimodal_holdout_240.jsonl",
                "reports/live_prearchive_qwen3vl_8b_report.md",
                "reports/eval_baseline_8b.json",
                "reports/eval_candidate_8b.json",
            ):
                target = persist_dir / rel
                if target.exists():
                    tf.add(str(target), arcname=rel)
print(f"[MindWeave A100] Packaged {out_zst} ({out_zst.stat().st_size} bytes)")
PY

if [[ -d "/content/drive/MyDrive" ]]; then
  echo "[Step B4.4] Syncing verified bundle to mounted Google Drive ${GDRIVE_PERSIST_DIR}..."
  mkdir -p "${GDRIVE_PERSIST_DIR}"
  cp -rf "${MW_PERSIST_DIR}/." "${GDRIVE_PERSIST_DIR}/"
fi

if [[ -n "${HF_TOKEN:-}" ]]; then
  echo "[Step B4.4] Uploading verified adapter & dataset to Private Hugging Face repositories..."
  "${MW_PYTHON}" - "${MW_PERSIST_DIR}" "${LF_DATA_DIR}" <<'PY'
import os
import sys
from pathlib import Path
from huggingface_hub import HfApi

persist_dir = Path(sys.argv[1])
lf_data_dir = Path(sys.argv[2])
token = os.environ["HF_TOKEN"].strip()
api = HfApi(token=token)
owner = os.environ.get("MW_HF_NAMESPACE", "").strip() or str(api.whoami()["name"])

model_repo = f"{owner}/mw-extract-safety-qwen3vl-8b-lora"
dataset_repo = f"{owner}/mw-prearchive-multimodal-sft-v1"

api.create_repo(repo_id=model_repo, repo_type="model", private=True, exist_ok=True)
api.upload_folder(
    repo_id=model_repo,
    repo_type="model",
    folder_path=str(persist_dir / "adapter"),
    path_in_repo="adapter",
)
for extra_name in ("calibration_params.json",):
    p = persist_dir / extra_name
    if p.is_file():
        api.upload_file(
            path_or_fileobj=str(p),
            path_in_repo=extra_name,
            repo_id=model_repo,
            repo_type="model",
        )
rep_md = persist_dir / "reports" / "live_prearchive_qwen3vl_8b_report.md"
if rep_md.is_file():
    api.upload_file(
        path_or_fileobj=str(rep_md),
        path_in_repo="live_prearchive_qwen3vl_8b_report.md",
        repo_id=model_repo,
        repo_type="model",
    )

api.create_repo(repo_id=dataset_repo, repo_type="dataset", private=True, exist_ok=True)
for jsonl_file in sorted(lf_data_dir.glob("sft_prearchive_*.jsonl")):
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
print(f"[MindWeave A100] Uploaded private HF repos: {model_repo} & {dataset_repo}")
PY
fi

echo "[MindWeave A100] Phase B complete (all 6 Spec Section-7 gates verified)."
