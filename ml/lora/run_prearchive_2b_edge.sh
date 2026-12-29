#!/usr/bin/env bash
# MindWeave Organ-1 Edge Compression Pipeline (`Qwen3-VL-8B` -> `Qwen3-VL-2B-Instruct` iPhone Split GGUF)
# Reuses existing verified 4,700-row Organ-1 SFT corpora (zero corpora cut) to produce:
#   1. `mw-prearchive-qwen3vl-2b-q4_k_m.gguf` (~1.10 GB LLM, imatrix-calibrated)
#   2. `mw-prearchive-qwen3vl-2b-mmproj-q8_0.gguf` (~420 MB split vision encoder)
#   3. 4 strict GBNF grammars (`extract_record`, `parse_screenshot`, `consolidate_memory`, `safety_classify`)
#   4. Quantized `llama-server` 6-Gate + Golden-125 verification report + empirical MAPIE calibration
#   5. Strict `edge_model_manifest.json` verified against iPhone 6GB & 8GB+ Jetsam memory budgets.
#
# Target GPU: Single NVIDIA L4 24GB (~25-35 min) or A100 80GB (~15-20 min).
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

MW_WORK_DIR="${MW_WORK_DIR:-/mnt/local-scratch/mw_work_edge_2b}"
MW_PERSIST_DIR="${MW_PERSIST_DIR:-/mnt/local-scratch/mw_persist/prearchive-vl-2b-edge-v1}"
MW_SOURCE_PERSIST_DIR="${MW_SOURCE_PERSIST_DIR:-/mnt/local-scratch/mw_persist/prearchive-vl-v1}"
LLAMA_CPP_DIR="${MW_LLAMA_CPP_DIR:-/mnt/local-scratch/llama.cpp}"
TRAIN_MODE="${MW_TRAIN_MODE:-full}" # full (recommended on L4/A100) | lora (r=64 low-VRAM)
LLM_QUANT="${MW_LLM_QUANT:-Q4_K_M}"
MMPROJ_QUANT="${MW_MMPROJ_QUANT:-Q8_0}"
EDGE_CTX_SIZE="${MW_EDGE_CTX_SIZE:-2048}"
EDGE_MAX_PIXELS="${MW_EDGE_MAX_PIXELS:-589824}"

RAW_BUNDLE_DIR="${MW_RAW_BUNDLE_DIR:-/mnt/local-scratch/mw_work/raw_bundle}"
LF_DATA_DIR="${MW_WORK_DIR}/lf_data"
ADAPTER_DIR="${MW_WORK_DIR}/checkpoints/mw-extract-safety-qwen3vl-2b-edge-lora"
MERGED_DIR="${MW_WORK_DIR}/merged/mw-extract-safety-qwen3vl-2b-edge-merged"
GGUF_OUT_DIR="${MW_WORK_DIR}/gguf_iphone"
GRAMMARS_DIR="${GGUF_OUT_DIR}/grammars"
LOG_DIR="${MW_WORK_DIR}/logs"

HOLDOUT_CASES_PATH="${REPO_ROOT}/evals/cases/prearchive_multimodal_holdout_240.jsonl"
EDGE_REPORT_MD="${REPO_ROOT}/evals/reports/live_prearchive_qwen3vl_2b_edge_gguf_report.md"
EDGE_CALIBRATION_JSON="${MW_PERSIST_DIR}/calibration_params_edge_2b.json"
EDGE_MANIFEST_JSON="${MW_PERSIST_DIR}/edge_model_manifest.json"
BASELINE_EVAL_JSON="${MW_WORK_DIR}/eval_baseline_2b.json"
CANDIDATE_EVAL_JSON="${MW_WORK_DIR}/eval_candidate_2b_gguf.json"
EMPIRICAL_CAL_JSONL="${MW_WORK_DIR}/empirical_calibration_pairs_2b_gguf.jsonl"

BASE_MODEL_ID="${MW_BASE_MODEL_ID:-Qwen/Qwen3-VL-2B-Instruct}"
STUDENT_PORT="${MW_STUDENT_PORT:-8018}"
ACTIVE_SERVER_PID=""

mkdir -p "${MW_WORK_DIR}" "${MW_PERSIST_DIR}" "${LF_DATA_DIR}" "${GGUF_OUT_DIR}" "${LOG_DIR}"

stop_inference_server() {
  if [[ -n "${ACTIVE_SERVER_PID}" ]]; then
    kill "${ACTIVE_SERVER_PID}" >/dev/null 2>&1 || true
    ACTIVE_SERVER_PID=""
  fi
  pkill -f "llama-server" >/dev/null 2>&1 || true
  pkill -f "vllm" >/dev/null 2>&1 || true
  pkill -f "VLLM::EngineCore" >/dev/null 2>&1 || true
}
trap stop_inference_server EXIT

wait_for_http_ready() {
  local url="$1"
  local timeout_s="${2:-300}"
  local elapsed=0
  while (( elapsed < timeout_s )); do
    if curl -sf "${url}" >/dev/null 2>&1; then
      echo "[Organ-1 Edge 2B] Ready at ${url} (${elapsed}s)."
      return 0
    fi
    sleep 3
    elapsed=$(( elapsed + 3 ))
  done
  echo "[Organ-1 Edge 2B] ERROR: Timed out after ${timeout_s}s waiting for ${url}" >&2
  return 1
}

# ---------------------------------------------------------------------------
# Step E0: Reuse Existing Verified 4,700-Row Organ-1 SFT Corpora (Zero Re-Label)
# ---------------------------------------------------------------------------
if [[ ! -f "${LF_DATA_DIR}/dataset_info.json" ]]; then
  if [[ -d "${MW_SOURCE_PERSIST_DIR}/lf_data" ]]; then
    echo "[Step E0] Copying existing verified Organ-1 SFT dataset from ${MW_SOURCE_PERSIST_DIR}/lf_data..."
    cp -f "${MW_SOURCE_PERSIST_DIR}/lf_data/"* "${LF_DATA_DIR}/"
  elif [[ -n "${HF_TOKEN:-}" ]]; then
    HF_DATASET_REPO="${MW_HF_DATASET_REPO:-Karkanors/mw-prearchive-multimodal-sft-v1}"
    echo "[Step E0] Downloading verified Organ-1 SFT dataset from private HF ${HF_DATASET_REPO}..."
    "${MW_PYTHON}" - "${HF_DATASET_REPO}" "${LF_DATA_DIR}" <<'PY'
import os
import sys
from huggingface_hub import snapshot_download

repo_id, dst = sys.argv[1], sys.argv[2]
snapshot_download(
    repo_id=repo_id,
    repo_type="dataset",
    local_dir=dst,
    token=os.environ["HF_TOKEN"].strip(),
)
PY
  else
    echo "[Step E0] ERROR: Missing lf_data at ${LF_DATA_DIR} or ${MW_SOURCE_PERSIST_DIR}/lf_data (and HF_TOKEN unset)." >&2
    exit 1
  fi
fi

if [[ ! -e "${LF_DATA_DIR}/images" ]] && [[ -d "${RAW_BUNDLE_DIR}/images" ]]; then
  ln -s "${RAW_BUNDLE_DIR}/images" "${LF_DATA_DIR}/images"
fi

# ---------------------------------------------------------------------------
# Step E1: Bare `Qwen3-VL-2B-Instruct` Baseline 6-Gate Eval (Exact Lift Measure)
# ---------------------------------------------------------------------------
if [[ ! -f "${BASELINE_EVAL_JSON}" ]] && [[ "${MW_SKIP_BASELINE:-0}" != "1" ]]; then
  echo "[Step E1] Measuring bare ${BASE_MODEL_ID} baseline on 240-case holdout (768px cap)..."
  "${VLLM_BIN}" serve "${BASE_MODEL_ID}" \
    --host 127.0.0.1 \
    --port "${STUDENT_PORT}" \
    --dtype bfloat16 \
    --served-model-name mw-extract-safety-2b-baseline \
    --max-model-len 4096 \
    --gpu-memory-utilization 0.75 \
    --limit-mm-per-prompt '{"image": 1}' \
    --mm-processor-kwargs "{\"max_pixels\": ${EDGE_MAX_PIXELS}, \"min_pixels\": 16384}" \
    --trust-remote-code \
    >"${LOG_DIR}/vllm_baseline_2b.log" 2>&1 &
  ACTIVE_SERVER_PID="$!"
  wait_for_http_ready "http://127.0.0.1:${STUDENT_PORT}/v1/models" 240

  "${MW_PYTHON}" -m ml.prearchive.evaluate_holdout \
    --mode baseline \
    --bundle-dir "${RAW_BUNDLE_DIR}" \
    --holdout-cases "${HOLDOUT_CASES_PATH}" \
    --vllm-base-url "http://127.0.0.1:${STUDENT_PORT}/v1" \
    --model-name "mw-extract-safety-2b-baseline" \
    --max-image-pixels "${EDGE_MAX_PIXELS}" \
    --out-json "${BASELINE_EVAL_JSON}" \
    --concurrency "${MW_EVAL_CONCURRENCY:-16}"

  stop_inference_server
  sleep 5
fi

# ---------------------------------------------------------------------------
# Step E2: Train `Qwen3-VL-2B-Instruct` (Full SFT default, or r=64 LoRA + Merge)
# ---------------------------------------------------------------------------
RUNTIME_SFT_YAML="${MW_WORK_DIR}/runtime_prearchive_2b_sft.yaml"
if [[ "${TRAIN_MODE}" == "lora" ]]; then
  SRC_YAML="${SCRIPT_DIR}/prearchive_qwen3vl_2b_edge_lora_sft.yaml"
  TRAIN_OUT_DIR="${ADAPTER_DIR}"
else
  SRC_YAML="${SCRIPT_DIR}/prearchive_qwen3vl_2b_edge_sft.yaml"
  TRAIN_OUT_DIR="${MERGED_DIR}"
fi

"${MW_PYTHON}" - "${SRC_YAML}" "${RUNTIME_SFT_YAML}" "${LF_DATA_DIR}" "${TRAIN_OUT_DIR}" "${BASE_MODEL_ID}" <<'PY'
import sys
from pathlib import Path
import yaml

src, dst, lf_dir, out_dir, base_id = sys.argv[1:6]
cfg = yaml.safe_load(Path(src).read_text(encoding="utf-8"))
cfg["model_name_or_path"] = base_id
cfg["dataset_dir"] = lf_dir
cfg["output_dir"] = out_dir
Path(dst).write_text(yaml.safe_dump(cfg, sort_keys=False), encoding="utf-8")
PY

echo "[Step E2] Training Organ-1 Edge 2B (mode=${TRAIN_MODE}, base=${BASE_MODEL_ID})..."
"${LF_CLI_BIN}" train "${RUNTIME_SFT_YAML}"

if [[ "${TRAIN_MODE}" == "lora" ]]; then
  RUNTIME_EXP_YAML="${MW_WORK_DIR}/runtime_prearchive_2b_export.yaml"
  "${MW_PYTHON}" - "${SCRIPT_DIR}/prearchive_qwen3vl_2b_edge_export.yaml" "${RUNTIME_EXP_YAML}" "${ADAPTER_DIR}" "${MERGED_DIR}" "${BASE_MODEL_ID}" <<'PY'
import sys
from pathlib import Path
import yaml

src, dst, adap_dir, merged_dir, base_id = sys.argv[1:6]
cfg = yaml.safe_load(Path(src).read_text(encoding="utf-8"))
cfg["model_name_or_path"] = base_id
cfg["adapter_name_or_path"] = adap_dir
cfg["export_dir"] = merged_dir
Path(dst).write_text(yaml.safe_dump(cfg, sort_keys=False), encoding="utf-8")
PY
  echo "[Step E2.1] Merging 2B LoRA + unfrozen multimodal projector into ${MERGED_DIR}..."
  "${LF_CLI_BIN}" export "${RUNTIME_EXP_YAML}"
fi

# ---------------------------------------------------------------------------
# Step E3: Compile GBNF Grammars + Domain `imatrix` + Split iPhone GGUF Export
# ---------------------------------------------------------------------------
if [[ ! -d "${LLAMA_CPP_DIR}" ]]; then
  echo "[Step E3] Cloning & building llama.cpp (CUDA + mtmd vision support)..."
  git clone --depth 1 https://github.com/ggml-org/llama.cpp.git "${LLAMA_CPP_DIR}"
  cmake -S "${LLAMA_CPP_DIR}" -B "${LLAMA_CPP_DIR}/build" -DGGML_CUDA=ON -DLLAMA_BUILD_SERVER=ON
  cmake --build "${LLAMA_CPP_DIR}/build" --config Release -j"$(nproc)" --target llama-imatrix llama-quantize llama-server
fi

echo "[Step E3] Exporting split GGUF (${LLM_QUANT} LLM + ${MMPROJ_QUANT} mmproj) + GBNF grammars..."
"${MW_PYTHON}" -m ml.prearchive.export_edge_gguf export-gguf \
  --merged-hf-dir "${MERGED_DIR}" \
  --lf-data-dir "${LF_DATA_DIR}" \
  --out-dir "${GGUF_OUT_DIR}" \
  --llama-cpp-dir "${LLAMA_CPP_DIR}" \
  --llm-quant "${LLM_QUANT}" \
  --mmproj-quant "${MMPROJ_QUANT}" \
  --ctx-size "${EDGE_CTX_SIZE}" \
  --python-bin "${MW_PYTHON}"

QUANT_LLM_GGUF="${GGUF_OUT_DIR}/mw-prearchive-qwen3vl-2b-${LLM_QUANT,,}.gguf"
MMPROJ_GGUF="${GGUF_OUT_DIR}/mw-prearchive-qwen3vl-2b-mmproj-${MMPROJ_QUANT,,}.gguf"

# ---------------------------------------------------------------------------
# Step E4: Live 6-Gate + Golden-125 Verification Against ACTUAL Quantized GGUF
# ---------------------------------------------------------------------------
echo "[Step E4] Launching llama-server on quantized iPhone GGUF + mmproj (${EDGE_CTX_SIZE} ctx, q8_0 KV)..."
"${LLAMA_CPP_DIR}/build/bin/llama-server" \
  --model "${QUANT_LLM_GGUF}" \
  --mmproj "${MMPROJ_GGUF}" \
  --host 127.0.0.1 \
  --port "${STUDENT_PORT}" \
  --ctx-size "${EDGE_CTX_SIZE}" \
  --cache-type-k q8_0 \
  --cache-type-v q8_0 \
  --n-gpu-layers 99 \
  --parallel 4 \
  --alias "mw-extract-safety-2b-edge-gguf" \
  >"${LOG_DIR}/llama_server_2b_gguf.log" 2>&1 &
ACTIVE_SERVER_PID="$!"
wait_for_http_ready "http://127.0.0.1:${STUDENT_PORT}/health" 180

echo "[Step E4.1] Running ALL 6 Spec Section-7 Gates + Golden-125 with GBNF grammars & 768px cap..."
"${MW_PYTHON}" -m ml.prearchive.evaluate_holdout \
  --mode candidate \
  --backend llama-server \
  --grammar-dir "${GRAMMARS_DIR}" \
  --max-image-pixels "${EDGE_MAX_PIXELS}" \
  --bundle-dir "${RAW_BUNDLE_DIR}" \
  --holdout-cases "${HOLDOUT_CASES_PATH}" \
  --baseline-json "${BASELINE_EVAL_JSON}" \
  --vllm-base-url "http://127.0.0.1:${STUDENT_PORT}/v1" \
  --model-name "mw-extract-safety-2b-edge-gguf" \
  --out-json "${CANDIDATE_EVAL_JSON}" \
  --out-report "${EDGE_REPORT_MD}" \
  --export-empirical-calibration-jsonl "${EMPIRICAL_CAL_JSONL}" \
  --concurrency 4

stop_inference_server

# ---------------------------------------------------------------------------
# Step E5: Empirical MAPIE Calibration + Strict iPhone Jetsam & 6-Gate Manifest
# ---------------------------------------------------------------------------
echo "[Step E5] Fitting empirical MAPIE conformal calibration on quantized 2B GGUF..."
"${MW_PYTHON}" -m ml.lora.fit_conformal_calibration \
  --empirical-jsonl "${EMPIRICAL_CAL_JSONL}" \
  --output "${EDGE_CALIBRATION_JSON}"

echo "[Step E5.1] Generating & strictly verifying iPhone edge_model_manifest.json..."
"${MW_PYTHON}" -m ml.prearchive.export_edge_gguf write-manifest \
  --llm-gguf "${QUANT_LLM_GGUF}" \
  --llm-quant "${LLM_QUANT}" \
  --mmproj-gguf "${MMPROJ_GGUF}" \
  --mmproj-quant "${MMPROJ_QUANT}" \
  --grammars-dir "${GRAMMARS_DIR}" \
  --eval-json "${CANDIDATE_EVAL_JSON}" \
  --calibration-json "${EDGE_CALIBRATION_JSON}" \
  --out-manifest "${EDGE_MANIFEST_JSON}"

cp -f "${QUANT_LLM_GGUF}" "${MW_PERSIST_DIR}/"
cp -f "${MMPROJ_GGUF}" "${MW_PERSIST_DIR}/"
cp -rf "${GRAMMARS_DIR}" "${MW_PERSIST_DIR}/grammars"
cp -f "${EDGE_REPORT_MD}" "${MW_PERSIST_DIR}/"

if [[ -n "${HF_TOKEN:-}" ]]; then
  echo "[Step E5.2] Uploading verified iPhone GGUF bundle to private HF..."
  "${MW_PYTHON}" - "${MW_PERSIST_DIR}" <<'PY'
import os
import sys
from huggingface_hub import HfApi

persist_dir = sys.argv[1]
token = os.environ["HF_TOKEN"].strip()
api = HfApi(token=token)
owner = os.environ.get("MW_HF_NAMESPACE", "").strip() or str(api.whoami()["name"])
repo_id = f"{owner}/mw-extract-safety-qwen3vl-2b-edge-gguf"
api.create_repo(repo_id=repo_id, repo_type="model", private=True, exist_ok=True)
api.upload_folder(repo_id=repo_id, repo_type="model", folder_path=persist_dir)
print(f"[Organ-1 Edge 2B] Uploaded verified iPhone GGUF bundle -> {repo_id}")
PY
fi

echo "[Organ-1 Edge 2B] SUCCESS! Verified iPhone GGUF bundle ready at ${MW_PERSIST_DIR}"
