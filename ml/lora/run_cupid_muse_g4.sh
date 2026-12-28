#!/usr/bin/env bash
# MindWeave Organ-2 ("丘比特 Cupid") Phase B Colab G4 (96 GB Blackwell) Closed-Loop Orchestrator
# Steps:
#   B0: Preflight PyTorch chunked-202K-CE autograd parity + Phase A bundle SHA-256 + HF Xet pull
#   B1: HER-32B grounded chosen authoring -> raw Muse-Glimmer-1.5-30B self-play rejected + baseline
#       -> HER-RM-32B generative rubric filter (margin >= 0.20 + 8-gate verification) -> Backup #1
#   B2: Stage-1 4,096-packed full BF16 rsLoRA (r=32, alpha=64, frozen 1.8B ViT-G/14) -> Backup #2
#   B3: Stage-2 precomputed-ref DPO+RPO (beta=0.1, rpo_alpha=0.2) or --mode orpo_fast -> Backup #3
#   B4: Sequential :8009 240-case 7-Gate Live Agentic Holdout + swapped HER-RM-32B Gate-3 -> Backup #4a
#   B5: Option-B 24 GB L4-ready W4A16 4-bit merge/export (< 20 GB smoke gate) -> Private HF push
#       -> verified 7/7 gate + off-Colab checksum gate -> POST http://172.28.0.1:8011/unassign
set -euo pipefail

TRAIN_MODE="${MW_TRAIN_MODE:-full_two_stage}"
while [[ $# -gt 0 ]]; do
  case "$1" in
    --mode)
      TRAIN_MODE="${2:-full_two_stage}"
      shift 2
      ;;
    *)
      echo "[Cupid G4] ERROR: Unknown argument: $1" >&2
      exit 2
      ;;
  esac
done

if [[ "${TRAIN_MODE}" != "full_two_stage" ]] && [[ "${TRAIN_MODE}" != "orpo_fast" ]]; then
  echo "[Cupid G4] ERROR: --mode must be full_two_stage or orpo_fast (got ${TRAIN_MODE})" >&2
  exit 2
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/../.." && pwd)"

export HF_HOME="${HF_HOME:-/mnt/local-scratch/hf_cache}"
export HF_XET_HIGH_PERFORMANCE="${HF_XET_HIGH_PERFORMANCE:-1}"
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

MW_WORK_DIR="${MW_WORK_DIR:-/mnt/local-scratch/mw_cupid_g4_work}"
MW_PERSIST_DIR="${MW_PERSIST_DIR:-/mnt/local-scratch/mw_persist/cupid-muse-glimmer-v1}"
GDRIVE_PERSIST_DIR="${MW_GDRIVE_PERSIST_DIR:-/content/drive/MyDrive/mindweave-artifacts/cupid-muse-glimmer-v1}"

RAW_BUNDLE_ARCHIVE="${MW_CUPID_BUNDLE_PATH:-/home/antigravity/mw_organ2_phase_a/cupid_muse_raw_bundle.tar.zst}"
if [[ ! -f "${RAW_BUNDLE_ARCHIVE}" ]] && [[ -f "${MW_WORK_DIR}/cupid_muse_raw_bundle.tar.zst" ]]; then
  RAW_BUNDLE_ARCHIVE="${MW_WORK_DIR}/cupid_muse_raw_bundle.tar.zst"
fi
if [[ ! -f "${RAW_BUNDLE_ARCHIVE}" ]] && [[ -f "${GDRIVE_PERSIST_DIR}/cupid_muse_raw_bundle.tar.zst" ]]; then
  RAW_BUNDLE_ARCHIVE="${GDRIVE_PERSIST_DIR}/cupid_muse_raw_bundle.tar.zst"
fi

RAW_BUNDLE_DIR="${MW_WORK_DIR}/raw_bundle"
B0_MANIFEST_JSON="${MW_WORK_DIR}/b0_preflight_manifest.json"
B1_CORPUS_DIR="${MW_WORK_DIR}/b1_corpus"
SFT_ADAPTER_DIR="${MW_WORK_DIR}/checkpoints/mw-cupid-sft-rslora"
DPO_ADAPTER_DIR="${MW_WORK_DIR}/checkpoints/mw-cupid-dpo-lora"
REF_CACHE_NPZ="${MW_WORK_DIR}/checkpoints/dpo_ref_logprobs_cache.npz"
MERGED_BF16_DIR="${MW_WORK_DIR}/merged/mw-cupid-glimmer-30b-bf16"
W4A16_EXPORT_DIR="${MW_WORK_DIR}/exported/mw-cupid-muse-glimmer-30b-w4a16"
LOG_DIR="${MW_WORK_DIR}/logs"

BASELINE_REPLIES_JSON="${MW_WORK_DIR}/b4_raw_glimmer_baseline_replies.json"
CANDIDATE_OUTCOMES_JSON="${MW_WORK_DIR}/b4_candidate_outcomes.json"
HOLDOUT_REPORT_JSON="${MW_PERSIST_DIR}/reports/holdout_7gate_report.json"
HOLDOUT_REPORT_MD="${REPO_ROOT}/evals/reports/live_cupid_muse_glimmer_30b_7gate_report.md"
DEVBOX_PULL_MANIFEST="${MW_PERSIST_DIR}/devbox_pull_manifest.json"
LORA_BUNDLE_ZST="${MW_PERSIST_DIR}/mw_cupid_muse_glimmer_30b_lora_bundle.tar.zst"

BASE_MODEL_ID="${MW_BASE_MODEL_ID:-meta-models/Muse-Glimmer-1.5-30B}"
DRAFTER_MODEL_ID="${MW_DRAFTER_MODEL_ID:-meta-models/Muse-Glimmer-1.5-30B-assistant}"
HER_TEACHER_MODEL="${MW_HER_TEACHER_MODEL:-ChengyuDu0123/HER-32B}"
HER_RM_MODEL="${MW_HER_RM_MODEL:-ChengyuDu0123/HER-RM-32B}"

HF_CORPUS_REPO="${MW_HF_CORPUS_REPO:-Karkanors/mw-cupid-muse-corpus-v1}"
HF_LORA_REPO="${MW_HF_LORA_REPO:-Karkanors/mw-cupid-muse-glimmer-30b-lora}"
HF_W4A16_REPO="${MW_HF_W4A16_REPO:-Karkanors/mw-cupid-muse-glimmer-30b-w4a16}"

HER_TEACHER_PORT="${MW_HER_TEACHER_PORT:-18009}"
RAW_GLIMMER_PORT="${MW_RAW_GLIMMER_PORT:-18010}"
HER_RM_PORT="${MW_HER_RM_PORT:-18011}"
CUPID_PORT="${MW_CUPID_PORT:-8009}"
ACTIVE_SERVER_PID=""

stop_gpu_server() {
  local pattern="${1:-}"
  if [[ -n "${ACTIVE_SERVER_PID}" ]]; then
    kill "${ACTIVE_SERVER_PID}" >/dev/null 2>&1 || true
    ACTIVE_SERVER_PID=""
  fi
  pkill -f "vllm" >/dev/null 2>&1 || true
  pkill -f "VLLM::EngineCore" >/dev/null 2>&1 || true
  pkill -f "ml.lora.eval_cupid_muse_g4 serve-native" >/dev/null 2>&1 || true
  if [[ -n "${pattern}" ]]; then
    pkill -f "${pattern}" >/dev/null 2>&1 || true
  fi
}

cleanup_on_exit() {
  if [[ "${MW_KEEP_SERVING_AFTER_EVAL:-0}" != "1" ]]; then
    stop_gpu_server
  fi
}
trap cleanup_on_exit EXIT

wait_for_server_ready() {
  local url="$1"
  local timeout_s="${2:-420}"
  local elapsed=0
  while (( elapsed < timeout_s )); do
    if curl -sf "${url}" >/dev/null 2>&1; then
      echo "[Cupid G4] Server ready at ${url} (${elapsed}s)."
      return 0
    fi
    if [[ -n "${ACTIVE_SERVER_PID}" ]] && ! kill -0 "${ACTIVE_SERVER_PID}" >/dev/null 2>&1; then
      echo "[Cupid G4] Server process ${ACTIVE_SERVER_PID} exited early before ${url} was ready." >&2
      return 1
    fi
    sleep 3
    elapsed=$(( elapsed + 3 ))
  done
  echo "[Cupid G4] ERROR: Timed out after ${timeout_s}s waiting for ${url}" >&2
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
      echo "[Cupid G4] GPU VRAM clear (${used_mib} MiB < ${target_mib} MiB)."
      return 0
    fi
    if (( elapsed >= 18 )); then
      pkill -9 -f "VLLM::EngineCore" >/dev/null 2>&1 || true
      pkill -9 -f "vllm" >/dev/null 2>&1 || true
      pkill -9 -f "ml.lora.eval_cupid_muse_g4 serve-native" >/dev/null 2>&1 || true
      if [[ -n "${pattern}" ]]; then
        pkill -9 -f "${pattern}" >/dev/null 2>&1 || true
      fi
    fi
    sleep 3
    elapsed=$(( elapsed + 3 ))
  done
  echo "[Cupid G4] ERROR: GPU VRAM remained >= ${target_mib} MiB after ${timeout_s}s." >&2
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

launch_glimmer_endpoint_with_fallback() {
  local port="$1"
  local served_name="$2"
  local adapter_path="${3:-}"
  local log_file="$4"

  local base_served_name="${served_name}"
  if [[ -n "${adapter_path}" ]] && [[ -f "${adapter_path}/adapter_config.json" ]]; then
    base_served_name="${served_name}-base"
  fi
  local vllm_args=(
    serve "${BASE_MODEL_ID}"
    --host 127.0.0.1
    --port "${port}"
    --dtype bfloat16
    --served-model-name "${base_served_name}"
    --chat-template "${REPO_ROOT}/ml/lora/templates/cupid_glimmer.jinja"
    --language-model-only
    --max-model-len 16384
    --gpu-memory-utilization 0.86
    --trust-remote-code
  )
  if [[ -n "${adapter_path}" ]] && [[ -f "${adapter_path}/adapter_config.json" ]]; then
    vllm_args+=(--enable-lora --max-lora-rank 64 --lora-modules "${served_name}=${adapter_path}")
  fi

  if [[ "${MW_TRY_DFLASH2_SPECULATIVE:-1}" == "1" ]] && [[ -n "${DRAFTER_MODEL_ID}" ]]; then
    local spec_json
    spec_json="{\"model\":\"${DRAFTER_MODEL_ID}\",\"num_speculative_tokens\":5}"
    echo "[Cupid G4] Launching ${served_name} on :${port} (tier 1: vLLM BF16 + DFlash-2 drafter)..."
    "${VLLM_BIN}" "${vllm_args[@]}" --speculative-config "${spec_json}" >"${log_file}.dflash2" 2>&1 &
    ACTIVE_SERVER_PID="$!"
    if wait_for_server_ready "http://127.0.0.1:${port}/v1/models" 180; then
      return 0
    fi
    stop_gpu_server
    wait_for_vram_below_mib 3500 60
  fi

  echo "[Cupid G4] Launching ${served_name} on :${port} (tier 2: standard vLLM BF16; fallback: native MuseGlimmer FastAPI)..."
  "${VLLM_BIN}" "${vllm_args[@]}" >"${log_file}" 2>&1 &
  ACTIVE_SERVER_PID="$!"
  if wait_for_server_ready "http://127.0.0.1:${port}/v1/models" 240; then
    return 0
  fi

  echo "[Cupid G4] vLLM incompatible or exited on :${port}; activating native MuseGlimmer FastAPI fallback..."
  stop_gpu_server
  wait_for_vram_below_mib 3500 60
  local native_args=(
    -m ml.lora.eval_cupid_muse_g4 serve-native
    --base-model "${BASE_MODEL_ID}"
    --served-model-name "${served_name}"
    --host 127.0.0.1
    --port "${port}"
  )
  if [[ -n "${adapter_path}" ]] && [[ -f "${adapter_path}/adapter_config.json" ]]; then
    native_args+=(--adapter-dir "${adapter_path}")
  fi
  "${MW_PYTHON}" "${native_args[@]}" >"${log_file}.native" 2>&1 &
  ACTIVE_SERVER_PID="$!"
  wait_for_server_ready "http://127.0.0.1:${port}/v1/models" 360
}

mkdir -p "${MW_WORK_DIR}" "${MW_PERSIST_DIR}/reports" "${RAW_BUNDLE_DIR}" "${B1_CORPUS_DIR}" "${LOG_DIR}" "${HF_HOME}"

restore_live_step_checkpoints() {
  local target_adapter_dir="$1"
  shift
  if [[ -f "${target_adapter_dir}/adapter_model.safetensors" ]]; then
    return 0
  fi
  local src_dir step_dir step_base step_num dest_ckpt
  for src_dir in "$@"; do
    if [[ -d "${src_dir}" ]]; then
      for step_dir in "${src_dir}"/step_*; do
        if [[ -d "${step_dir}" ]]; then
          step_base="$(basename "${step_dir}")"
          step_num="${step_base#step_}"
          if [[ "${step_num}" =~ ^[0-9]+$ ]]; then
            dest_ckpt="${target_adapter_dir}/checkpoint-${step_num}"
            mkdir -p "${dest_ckpt}"
            cp -rf "${step_dir}/." "${dest_ckpt}/"
          fi
        fi
      done
    fi
  done
}

# Preemption recovery: restore persisted checkpoints/corpus from Google Drive if present
if [[ -d "${GDRIVE_PERSIST_DIR}" ]]; then
  cp -rn "${GDRIVE_PERSIST_DIR}/." "${MW_PERSIST_DIR}/" 2>/dev/null || true
fi
if [[ -d "${MW_PERSIST_DIR}/b1_corpus" ]] && [[ ! -f "${B1_CORPUS_DIR}/b1_manifest.json" ]]; then
  cp -rf "${MW_PERSIST_DIR}/b1_corpus/." "${B1_CORPUS_DIR}/"
fi
if [[ -d "${MW_PERSIST_DIR}/sft_adapter" ]] && [[ ! -f "${SFT_ADAPTER_DIR}/adapter_model.safetensors" ]]; then
  mkdir -p "${SFT_ADAPTER_DIR}"
  cp -rf "${MW_PERSIST_DIR}/sft_adapter/." "${SFT_ADAPTER_DIR}/"
fi
if [[ -d "${MW_PERSIST_DIR}/dpo_adapter" ]] && [[ ! -f "${DPO_ADAPTER_DIR}/adapter_model.safetensors" ]]; then
  mkdir -p "${DPO_ADAPTER_DIR}"
  cp -rf "${MW_PERSIST_DIR}/dpo_adapter/." "${DPO_ADAPTER_DIR}/"
fi
restore_live_step_checkpoints "${SFT_ADAPTER_DIR}" "${MW_PERSIST_DIR}/live_ckpts/mw-cupid-sft-rslora" "${MW_PERSIST_DIR}/sft_adapter"
restore_live_step_checkpoints "${DPO_ADAPTER_DIR}" "${MW_PERSIST_DIR}/live_ckpts/mw-cupid-dpo-lora" "${MW_PERSIST_DIR}/dpo_adapter"
if [[ -f "${MW_PERSIST_DIR}/b4_raw_glimmer_baseline_replies.json" ]] && [[ ! -f "${BASELINE_REPLIES_JSON}" ]]; then
  cp -f "${MW_PERSIST_DIR}/b4_raw_glimmer_baseline_replies.json" "${BASELINE_REPLIES_JSON}"
fi

# Generate 50-step off-Colab checkpoint sync hook (never echoes or exposes secrets)
SYNC_HOOK_SH="${MW_WORK_DIR}/off_colab_ckpt_sync.sh"
cat >"${SYNC_HOOK_SH}" <<EOF
#!/usr/bin/env bash
set -euo pipefail
CKPT_PATH="\$1"
STEP_NUM="\$2"
STAGE_NAME="\$(basename "\$(dirname "\${CKPT_PATH}")")"
DEST_STAGE="${MW_PERSIST_DIR}/live_ckpts/\${STAGE_NAME}/step_\${STEP_NUM}"
mkdir -p "\${DEST_STAGE}"
cp -rf "\${CKPT_PATH}/." "\${DEST_STAGE}/"
if [[ -d "/content/drive/MyDrive" ]]; then
  mkdir -p "${GDRIVE_PERSIST_DIR}/live_ckpts/\${STAGE_NAME}/step_\${STEP_NUM}"
  cp -rf "\${CKPT_PATH}/." "${GDRIVE_PERSIST_DIR}/live_ckpts/\${STAGE_NAME}/step_\${STEP_NUM}/"
fi
if [[ -n "\${HF_TOKEN:-}" ]]; then
  "${MW_PYTHON}" - "\${CKPT_PATH}" "\${STAGE_NAME}" "\${STEP_NUM}" "${HF_LORA_REPO}" <<'PY'
import os
import sys
from huggingface_hub import HfApi

ckpt_dir, stage_name, step_num, repo_id = sys.argv[1:5]
api = HfApi(token=os.environ["HF_TOKEN"].strip())
api.create_repo(repo_id=repo_id, repo_type="model", private=True, exist_ok=True)
api.upload_folder(
    repo_id=repo_id,
    repo_type="model",
    folder_path=ckpt_dir,
    path_in_repo=f"checkpoints/{stage_name}/step_{step_num}",
    commit_message=f"Auto-backup {stage_name} checkpoint step {step_num}",
)
PY
fi
echo "[Cupid G4] Synced checkpoint step \${STEP_NUM} (\${STAGE_NAME}) off-Colab."
EOF
chmod +x "${SYNC_HOOK_SH}"

# ---------------------------------------------------------------------------
# Step B0: Hardware & Helper Wheels Check + HF Xet Pre-Pull + Autograd Parity Gate
# ---------------------------------------------------------------------------
echo "[Step B0] Checking Colab G4 (96 GB Blackwell) hardware, disk (>= 75 GB), vLLM & Apache-2.0 ML wheels..."
if command -v nvidia-smi >/dev/null 2>&1; then
  nvidia-smi --query-gpu=name,memory.total,memory.used --format=csv,noheader
fi

"${MW_PYTHON}" - "${MW_WORK_DIR}" "${VLLM_BIN}" <<'PY'
import importlib.util
import os
from pathlib import Path
import shutil
import subprocess
import sys

work_dir = Path(sys.argv[1]).resolve()
vllm_bin = sys.argv[2]
free_gb = shutil.disk_usage(work_dir).free / float(1024**3)
if free_gb < 75.0:
    raise SystemExit(
        f"[Step B0] ERROR: Requires >= 75.0 GB free disk space on {work_dir}; detected {free_gb:.2f} GB"
    )
vllm_ok = (
    importlib.util.find_spec("vllm") is not None
    or shutil.which(vllm_bin) is not None
    or Path(vllm_bin).is_file()
)
if not vllm_ok and os.environ.get("MW_ALLOW_NATIVE_ONLY", "").strip() != "1":
    raise SystemExit(
        "[Step B0] ERROR: 'vllm' is required for HER-32B / HER-RM-32B stages (or set MW_ALLOW_NATIVE_ONLY=1)."
    )

# Pin Colab G4 Blackwell CUDA 12.8 torch & transformers versions so pip never downgrades them!
constraints_path = Path("/tmp/mw_core_constraints.txt")
pinned_lines: list[str] = []
for core_pkg in ("torch", "transformers"):
    if importlib.util.find_spec(core_pkg) is not None:
        mod = __import__(core_pkg)
        ver = getattr(mod, "__version__", "")
        if ver:
            pinned_lines.append(f"{core_pkg}=={ver}")
constraints_path.write_text("\n".join(pinned_lines) + ("\n" if pinned_lines else ""), encoding="utf-8")
constraint_args = ["-c", str(constraints_path)] if pinned_lines else []

CORE_WHEELS = [
    ("zstandard", "zstandard>=0.23.0"),
    ("rjieba", "rjieba>=0.2.2"),
    ("ahocorasick_rs", "ahocorasick-rs>=1.0.4"),
    ("huggingface_hub", "huggingface_hub[hf_xet]>=0.27.0"),
    ("peft", "peft>=0.14.0"),
    ("bitsandbytes", "bitsandbytes>=0.45.0"),
    ("datasets", "datasets>=3.1.0"),
]
missing = [spec for mod, spec in CORE_WHEELS if importlib.util.find_spec(mod) is None]
if missing:
    print(f"[Step B0] Installing missing helper packages (pinned core constraints): {missing}")
    subprocess.check_call(
        [sys.executable, "-m", "pip", "install", "--quiet", *constraint_args, *missing]
    )

if importlib.util.find_spec("llmcompressor") is None:
    print("[Step B0] Attempting pinned install of llmcompressor>=0.5.0 (preserving torch/transformers)...")
    rc = subprocess.call(
        [
            sys.executable,
            "-m",
            "pip",
            "install",
            "--quiet",
            *constraint_args,
            "llmcompressor>=0.5.0",
        ]
    )
    if rc != 0:
        print(
            "[Step B0] Notice: llmcompressor conflicts with pinned torch/transformers; "
            "Step B5 will fall back cleanly to bitsandbytes NF4 4-bit exporter."
        )
PY

if [[ "${MW_SKIP_HF_PREFETCH:-0}" != "1" ]]; then
  echo "[Step B0] Pre-fetching ${BASE_MODEL_ID} config, tokenizer & remote modeling code for 2-step architecture smoke..."
  "${MW_PYTHON}" - "${BASE_MODEL_ID}" <<'PY'
import os
import sys
from huggingface_hub import snapshot_download

tok = os.environ.get("HF_TOKEN", "").strip() or None
snapshot_download(
    repo_id=sys.argv[1],
    token=tok,
    allow_patterns=["*.json", "*.py", "*.jinja", "tokenizer*", "*.tiktoken", "*.model", "vocab*", "merges*"],
)
PY
fi

echo "[Step B0] Running chunked-202K-CE autograd parity, 2-step MuseGlimmer arch smoke & Phase A bundle SHA-256 preflight..."
"${MW_PYTHON}" -m ml.lora.train_cupid_glimmer_g4 preflight \
  --archive-path "${RAW_BUNDLE_ARCHIVE}" \
  --bundle-dir "${RAW_BUNDLE_DIR}" \
  --out-manifest "${B0_MANIFEST_JSON}" \
  --base-model "${BASE_MODEL_ID}"

if [[ "${MW_SKIP_HF_PREFETCH:-0}" != "1" ]]; then
  echo "[Step B0] Pre-fetching open-weight Apache-2.0 model weights via HF Xet (disk-aware staged pull)..."
  "${MW_PYTHON}" - "${HF_HOME}" "${BASE_MODEL_ID}" "${DRAFTER_MODEL_ID}" "${HER_TEACHER_MODEL}" "${HER_RM_MODEL}" <<'PY'
import os
from pathlib import Path
import shutil
import sys
from huggingface_hub import snapshot_download

tok = os.environ.get("HF_TOKEN", "").strip() or None
hf_home, base_id, drafter_id, teacher_id, rm_id = sys.argv[1:6]
free_gb = shutil.disk_usage(Path(hf_home)).free / float(1024**3)
repos_to_prefetch = (base_id, teacher_id, rm_id) if free_gb >= 210.0 else (base_id,)
for repo in repos_to_prefetch:
    snapshot_download(repo_id=repo, token=tok)
if free_gb >= 210.0:
    try:
        snapshot_download(repo_id=drafter_id, token=tok)
    except Exception:
        pass
PY
fi

cp -f "${B0_MANIFEST_JSON}" "${MW_PERSIST_DIR}/b0_preflight_manifest.json"
sync_persist_to_gdrive

# ---------------------------------------------------------------------------
# Step B1: HER-32B Grounded Chosen + Raw Glimmer Self-Play Rejected + HER-RM-32B Filter
# ---------------------------------------------------------------------------
if [[ -f "${B1_CORPUS_DIR}/b1_manifest.json" ]] && [[ -f "${BASELINE_REPLIES_JSON}" ]]; then
  echo "[Step B1] Verified SFT+DPO corpus & baseline cache already present — fast-skipping Step B1."
else
  if [[ ! -f "${B1_CORPUS_DIR}/_b1_dpo_chosen_staged.jsonl" ]]; then
    echo "[Step B1a] Serving ${HER_TEACHER_MODEL} on :${HER_TEACHER_PORT} for grounded chosen authoring..."
    stop_gpu_server
    wait_for_vram_below_mib 3500 60
    "${VLLM_BIN}" serve "${HER_TEACHER_MODEL}" \
      --host 127.0.0.1 \
      --port "${HER_TEACHER_PORT}" \
      --dtype bfloat16 \
      --max-model-len 8192 \
      --gpu-memory-utilization 0.88 \
      --trust-remote-code \
      >"${LOG_DIR}/vllm_her_teacher_32b.log" 2>&1 &
    ACTIVE_SERVER_PID="$!"
    wait_for_server_ready "http://127.0.0.1:${HER_TEACHER_PORT}/v1/models" 420

    "${MW_PYTHON}" -m ml.lora.train_cupid_glimmer_g4 synthesize-b1 \
      --b1-stage author_chosen \
      --bundle-dir "${RAW_BUNDLE_DIR}" \
      --out-dir "${B1_CORPUS_DIR}" \
      --her-teacher-base-url "http://127.0.0.1:${HER_TEACHER_PORT}/v1" \
      --her-teacher-model "${HER_TEACHER_MODEL}" \
      --concurrency "${MW_B1_CONCURRENCY:-64}"

    stop_gpu_server "${HER_TEACHER_MODEL}"
    wait_for_vram_below_mib 3500 90 "${HER_TEACHER_MODEL}"

    # Staged disk eviction: evict cached HER-32B (excluding HER-RM-32B) when free space < 110 GB
    "${MW_PYTHON}" - "${HF_HOME}" "${MW_WORK_DIR}" <<'PY'
from pathlib import Path
import shutil
import sys

hf_root = Path(sys.argv[1])
work_root = Path(sys.argv[2])
min_free_gb = min(
    shutil.disk_usage(hf_root).free / float(1024**3),
    shutil.disk_usage(work_root).free / float(1024**3),
)
if min_free_gb < 110.0:
    for search_dir in (hf_root, hf_root / "hub"):
        if not search_dir.is_dir():
            continue
        for cand in search_dir.glob("models--*HER-32B*"):
            if "HER-RM-32B" in cand.name:
                continue
            print(f"[Step B1a] Evicting cached teacher weights {cand} (free={min_free_gb:.1f} GB < 110 GB)...")
            shutil.rmtree(cand, ignore_errors=True)
PY
  fi

  if [[ ! -f "${B1_CORPUS_DIR}/_b1_dpo_harvested_staged.jsonl" ]] || [[ ! -f "${BASELINE_REPLIES_JSON}" ]]; then
    echo "[Step B1b] Serving raw ${BASE_MODEL_ID} on :${RAW_GLIMMER_PORT} for self-play negatives & baseline cache..."
    stop_gpu_server
    wait_for_vram_below_mib 3500 60
    launch_glimmer_endpoint_with_fallback "${RAW_GLIMMER_PORT}" "raw-muse-glimmer-30b" "" "${LOG_DIR}/raw_glimmer_30b.log"

    if [[ ! -f "${B1_CORPUS_DIR}/_b1_dpo_harvested_staged.jsonl" ]]; then
      "${MW_PYTHON}" -m ml.lora.train_cupid_glimmer_g4 synthesize-b1 \
        --b1-stage harvest_rejected \
        --bundle-dir "${RAW_BUNDLE_DIR}" \
        --out-dir "${B1_CORPUS_DIR}" \
        --raw-glimmer-base-url "http://127.0.0.1:${RAW_GLIMMER_PORT}/v1" \
        --raw-glimmer-model "raw-muse-glimmer-30b" \
        --concurrency "${MW_B1_CONCURRENCY:-32}"
    fi

    if [[ ! -f "${BASELINE_REPLIES_JSON}" ]]; then
      "${MW_PYTHON}" -m ml.lora.eval_cupid_muse_g4 generate-baseline \
        --bundle-dir "${RAW_BUNDLE_DIR}" \
        --base-url "http://127.0.0.1:${RAW_GLIMMER_PORT}/v1" \
        --model-name "raw-muse-glimmer-30b" \
        --out-json "${BASELINE_REPLIES_JSON}" \
        --concurrency "${MW_B4_CONCURRENCY:-16}"
      cp -f "${BASELINE_REPLIES_JSON}" "${MW_PERSIST_DIR}/b4_raw_glimmer_baseline_replies.json"
    fi

    stop_gpu_server "raw-muse-glimmer-30b"
    wait_for_vram_below_mib 3500 90 "raw-muse-glimmer-30b"
  fi

  if [[ ! -f "${B1_CORPUS_DIR}/b1_manifest.json" ]]; then
    echo "[Step B1c] Serving ${HER_RM_MODEL} on :${HER_RM_PORT} for margin >= 0.20 rubric preference filtering..."
    stop_gpu_server
    wait_for_vram_below_mib 3500 60
    "${VLLM_BIN}" serve "${HER_RM_MODEL}" \
      --host 127.0.0.1 \
      --port "${HER_RM_PORT}" \
      --dtype bfloat16 \
      --max-model-len 8192 \
      --gpu-memory-utilization 0.88 \
      --trust-remote-code \
      >"${LOG_DIR}/vllm_her_rm_32b_b1.log" 2>&1 &
    ACTIVE_SERVER_PID="$!"
    wait_for_server_ready "http://127.0.0.1:${HER_RM_PORT}/v1/models" 420

    "${MW_PYTHON}" -m ml.lora.train_cupid_glimmer_g4 synthesize-b1 \
      --b1-stage filter_rm \
      --bundle-dir "${RAW_BUNDLE_DIR}" \
      --out-dir "${B1_CORPUS_DIR}" \
      --her-rm-base-url "http://127.0.0.1:${HER_RM_PORT}/v1" \
      --her-rm-model "${HER_RM_MODEL}" \
      --concurrency "${MW_B1_RM_CONCURRENCY:-64}"

    stop_gpu_server "${HER_RM_MODEL}"
    wait_for_vram_below_mib 3500 90 "${HER_RM_MODEL}"
  fi

  mkdir -p "${MW_PERSIST_DIR}/b1_corpus"
  cp -rf "${B1_CORPUS_DIR}/." "${MW_PERSIST_DIR}/b1_corpus/"
  sync_persist_to_gdrive

  if [[ -n "${HF_TOKEN:-}" ]]; then
    echo "[Backup #1] Uploading verified SFT+DPO corpus to Private HF ${HF_CORPUS_REPO}..."
    "${MW_PYTHON}" - "${B1_CORPUS_DIR}" "${HF_CORPUS_REPO}" <<'PY'
import os
import sys
from pathlib import Path
from huggingface_hub import HfApi

b1_dir = Path(sys.argv[1])
repo_id = sys.argv[2]
api = HfApi(token=os.environ["HF_TOKEN"].strip())
api.create_repo(repo_id=repo_id, repo_type="dataset", private=True, exist_ok=True)
for fname in (
    "sft_train_verified.jsonl",
    "sft_val_verified.jsonl",
    "dpo_train_verified.jsonl",
    "dpo_val_verified.jsonl",
    "b1_manifest.json",
):
    fpath = b1_dir / fname
    if fpath.is_file():
        api.upload_file(
            path_or_fileobj=str(fpath),
            path_in_repo=fname,
            repo_id=repo_id,
            repo_type="dataset",
        )
PY
  fi
fi

# ---------------------------------------------------------------------------
# Step B2: Stage-1 4,096-Packed BF16 rsLoRA Multi-Step ATEM Soul SFT
# ---------------------------------------------------------------------------
if [[ "${TRAIN_MODE}" == "full_two_stage" ]]; then
  if [[ "${MW_FORCE_RETRAIN:-0}" != "1" ]] && [[ -f "${SFT_ADAPTER_DIR}/adapter_model.safetensors" ]] && [[ -f "${SFT_ADAPTER_DIR}/sft_training_summary.json" ]]; then
    echo "[Step B2] Stage-1 packed SFT adapter verified at ${SFT_ADAPTER_DIR} — fast-skipping Step B2."
  else
    echo "[Step B2] Running 4,096-packed full BF16 rsLoRA Stage-1 ATEM Soul SFT (chunked 202K CE)..."
    stop_gpu_server
    wait_for_vram_below_mib 3500 60
    "${MW_PYTHON}" -m ml.lora.train_cupid_glimmer_g4 sft \
      --base-model "${BASE_MODEL_ID}" \
      --sft-train-jsonl "${B1_CORPUS_DIR}/sft_train_verified.jsonl" \
      --sft-val-jsonl "${B1_CORPUS_DIR}/sft_val_verified.jsonl" \
      --output-dir "${SFT_ADAPTER_DIR}" \
      --max-seq-len 4096 \
      --micro-batch-size 2 \
      --grad-accum-steps 4 \
      --epochs 1.5 \
      --lr 2e-4 \
      --chunk-tokens 512 \
      --save-steps 50 \
      --sync-hook-cmd "${SYNC_HOOK_SH}"
  fi
  copy_clean_adapter_without_checkpoints "${SFT_ADAPTER_DIR}" "${MW_PERSIST_DIR}/sft_adapter"
  sync_persist_to_gdrive
  if [[ -n "${HF_TOKEN:-}" ]]; then
    echo "[Backup #2] Uploading Stage-1 packed SFT BF16 rsLoRA to Private HF ${HF_LORA_REPO}..."
    "${MW_PYTHON}" - "${MW_PERSIST_DIR}/sft_adapter" "${HF_LORA_REPO}" <<'PY'
import os
import sys
from huggingface_hub import HfApi

adapter_dir, repo_id = sys.argv[1:3]
api = HfApi(token=os.environ["HF_TOKEN"].strip())
api.create_repo(repo_id=repo_id, repo_type="model", private=True, exist_ok=True)
api.upload_folder(
    repo_id=repo_id,
    repo_type="model",
    folder_path=adapter_dir,
    path_in_repo="sft_adapter",
    ignore_patterns=["checkpoint-*", "checkpoint-*/**"],
    commit_message="Upload Stage-1 Cupid Muse-Glimmer-1.5-30B packed SFT BF16 rsLoRA adapter",
)
PY
  fi
fi

# ---------------------------------------------------------------------------
# Step B3: Stage-2 Precomputed-Ref DPO+RPO (full_two_stage) or ORPO (orpo_fast)
# ---------------------------------------------------------------------------
if [[ "${MW_FORCE_RETRAIN:-0}" != "1" ]] && [[ -f "${DPO_ADAPTER_DIR}/adapter_model.safetensors" ]] && [[ -f "${DPO_ADAPTER_DIR}/dpo_training_summary.json" ]]; then
  echo "[Step B3] Stage-2 BF16 LoRA adapter verified at ${DPO_ADAPTER_DIR} — fast-skipping Step B3."
else
  echo "[Step B3] Running Stage-2 preference alignment (--mode ${TRAIN_MODE})..."
  stop_gpu_server
  wait_for_vram_below_mib 3500 60
  DPO_ARGS=(
    -m ml.lora.train_cupid_glimmer_g4 dpo
    --mode "${TRAIN_MODE}"
    --base-model "${BASE_MODEL_ID}"
    --dpo-train-jsonl "${B1_CORPUS_DIR}/dpo_train_verified.jsonl"
    --output-dir "${DPO_ADAPTER_DIR}"
    --ref-cache-path "${REF_CACHE_NPZ}"
    --max-seq-len 4096
    --micro-batch-size 1
    --grad-accum-steps 16
    --epochs 1.5
    --lr 5e-6
    --beta 0.1
    --rpo-alpha 0.2
    --chunk-tokens 512
    --save-steps 50
    --sync-hook-cmd "${SYNC_HOOK_SH}"
  )
  if [[ "${TRAIN_MODE}" == "full_two_stage" ]]; then
    DPO_ARGS+=(--sft-adapter-dir "${SFT_ADAPTER_DIR}")
  fi
  "${MW_PYTHON}" "${DPO_ARGS[@]}"
fi

copy_clean_adapter_without_checkpoints "${DPO_ADAPTER_DIR}" "${MW_PERSIST_DIR}/dpo_adapter"
sync_persist_to_gdrive

if [[ -n "${HF_TOKEN:-}" ]]; then
  echo "[Backup #3] Uploading Stage-2 lossless BF16 LoRA to Private HF ${HF_LORA_REPO}..."
  "${MW_PYTHON}" - "${MW_PERSIST_DIR}/dpo_adapter" "${HF_LORA_REPO}" <<'PY'
import os
import sys
from huggingface_hub import HfApi

adapter_dir, repo_id = sys.argv[1:3]
api = HfApi(token=os.environ["HF_TOKEN"].strip())
api.create_repo(repo_id=repo_id, repo_type="model", private=True, exist_ok=True)
api.upload_folder(
    repo_id=repo_id,
    repo_type="model",
    folder_path=adapter_dir,
    path_in_repo="adapter",
    ignore_patterns=["checkpoint-*", "checkpoint-*/**"],
    commit_message="Upload Stage-2 Cupid Muse-Glimmer-1.5-30B BF16 rsLoRA adapter",
)
PY
fi

# ---------------------------------------------------------------------------
# Step B4: Sequential :8009 7-Gate Live Agentic Holdout Eval + Swapped HER-RM-32B Judge
# ---------------------------------------------------------------------------
if "${MW_PYTHON}" -m ml.lora.eval_cupid_muse_g4 verify-report --report-json "${HOLDOUT_REPORT_JSON}" >/dev/null 2>&1; then
  echo "[Step B4] Signed 7/7 Holdout Report already verified at ${HOLDOUT_REPORT_JSON} — fast-skipping Step B4."
else
  echo "[Step B4.1] Launching candidate mw-cupid-dpo-lora on :${CUPID_PORT}..."
  stop_gpu_server
  wait_for_vram_below_mib 3500 60
  launch_glimmer_endpoint_with_fallback "${CUPID_PORT}" "mw-cupid-dpo-lora" "${DPO_ADAPTER_DIR}" "${LOG_DIR}/cupid_candidate_8009.log"

  echo "[Step B4.1] Running 240 blind holdout live AgentMemorySandbox + post-forget + Golden-125 eval..."
  "${MW_PYTHON}" -m ml.lora.eval_cupid_muse_g4 generate-candidate \
    --bundle-dir "${RAW_BUNDLE_DIR}" \
    --base-url "http://127.0.0.1:${CUPID_PORT}/v1" \
    --model-name "mw-cupid-dpo-lora" \
    --out-json "${CANDIDATE_OUTCOMES_JSON}" \
    --concurrency "${MW_B4_CONCURRENCY:-16}"

  echo "[Step B4.2] Cleanly shutting down :${CUPID_PORT} to reclaim full 96 GB VRAM for HER-RM-32B..."
  stop_gpu_server "mw-cupid-dpo-lora"
  wait_for_vram_below_mib 3500 90 "mw-cupid-dpo-lora"

  echo "[Step B4.3] Launching ${HER_RM_MODEL} on :${HER_RM_PORT} for dual-pass position-swapped Gate-3 judge..."
  "${VLLM_BIN}" serve "${HER_RM_MODEL}" \
    --host 127.0.0.1 \
    --port "${HER_RM_PORT}" \
    --dtype bfloat16 \
    --max-model-len 8192 \
    --gpu-memory-utilization 0.88 \
    --trust-remote-code \
    >"${LOG_DIR}/vllm_her_rm_32b_b4.log" 2>&1 &
  ACTIVE_SERVER_PID="$!"
  wait_for_server_ready "http://127.0.0.1:${HER_RM_PORT}/v1/models" 420

  # Exits non-zero (code 2) immediately if ANY of Gates 1..7 fails its Spec Section-7 threshold!
  "${MW_PYTHON}" -m ml.lora.eval_cupid_muse_g4 judge-and-verify \
    --bundle-dir "${RAW_BUNDLE_DIR}" \
    --candidate-json "${CANDIDATE_OUTCOMES_JSON}" \
    --baseline-json "${BASELINE_REPLIES_JSON}" \
    --her-rm-base-url "http://127.0.0.1:${HER_RM_PORT}/v1" \
    --her-rm-model "${HER_RM_MODEL}" \
    --out-report-json "${HOLDOUT_REPORT_JSON}" \
    --out-report-md "${HOLDOUT_REPORT_MD}" \
    --concurrency "${MW_B4_RM_CONCURRENCY:-32}"

  stop_gpu_server "${HER_RM_MODEL}"
  wait_for_vram_below_mib 3500 90 "${HER_RM_MODEL}"
fi

cp -f "${HOLDOUT_REPORT_MD}" "${MW_PERSIST_DIR}/reports/live_cupid_muse_glimmer_30b_7gate_report.md"

"${MW_PYTHON}" - "${MW_PERSIST_DIR}" "${LORA_BUNDLE_ZST}" <<'PY'
import sys
import tarfile
from pathlib import Path
import zstandard as zstd

persist_dir = Path(sys.argv[1])
out_zst = Path(sys.argv[2])


def _skip_step_ckpts(ti: tarfile.TarInfo) -> tarfile.TarInfo | None:
    if any(part.startswith("checkpoint-") for part in Path(ti.name).parts):
        return None
    return ti


cctx = zstd.ZstdCompressor(level=6)
with out_zst.open("wb") as fh, cctx.stream_writer(fh) as zw, tarfile.open(fileobj=zw, mode="w|") as tf:
    for rel in (
        "dpo_adapter",
        "reports/holdout_7gate_report.json",
        "reports/live_cupid_muse_glimmer_30b_7gate_report.md",
    ):
        target = persist_dir / rel
        if target.exists():
            tf.add(str(target), arcname=rel, filter=_skip_step_ckpts)
print(f"[Backup #4a] Packaged {out_zst} ({out_zst.stat().st_size} bytes)")
PY

sync_persist_to_gdrive
if [[ -n "${HF_TOKEN:-}" ]]; then
  echo "[Backup #4a] Uploading signed 7-Gate Holdout Report & BF16 LoRA bundle to Private HF ${HF_LORA_REPO}..."
  "${MW_PYTHON}" - "${MW_PERSIST_DIR}" "${LORA_BUNDLE_ZST}" "${HF_LORA_REPO}" <<'PY'
import os
import sys
from pathlib import Path
from huggingface_hub import HfApi

persist_dir = Path(sys.argv[1])
bundle_zst = Path(sys.argv[2])
repo_id = sys.argv[3]
api = HfApi(token=os.environ["HF_TOKEN"].strip())
api.create_repo(repo_id=repo_id, repo_type="model", private=True, exist_ok=True)
for rel_src, repo_dst in (
    (bundle_zst, bundle_zst.name),
    (persist_dir / "reports" / "holdout_7gate_report.json", "holdout_7gate_report.json"),
    (
        persist_dir / "reports" / "live_cupid_muse_glimmer_30b_7gate_report.md",
        "live_cupid_muse_glimmer_30b_7gate_report.md",
    ),
):
    if rel_src.is_file():
        api.upload_file(
            path_or_fileobj=str(rel_src),
            path_in_repo=repo_dst,
            repo_id=repo_id,
            repo_type="model",
        )
PY
fi

# ---------------------------------------------------------------------------
# Step B5: User-Confirmed Option B — Merge & Export 24 GB L4-Ready W4A16 4-Bit Whole Model
# ---------------------------------------------------------------------------
echo "[Step B5] Evicting exclusive HER-RM-32B HF cache blobs to guarantee >135 GiB free disk for BF16 merge + W4A16..."
stop_gpu_server
wait_for_vram_below_mib 3500 60
"${MW_PYTHON}" - "${HF_HOME}" <<'PY'
import shutil
import sys
from pathlib import Path

hub = Path(sys.argv[1]) / "hub"
target = hub / "models--ChengyuDu0123--HER-RM-32B"
if target.exists():
    def _repo_blobs(repo_dir: Path) -> set[Path]:
        out: set[Path] = set()
        snaps = repo_dir / "snapshots"
        if snaps.exists():
            for p in snaps.rglob("*"):
                if p.is_symlink():
                    try:
                        out.add(p.resolve())
                    except OSError:
                        pass
        return out

    target_blobs = _repo_blobs(target)
    other_blobs: set[Path] = set()
    for d in hub.iterdir():
        if d.is_dir() and d.name.startswith("models--") and d != target:
            other_blobs |= _repo_blobs(d)
    freed = 0
    for b in target_blobs - other_blobs:
        if b.exists():
            freed += b.stat().st_size
            b.unlink()
    shutil.rmtree(target)
    print(f"[Step B5] Evicted HER-RM-32B exclusive blobs: freed={freed / float(1024**3):.2f} GiB")
PY

echo "[Step B5] Merging BF16 LoRA & exporting 24 GB L4-ready W4A16 4-bit model (< 20 GB smoke gate)..."

EXPORT_ARGS=(
  -m ml.lora.export_cupid_4bit_g4 export
  --base-model "${BASE_MODEL_ID}"
  --lora-adapter-dir "${DPO_ADAPTER_DIR}"
  --sft-calibration-jsonl "${B1_CORPUS_DIR}/sft_train_verified.jsonl"
  --merged-bf16-dir "${MERGED_BF16_DIR}"
  --export-4bit-dir "${W4A16_EXPORT_DIR}"
  --hf-repo-id "${HF_W4A16_REPO}"
)
if [[ -n "${HF_TOKEN:-}" ]]; then
  EXPORT_ARGS+=(--push-to-hf)
fi
"${MW_PYTHON}" "${EXPORT_ARGS[@]}"

cp -f "${W4A16_EXPORT_DIR}/export_manifest.json" "${MW_PERSIST_DIR}/reports/w4a16_export_manifest.json"
if [[ -d "${MERGED_BF16_DIR}" ]] && "${MW_PYTHON}" - "${W4A16_EXPORT_DIR}/export_manifest.json" "${MW_WORK_DIR}" <<'PY'
import json
from pathlib import Path
import shutil
import sys

manifest = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
free_gb = shutil.disk_usage(Path(sys.argv[2])).free / float(1024**3)
sys.exit(0 if (manifest.get("verified") is True and free_gb < 110.0) else 1)
PY
then
  echo "[Step B5] Evicting temporary BF16 merge directory ${MERGED_BF16_DIR} (free space < 110 GB)..."
  rm -rf "${MERGED_BF16_DIR}"
fi

# Write Devbox pull manifest & strictly verify 7/7 Gate PASS + Off-Colab Checksums BEFORE unassign!
"${MW_PYTHON}" - "${MW_PERSIST_DIR}" "${GDRIVE_PERSIST_DIR}" "${LORA_BUNDLE_ZST}" "${HOLDOUT_REPORT_JSON}" "${W4A16_EXPORT_DIR}/export_manifest.json" "${DEVBOX_PULL_MANIFEST}" "${HF_LORA_REPO}" "${HF_W4A16_REPO}" <<'PY'
import datetime as dt
import hashlib
import json
import os
import sys
from pathlib import Path

(
    persist_str,
    gdrive_str,
    lora_zst_str,
    report_json_str,
    export_manifest_str,
    pull_manifest_str,
    hf_lora_repo,
    hf_w4a16_repo,
) = sys.argv[1:9]

report_path = Path(report_json_str)
lora_zst_path = Path(lora_zst_str)
export_manifest_path = Path(export_manifest_str)
pull_manifest_path = Path(pull_manifest_str)
gdrive_dir = Path(gdrive_str)

report_data = json.loads(report_path.read_text(encoding="utf-8"))
if report_data.get("gates", {}).get("all_seven_gates_passed") is not True:
    raise SystemExit("BLOCKED: all_seven_gates_passed is NOT True; aborting before G4 unassign!")

export_data = json.loads(export_manifest_path.read_text(encoding="utf-8"))
if export_data.get("verified") is not True or not export_data.get("safetensors_sha256"):
    raise SystemExit("BLOCKED: W4A16 <20 GB L4-envelope export_manifest is not verified!")

lora_zst_sha = hashlib.sha256(lora_zst_path.read_bytes()).hexdigest()
report_file_sha = hashlib.sha256(report_path.read_bytes()).hexdigest()
export_manifest_sha = hashlib.sha256(export_manifest_path.read_bytes()).hexdigest()

off_colab_targets: list[str] = []
if Path("/content/drive/MyDrive").is_dir():
    gdrive_dir.mkdir(parents=True, exist_ok=True)
    gdrive_zst = gdrive_dir / lora_zst_path.name
    if not gdrive_zst.is_file() or hashlib.sha256(gdrive_zst.read_bytes()).hexdigest() != lora_zst_sha:
        gdrive_zst.write_bytes(lora_zst_path.read_bytes())
    if hashlib.sha256(gdrive_zst.read_bytes()).hexdigest() != lora_zst_sha:
        raise SystemExit("BLOCKED: Google Drive off-Colab checksum verification failed!")
    off_colab_targets.append(f"gdrive:{gdrive_zst}")

hf_commits: dict[str, str] = {}
raw_hf_tok = os.environ.get("HF_TOKEN", "").strip()
if raw_hf_tok:
    from huggingface_hub import HfApi

    api = HfApi(token=raw_hf_tok)
    for repo_id in (hf_lora_repo, hf_w4a16_repo):
        info = api.repo_info(repo_id=repo_id, repo_type="model")
        sha = str(getattr(info, "sha", "") or "")
        if not sha:
            raise SystemExit(f"BLOCKED: Remote HF repo {repo_id} missing verified commit SHA!")
        hf_commits[repo_id] = sha
        off_colab_targets.append(f"hf:{repo_id}@{sha}")

if os.environ.get("MW_DEVBOX_PULLED_CONFIRMED", "0") == "1":
    off_colab_targets.append("devbox:pull_confirmed")
if not off_colab_targets:
    raise SystemExit(
        "BLOCKED: Zero off-Colab backup targets verified (neither Google Drive nor Private HF); "
        "refusing auto-unassign to prevent losing /mnt/local-scratch artifacts!"
    )

pull_manifest = {
    "generated_at_utc": dt.datetime.now(dt.UTC).isoformat(),
    "all_seven_gates_passed": True,
    "w4a16_l4_20gb_verified": True,
    "lora_bundle_path": str(lora_zst_path),
    "lora_bundle_sha256": lora_zst_sha,
    "holdout_7gate_report_sha256": report_file_sha,
    "w4a16_export_manifest_sha256": export_manifest_sha,
    "hf_lora_repo": hf_lora_repo,
    "hf_w4a16_repo": hf_w4a16_repo,
    "hf_verified_commits": hf_commits,
    "off_colab_verified_targets": off_colab_targets,
}
pull_manifest_path.write_text(json.dumps(pull_manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
PY

sync_persist_to_gdrive

echo "[Cupid G4] All 7 Quantitative Release Gates PASSED & off-Colab checksums verified!"
if [[ "${MW_SKIP_AUTO_UNASSIGN:-0}" != "1" ]]; then
  echo "[Cupid G4] Issuing clean Colab G4 runtime unassign (POST http://172.28.0.1:8011/unassign)..."
  curl -fsS -X POST "http://172.28.0.1:8011/unassign" >/dev/null 2>&1 || true
fi
