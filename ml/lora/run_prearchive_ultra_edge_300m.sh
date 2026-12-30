#!/usr/bin/env bash
set -euo pipefail

# ==============================================================================
# MindWeave Organ-1 Ultra-Edge (~282–308 MB, -80%+ vs 2B 1.52 GB) End-to-End Pipeline
# ==============================================================================
# Fixed, real-CLI-verified pipeline (zero data leakage, real dataset keys, real
# ml.lora.fit_conformal_calibration, real --holdout-cases / --bundle-dir / --vision-ocr-fallback):
#   Stage 0: Sync verified 9-source lf_data (via HF_TOKEN if absent) & compile GBNF grammars
#   Stage 1: Optional 8B Teacher Top-K Logit Collection + Same-Vocab Distillation (zero misalignment!)
#   Stage 2: Lossless Zh+En+JSON BPE Vocabulary Surgery (248,320 -> 32,768, strips visual+mtp)
#            using ONLY train+val+prompts (NEVER holdout_240!)
#   Stage 3: 1-3 epoch recovery SFT on pruned zh32k student (exact mw_prearchive_text_train/val)
#   Stage 4: llama.cpp domain imatrix + IQ4_XS (~285 MB) / Q4_K_M (~308 MB) GGUF export
#   Stage 5: Live llama-server + GBNF + Vision-OCR-Fallback 6-Gate + Golden-125 + MAPIE Calibration
#   Stage 6: Strict Ultra-Edge Manifest Gate (<= 320 MB disk, 4GB/6GB/8GB iPhone RAM, 6-Gate)
# ==============================================================================

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$REPO_ROOT"

BASE_MODEL_ID="${BASE_MODEL_ID:-Qwen/Qwen3.5-0.8B}"
TARGET_VOCAB_SIZE="${TARGET_VOCAB_SIZE:-32768}"
LLM_QUANT="${LLM_QUANT:-IQ4_XS}" # IQ4_XS (~285 MB) or Q4_K_M (~308 MB)
WORK_DIR="${WORK_DIR:-/mnt/local-scratch/mw_work_ultra_edge_300m}"
LF_DATA_DIR="${LF_DATA_DIR:-$WORK_DIR/lf_data}"
RAW_BUNDLE_DIR="${RAW_BUNDLE_DIR:-/mnt/local-scratch/mw_work/raw_bundle}"
LLAMA_CPP_DIR="${LLAMA_CPP_DIR:-$WORK_DIR/llama.cpp}"
LLAMA_PORT="${LLAMA_PORT:-8091}"
TEACHER_BASE_URL="${TEACHER_BASE_URL:-}" # Optional: http://127.0.0.1:8008/v1 serving 8B Organ-1
TEACHER_MODEL="${TEACHER_MODEL:-mw-extract-safety-lora}"
DISTILL_JSONL="${DISTILL_JSONL:-$WORK_DIR/teacher_8b_topk_distill.jsonl}"
HF_UPLOAD_REPO="${HF_UPLOAD_REPO:-}"
PYTHON_BIN="${PYTHON_BIN:-python3}"

mkdir -p "$WORK_DIR" "$LF_DATA_DIR" "$WORK_DIR/gguf" "$WORK_DIR/reports" "$WORK_DIR/grammars"

echo "=== [Stage 0] Sync verified 9-source Organ-1 corpora & compile GBNF grammars ==="
PYTHONPATH=src:. "$PYTHON_BIN" -m ml.prearchive.edge_gbnf --out-dir "$WORK_DIR/grammars"

if [[ ! -f "$LF_DATA_DIR/sft_prearchive_text_train.jsonl" ]]; then
  if [[ -n "${HF_TOKEN:-}" ]]; then
    HF_DATASET_REPO="${MW_HF_DATASET_REPO:-Karkanors/mw-prearchive-multimodal-sft-v1}"
    echo "Downloading verified Organ-1 SFT dataset from private HF $HF_DATASET_REPO..."
    "$PYTHON_BIN" - "$HF_DATASET_REPO" "$LF_DATA_DIR" <<'PY'
import os, sys
from huggingface_hub import snapshot_download
snapshot_download(repo_id=sys.argv[1], repo_type="dataset", local_dir=sys.argv[2], token=os.environ["HF_TOKEN"].strip())
PY
  else
    echo "ERROR: $LF_DATA_DIR/sft_prearchive_text_train.jsonl missing and HF_TOKEN unset." >&2
    exit 1
  fi
fi

echo "=== [Stage 1] Download $BASE_MODEL_ID & optional 8B->0.8B Same-Vocab Logit Distillation ==="
RAW_BASE_DIR="$WORK_DIR/raw_base_qwen35_08b"
if [[ ! -d "$RAW_BASE_DIR" ]]; then
  huggingface-cli download "$BASE_MODEL_ID" --local-dir "$RAW_BASE_DIR"
fi

PRE_SURGERY_MODEL="$RAW_BASE_DIR"
if [[ -n "$TEACHER_BASE_URL" && ! -f "$DISTILL_JSONL" ]]; then
  echo "Collecting 8B Teacher Top-K logits from $TEACHER_BASE_URL..."
  PYTHONPATH=src:. "$PYTHON_BIN" -m ml.prearchive.distill_ultra_edge collect-teacher-logits \
    --sft-jsonl "$LF_DATA_DIR/sft_prearchive_text_train.jsonl" \
    --out-jsonl "$DISTILL_JSONL" \
    --teacher-base-url "$TEACHER_BASE_URL" \
    --teacher-model "$TEACHER_MODEL" \
    --top-k 16
fi

if [[ -f "$DISTILL_JSONL" ]]; then
  echo "Running 8B->0.8B aligned Top-K Logit Distillation BEFORE vocab surgery (zero subword drift)..."
  DISTILLED_FULL_VOCAB="$WORK_DIR/distilled_qwen35_08b_fullvocab"
  PYTHONPATH=src:. "$PYTHON_BIN" -m ml.prearchive.distill_ultra_edge train \
    --student-model-dir "$RAW_BASE_DIR" \
    --distill-jsonl "$DISTILL_JSONL" \
    --output-dir "$DISTILLED_FULL_VOCAB" \
    --epochs 2.0 \
    --lr 3.0e-5 \
    --temperature 2.0 \
    --kl-alpha 0.6 \
    --grad-accum 8
  PRE_SURGERY_MODEL="$DISTILLED_FULL_VOCAB"
fi

echo "=== [Stage 2] Lossless Zh+En+JSON BPE Vocabulary Surgery (248k -> $TARGET_VOCAB_SIZE, ZERO holdout leakage) ==="
PRUNED_BASE_DIR="$WORK_DIR/base_qwen35_08b_zh32k"
PYTHONPATH=src:. "$PYTHON_BIN" -m ml.prearchive.vocab_surgery \
  --source-model-dir "$PRE_SURGERY_MODEL" \
  --output-dir "$PRUNED_BASE_DIR" \
  --target-vocab-size "$TARGET_VOCAB_SIZE" \
  --corpus "$LF_DATA_DIR/sft_prearchive_text_train.jsonl" \
  --corpus "$LF_DATA_DIR/sft_prearchive_text_val.jsonl" \
  --corpus "prompts/extract_record.md" \
  --corpus "prompts/parse_screenshot.md" \
  --corpus "prompts/safety_classify.md" \
  --corpus "prompts/consolidate_memory.md"

echo "=== [Stage 3] Recovery Full SFT on pruned zh32k student (cutoff_len=4096, exact dataset_info keys) ==="
TRAINED_DIR="$WORK_DIR/sft_qwen35_08b_zh32k"
RUNTIME_YAML="$WORK_DIR/runtime_ultra_edge_sft.yaml"
"$PYTHON_BIN" - "ml/lora/prearchive_qwen35_08b_ultra_edge_sft.yaml" "$RUNTIME_YAML" "$PRUNED_BASE_DIR" "$LF_DATA_DIR" "$TRAINED_DIR" <<'PY'
import sys
from pathlib import Path
import yaml

src, dst, model_dir, lf_dir, out_dir = sys.argv[1:6]
cfg = yaml.safe_load(Path(src).read_text(encoding="utf-8"))
cfg["model_name_or_path"] = model_dir
cfg["dataset_dir"] = lf_dir
cfg["output_dir"] = out_dir
Path(dst).write_text(yaml.safe_dump(cfg, sort_keys=False), encoding="utf-8")
PY
llamafactory-cli train "$RUNTIME_YAML"

echo "=== [Stage 4] Build llama.cpp & export domain-imatrix $LLM_QUANT single GGUF (~282-308 MB, ZERO mmproj) ==="
if [[ ! -d "$LLAMA_CPP_DIR" ]]; then
  git clone --depth 1 https://github.com/ggml-org/llama.cpp.git "$LLAMA_CPP_DIR"
fi
if [[ ! -x "$LLAMA_CPP_DIR/build/bin/llama-quantize" ]]; then
  cmake -S "$LLAMA_CPP_DIR" -B "$LLAMA_CPP_DIR/build" -DGGML_CUDA=ON -DLLAMA_CURL=OFF
  cmake --build "$LLAMA_CPP_DIR/build" --config Release -j "$(nproc)" \
    --target llama-quantize llama-imatrix llama-server
fi

IMATRIX_TXT="$WORK_DIR/gguf/prearchive_imatrix_corpus.txt"
F16_GGUF="$WORK_DIR/gguf/mw-prearchive-qwen35-08b-zh32k-f16.gguf"
IMATRIX_DAT="$WORK_DIR/gguf/mw-prearchive-qwen35-08b-zh32k.imatrix"
QUANT_GGUF="$WORK_DIR/gguf/mw-prearchive-qwen35-08b-zh32k-${LLM_QUANT,,}.gguf"

PYTHONPATH=src:. "$PYTHON_BIN" -m ml.prearchive.export_edge_gguf build-imatrix-corpus \
  --lf-data-dir "$LF_DATA_DIR" \
  --out-txt "$IMATRIX_TXT" \
  --max-samples 384

PYTHONPATH=src:. "$PYTHON_BIN" -m ml.prearchive.export_edge_gguf convert-pruned-gguf \
  --model-dir "$TRAINED_DIR" \
  --llama-cpp-dir "$LLAMA_CPP_DIR" \
  --fallback-pre qwen35 \
  --outfile "$F16_GGUF" --outtype f16

"$LLAMA_CPP_DIR/build/bin/llama-imatrix" \
  -m "$F16_GGUF" -f "$IMATRIX_TXT" -o "$IMATRIX_DAT" -c 4096 --chunks 128

"$LLAMA_CPP_DIR/build/bin/llama-quantize" \
  --imatrix "$IMATRIX_DAT" "$F16_GGUF" "$QUANT_GGUF" "$LLM_QUANT"

rm -f "$F16_GGUF"
ls -lh "$QUANT_GGUF"

echo "=== [Stage 5] Live quantized llama-server + GBNF + Vision-OCR-Fallback 6-Gate + Golden-125 Eval ==="
"$LLAMA_CPP_DIR/build/bin/llama-server" \
  -m "$QUANT_GGUF" \
  --host 127.0.0.1 --port "$LLAMA_PORT" \
  -c 4096 -np 1 -b 512 -ub 512 -ctk q8_0 -ctv q8_0 -ngl 99 \
  --cache-ram 0 --reasoning off --reasoning-budget 0 \
  > "$WORK_DIR/reports/llama_server_ultra_edge.log" 2>&1 &
LLAMA_PID=$!
trap 'kill "$LLAMA_PID" 2>/dev/null || true' EXIT

for _ in $(seq 1 60); do
  if curl -sf "http://127.0.0.1:${LLAMA_PORT}/health" >/dev/null 2>&1; then
    break
  fi
  sleep 1
done

EMPIRICAL_CAL_JSONL="$WORK_DIR/reports/ultra_edge_300m_empirical_cal.jsonl"
CAL_JSON="$WORK_DIR/reports/ultra_edge_300m_calibration.json"

PYTHONPATH=src:. "$PYTHON_BIN" -m ml.prearchive.evaluate_holdout \
  --mode candidate \
  --backend llama-server \
  --vision-ocr-fallback \
  --bundle-dir "$RAW_BUNDLE_DIR" \
  --holdout-cases evals/cases/prearchive_multimodal_holdout_240.jsonl \
  --vllm-base-url "http://127.0.0.1:${LLAMA_PORT}/v1" \
  --model-name "$(basename "$QUANT_GGUF")" \
  --grammar-dir "$WORK_DIR/grammars" \
  --out-json "$WORK_DIR/reports/ultra_edge_300m_6gate.json" \
  --out-report "$WORK_DIR/reports/ultra_edge_300m_6gate.md" \
  --export-empirical-calibration-jsonl "$EMPIRICAL_CAL_JSONL" \
  --concurrency 4

PYTHONPATH=src:. "$PYTHON_BIN" -m ml.lora.fit_conformal_calibration \
  --empirical-jsonl "$EMPIRICAL_CAL_JSONL" \
  --output "$CAL_JSON"

echo "=== [Stage 6] Strict Ultra-Edge Manifest Gate (<= 320 MB disk, 4GB/6GB/8GB iPhone RAM, 6-Gate) ==="
PYTHONPATH=src:. "$PYTHON_BIN" -m ml.prearchive.export_edge_gguf write-manifest \
  --profile ultra_edge_300m \
  --llm-gguf "$QUANT_GGUF" \
  --llm-quant "$LLM_QUANT" \
  --grammars-dir "$WORK_DIR/grammars" \
  --eval-json "$WORK_DIR/reports/ultra_edge_300m_6gate.json" \
  --calibration-json "$CAL_JSON" \
  --imatrix-samples 384 \
  --out-manifest "$WORK_DIR/reports/ultra_edge_300m_manifest.json"

if [[ -n "$HF_UPLOAD_REPO" ]]; then
  huggingface-cli upload "$HF_UPLOAD_REPO" "$WORK_DIR/gguf" --repo-type model --private
fi

echo "SUCCESS: Organ-1 Ultra-Edge (~300 MB) passed all 6 gates & conformal calibration!"
