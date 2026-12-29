#!/usr/bin/env bash
# MindWeave Colab A100 80GB End-to-End Declarative LoRA Distillation & vLLM xgrammar Server
# Strictly permissive Apache-2.0 / MIT / BSD-2-Clause stack (LLaMA-Factory + Liger-Kernel + vLLM).
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/../.." && pwd)"
CORPUS_DIR="${MW_CORPUS_DIR:-/tmp/mw_lora_corpus}"
CKPT_ROOT="${MW_CKPT_ROOT:-/tmp/mw_lora_checkpoints}"
SERVE_AFTER_TRAIN="${MW_SERVE_AFTER_TRAIN:-1}"
VLLM_PORT="${MW_VLLM_PORT:-8008}"

echo "[MindWeave Colab A100] Verifying CUDA GPU availability..."
if command -v nvidia-smi >/dev/null 2>&1; then
  nvidia-smi --query-gpu=name,memory.total --format=csv,noheader
else
  echo "[MindWeave Colab A100] WARNING: nvidia-smi not found (dry-run or CPU check)." >&2
fi

if [[ "${MW_INSTALL_COLAB_DEPS:-0}" == "1" ]]; then
  echo "[MindWeave Colab A100] Installing permissive Apache-2.0 / BSD-2 training & serving wheels..."
  python3 -m pip install --upgrade --quiet \
    "llamafactory>=0.9.5" \
    "liger-kernel>=0.8.7" \
    "trl>=1.20.0" \
    "peft>=0.22.0" \
    "bitsandbytes>=0.45.0" \
    "vllm>=0.35.0"
fi

echo "[MindWeave Colab A100] Generating & schema-validating 4,200 commercial-safe SFT+DPO records..."
mkdir -p "${CORPUS_DIR}" "${CKPT_ROOT}"
PYTHONPATH="${REPO_ROOT}/src:${REPO_ROOT}" python3 -m ml.lora.distill_pipeline \
  --out-dir "${CORPUS_DIR}"
cp -f "${SCRIPT_DIR}/dataset_info.json" "${CORPUS_DIR}/dataset_info.json"

echo "[MindWeave Colab A100] Fitting post-hoc temperature + isotonic + MAPIE conformal thresholds..."
if [[ -n "${MW_EMPIRICAL_CAL_JSONL:-}" && -f "${MW_EMPIRICAL_CAL_JSONL}" ]]; then
  PYTHONPATH="${REPO_ROOT}/src:${REPO_ROOT}" python3 -m ml.lora.fit_conformal_calibration \
    --empirical-jsonl "${MW_EMPIRICAL_CAL_JSONL}" \
    --output "${CORPUS_DIR}/calibration_params.json"
else
  echo "[MindWeave Colab A100] NOTE: No empirical holdout JSONL supplied; emitting explicit synthetic_prior bootstrap (refit with --empirical-jsonl before prod promotion)." >&2
  PYTHONPATH="${REPO_ROOT}/src:${REPO_ROOT}" python3 -m ml.lora.fit_conformal_calibration \
    --allow-synthetic-prior \
    --output "${CORPUS_DIR}/calibration_params.json"
fi

echo "[MindWeave Colab A100] Stage 1/2: Training Organ-1 Qwen3-14B SFT LoRA (qwen3_nothink)..."
llamafactory-cli train "${SCRIPT_DIR}/extract_qwen3_14b_sft.yaml"

echo "[MindWeave Colab A100] Stage 2/2: Training Organ-2 Qwen3-32B DPO+RPO LoRA (qwen3)..."
llamafactory-cli train "${SCRIPT_DIR}/cupid_qwen3_32b_dpo.yaml"

if [[ "${SERVE_AFTER_TRAIN}" == "1" ]]; then
  echo "[MindWeave Colab A100] Starting vLLM Multi-LoRA server with xgrammar FSM JSON decoding..."
  exec vllm serve Qwen/Qwen3-32B \
    --host 0.0.0.0 \
    --port "${VLLM_PORT}" \
    --dtype bfloat16 \
    --max-model-len 8192 \
    --enable-lora \
    --max-lora-rank 32 \
    --lora-modules \
      "mw-cupid-dpo-lora=${CKPT_ROOT}/mw-cupid-dpo-lora" \
      "mw-extract-safety-lora=${CKPT_ROOT}/mw-extract-safety-lora" \
    --guided-decoding-backend xgrammar \
    --reasoning-parser qwen3
fi
