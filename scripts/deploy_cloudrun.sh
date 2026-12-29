#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
cd "$REPO_ROOT"

DEFAULT_DEV_KEK_HEX="0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
DEFAULT_DEV_JWT_SECRET="mindweave-dev-jwt-secret-change-in-production-32bytes!"
DEFAULT_DEV_APP_DB_URL="postgresql+asyncpg://mindweave_app:mindweave_app@127.0.0.1:55432/mindweave"

DEPLOY_MODE="${DEPLOY_MODE:-prod}"
SERVICE_NAME="${SERVICE_NAME:-mindweave-backend}"
REGION="${REGION:-asia-east1}"

to_lower() {
  printf '%s' "$1" | tr '[:upper:]' '[:lower:]'
}

is_truthy() {
  case "$(to_lower "${1:-}")" in
    1|true|yes|on) return 0 ;;
    *) return 1 ;;
  esac
}

die() {
  echo "❌ [deploy_cloudrun] $*" >&2
  exit 1
}

if [[ "$DEPLOY_MODE" != "prod" && "$DEPLOY_MODE" != "demo" ]]; then
  die "Unsupported DEPLOY_MODE='${DEPLOY_MODE}'. Allowed values: 'prod' (default) or 'demo' (explicit ephemeral opt-in)."
fi

# Build --update-env-vars (non-destructive; uses ^|^ delimiter so JSON arrays with commas and DB URLs with @ pass intact)
# and --set-secrets lists BEFORE invoking any gcloud command (fail-closed validation).
ENV_ITEMS=()
SECRET_ITEMS=()

add_env() {
  local key="$1"
  local val="$2"
  if [[ "$val" == *"|"* ]]; then
    die "Environment value for ${key} must not contain the delimiter character '|'."
  fi
  ENV_ITEMS+=("${key}=${val}")
}

add_secret() {
  local key="$1"
  local secret_ref="$2"
  SECRET_ITEMS+=("${key}=${secret_ref}")
}

has_secret_binding() {
  local key="$1"
  if [[ "${#SECRET_ITEMS[@]}" -eq 0 ]]; then
    return 1
  fi
  local item
  for item in "${SECRET_ITEMS[@]}"; do
    if [[ "$item" == "${key}="* ]]; then
      return 0
    fi
  done
  return 1
}

# Support optional comma-separated Secret Manager bindings via CLOUDRUN_SECRETS (e.g. "MINDWEAVE_KEK_HEX=kek:latest,...")
if [[ -n "${CLOUDRUN_SECRETS:-}" ]]; then
  IFS=',' read -r -a _raw_secrets <<< "$CLOUDRUN_SECRETS"
  for _pair in "${_raw_secrets[@]}"; do
    [[ -n "$_pair" ]] && SECRET_ITEMS+=("$_pair")
  done
fi

[[ -n "${MINDWEAVE_APP_DATABASE_URL_SECRET:-}" ]] && add_secret "MINDWEAVE_APP_DATABASE_URL" "$MINDWEAVE_APP_DATABASE_URL_SECRET"
[[ -n "${MINDWEAVE_SYSTEM_DATABASE_URL_SECRET:-}" ]] && add_secret "MINDWEAVE_SYSTEM_DATABASE_URL" "$MINDWEAVE_SYSTEM_DATABASE_URL_SECRET"
[[ -n "${MINDWEAVE_MIGRATION_DATABASE_URL_SECRET:-}" ]] && add_secret "MINDWEAVE_MIGRATION_DATABASE_URL" "$MINDWEAVE_MIGRATION_DATABASE_URL_SECRET"
[[ -n "${MINDWEAVE_KEK_HEX_SECRET:-}" ]] && add_secret "MINDWEAVE_KEK_HEX" "$MINDWEAVE_KEK_HEX_SECRET"
[[ -n "${MINDWEAVE_JWT_SECRET_SECRET:-}" ]] && add_secret "MINDWEAVE_JWT_SECRET" "$MINDWEAVE_JWT_SECRET_SECRET"
[[ -n "${MINDWEAVE_GEMINI_API_KEY_SECRET:-}" ]] && add_secret "MINDWEAVE_GEMINI_API_KEY" "$MINDWEAVE_GEMINI_API_KEY_SECRET"
[[ -n "${MINDWEAVE_DASHSCOPE_API_KEY_SECRET:-}" ]] && add_secret "MINDWEAVE_DASHSCOPE_API_KEY" "$MINDWEAVE_DASHSCOPE_API_KEY_SECRET"
[[ -n "${MINDWEAVE_ARK_API_KEY_SECRET:-}" ]] && add_secret "MINDWEAVE_ARK_API_KEY" "$MINDWEAVE_ARK_API_KEY_SECRET"
[[ -n "${MINDWEAVE_DEEPSEEK_API_KEY_SECRET:-}" ]] && add_secret "MINDWEAVE_DEEPSEEK_API_KEY" "$MINDWEAVE_DEEPSEEK_API_KEY_SECRET"
[[ -n "${MINDWEAVE_SMTP_PASSWORD_SECRET:-}" ]] && add_secret "MINDWEAVE_SMTP_PASSWORD" "$MINDWEAVE_SMTP_PASSWORD_SECRET"
[[ -n "${MINDWEAVE_S3_ACCESS_KEY_ID_SECRET:-}" ]] && add_secret "MINDWEAVE_S3_ACCESS_KEY_ID" "$MINDWEAVE_S3_ACCESS_KEY_ID_SECRET"
[[ -n "${MINDWEAVE_S3_SECRET_ACCESS_KEY_SECRET:-}" ]] && add_secret "MINDWEAVE_S3_SECRET_ACCESS_KEY" "$MINDWEAVE_S3_SECRET_ACCESS_KEY_SECRET"
[[ -n "${MINDWEAVE_APNS_PRIVATE_KEY_PEM_SECRET:-}" ]] && add_secret "MINDWEAVE_APNS_PRIVATE_KEY_PEM" "$MINDWEAVE_APNS_PRIVATE_KEY_PEM_SECRET"
[[ -n "${MINDWEAVE_WEB_PUSH_VAPID_PRIVATE_KEY_SECRET:-}" ]] && add_secret "MINDWEAVE_WEB_PUSH_VAPID_PRIVATE_KEY" "$MINDWEAVE_WEB_PUSH_VAPID_PRIVATE_KEY_SECRET"

CORS_ORIGINS_VALUE="${MINDWEAVE_CORS_ORIGINS:-${CORS_ORIGINS:-}}"

if [[ "$DEPLOY_MODE" == "prod" ]]; then
  TARGET_ENV="${MINDWEAVE_ENVIRONMENT:-staging}"
  if [[ "$TARGET_ENV" == "dev" || "$TARGET_ENV" == "test" ]]; then
    die "DEPLOY_MODE=prod forbids MINDWEAVE_ENVIRONMENT='${TARGET_ENV}'. Use 'staging' or 'prod_cn' (or explicitly opt into DEPLOY_MODE=demo for ephemeral staging)."
  fi

  if is_truthy "${MINDWEAVE_ALLOW_EPHEMERAL_DEMO:-false}"; then
    die "DEPLOY_MODE=prod forbids MINDWEAVE_ALLOW_EPHEMERAL_DEMO=true."
  fi
  if is_truthy "${MINDWEAVE_EXPOSE_DEV_OTP_IN_RESPONSE:-false}"; then
    die "DEPLOY_MODE=prod forbids MINDWEAVE_EXPOSE_DEV_OTP_IN_RESPONSE=true."
  fi
  if is_truthy "${MINDWEAVE_ALLOW_DEV_MOCK_APPLE_AUTH:-false}"; then
    die "DEPLOY_MODE=prod forbids MINDWEAVE_ALLOW_DEV_MOCK_APPLE_AUTH=true."
  fi
  if [[ -n "${GEMINI_API_KEY:-}" || -n "${MINDWEAVE_GEMINI_API_KEY:-}" ]]; then
    die "Plaintext GEMINI_API_KEY CLI injection is forbidden in DEPLOY_MODE=prod (BE-16). Bind MINDWEAVE_GEMINI_API_KEY_SECRET=<secret-name>:latest via Secret Manager instead."
  fi

  # External managed DB URLs required (either via Secret Manager or explicit env var)
  if ! has_secret_binding "MINDWEAVE_APP_DATABASE_URL"; then
    [[ -n "${MINDWEAVE_APP_DATABASE_URL:-}" ]] || die "DEPLOY_MODE=prod requires MINDWEAVE_APP_DATABASE_URL_SECRET (recommended) or MINDWEAVE_APP_DATABASE_URL."
    if [[ "${MINDWEAVE_APP_DATABASE_URL}" == "$DEFAULT_DEV_APP_DB_URL" ]]; then
      die "MINDWEAVE_APP_DATABASE_URL must not use the local dev default URL in production."
    fi
    add_env "MINDWEAVE_APP_DATABASE_URL" "$MINDWEAVE_APP_DATABASE_URL"
  fi

  if ! has_secret_binding "MINDWEAVE_SYSTEM_DATABASE_URL"; then
    [[ -n "${MINDWEAVE_SYSTEM_DATABASE_URL:-}" ]] || die "DEPLOY_MODE=prod requires MINDWEAVE_SYSTEM_DATABASE_URL_SECRET (recommended) or MINDWEAVE_SYSTEM_DATABASE_URL."
    add_env "MINDWEAVE_SYSTEM_DATABASE_URL" "$MINDWEAVE_SYSTEM_DATABASE_URL"
  fi

  if ! has_secret_binding "MINDWEAVE_MIGRATION_DATABASE_URL" && [[ -n "${MINDWEAVE_MIGRATION_DATABASE_URL:-}" ]]; then
    add_env "MINDWEAVE_MIGRATION_DATABASE_URL" "$MINDWEAVE_MIGRATION_DATABASE_URL"
  fi

  # Strong KEK & JWT secrets required (Secret Manager strongly preferred; reject repo defaults)
  if ! has_secret_binding "MINDWEAVE_KEK_HEX"; then
    [[ -n "${MINDWEAVE_KEK_HEX:-}" ]] || die "DEPLOY_MODE=prod requires MINDWEAVE_KEK_HEX_SECRET (recommended) or strong MINDWEAVE_KEK_HEX."
    if [[ "${MINDWEAVE_KEK_HEX}" == "$DEFAULT_DEV_KEK_HEX" ]]; then
      die "MINDWEAVE_KEK_HEX must not equal repository public DEFAULT_DEV_KEK_HEX."
    fi
    if [[ ! "${MINDWEAVE_KEK_HEX}" =~ ^[0-9a-fA-F]{64}$ ]]; then
      die "MINDWEAVE_KEK_HEX must be exactly 64 hex characters."
    fi
    echo "⚠️  Warning: Passing MINDWEAVE_KEK_HEX via env var; Secret Manager (MINDWEAVE_KEK_HEX_SECRET) is strongly recommended." >&2
    add_env "MINDWEAVE_KEK_HEX" "$MINDWEAVE_KEK_HEX"
  fi

  if ! has_secret_binding "MINDWEAVE_JWT_SECRET"; then
    [[ -n "${MINDWEAVE_JWT_SECRET:-}" ]] || die "DEPLOY_MODE=prod requires MINDWEAVE_JWT_SECRET_SECRET (recommended) or strong MINDWEAVE_JWT_SECRET."
    if [[ "${MINDWEAVE_JWT_SECRET}" == "$DEFAULT_DEV_JWT_SECRET" ]]; then
      die "MINDWEAVE_JWT_SECRET must not equal repository public DEFAULT_DEV_JWT_SECRET."
    fi
    if [[ "${#MINDWEAVE_JWT_SECRET}" -lt 32 ]]; then
      die "MINDWEAVE_JWT_SECRET must be at least 32 characters."
    fi
    echo "⚠️  Warning: Passing MINDWEAVE_JWT_SECRET via env var; Secret Manager (MINDWEAVE_JWT_SECRET_SECRET) is strongly recommended." >&2
    add_env "MINDWEAVE_JWT_SECRET" "$MINDWEAVE_JWT_SECRET"
  fi

  # Explicit non-wildcard CORS origins required
  if [[ -z "$CORS_ORIGINS_VALUE" ]]; then
    die "DEPLOY_MODE=prod requires explicit CORS_ORIGINS / MINDWEAVE_CORS_ORIGINS (e.g. '[\"https://mindweave.example.com\"]')."
  fi
  if [[ "$CORS_ORIGINS_VALUE" == *"*"* ]]; then
    die "DEPLOY_MODE=prod forbids wildcard CORS_ORIGINS ('*'). Provide an explicit origin allowlist."
  fi

  BLOB_STORAGE_DIR="${MINDWEAVE_BLOB_STORAGE_DIR:-/var/lib/mindweave/blobs}"
  case "$BLOB_STORAGE_DIR" in
    /tmp|/tmp/*|/dev/shm|/dev/shm/*)
      die "DEPLOY_MODE=prod forbids volatile tmpfs MINDWEAVE_BLOB_STORAGE_DIR='${BLOB_STORAGE_DIR}'."
      ;;
  esac

  BLOB_BACKEND="${MINDWEAVE_BLOB_STORAGE_BACKEND:-local}"
  if [[ "$BLOB_BACKEND" == "s3" ]]; then
    [[ -n "${MINDWEAVE_S3_BUCKET:-}" ]] || die "DEPLOY_MODE=prod with MINDWEAVE_BLOB_STORAGE_BACKEND=s3 requires MINDWEAVE_S3_BUCKET."
    [[ -n "${MINDWEAVE_S3_ENDPOINT_URL:-}" ]] || die "DEPLOY_MODE=prod with MINDWEAVE_BLOB_STORAGE_BACKEND=s3 requires MINDWEAVE_S3_ENDPOINT_URL."
    if ! has_secret_binding "MINDWEAVE_S3_ACCESS_KEY_ID" && [[ -z "${MINDWEAVE_S3_ACCESS_KEY_ID:-}" ]]; then
      die "DEPLOY_MODE=prod with MINDWEAVE_BLOB_STORAGE_BACKEND=s3 requires MINDWEAVE_S3_ACCESS_KEY_ID_SECRET (or MINDWEAVE_S3_ACCESS_KEY_ID)."
    fi
    if ! has_secret_binding "MINDWEAVE_S3_SECRET_ACCESS_KEY" && [[ -z "${MINDWEAVE_S3_SECRET_ACCESS_KEY:-}" ]]; then
      die "DEPLOY_MODE=prod with MINDWEAVE_BLOB_STORAGE_BACKEND=s3 requires MINDWEAVE_S3_SECRET_ACCESS_KEY_SECRET (or MINDWEAVE_S3_SECRET_ACCESS_KEY)."
    fi
    add_env "MINDWEAVE_BLOB_STORAGE_BACKEND" "s3"
    add_env "MINDWEAVE_S3_BUCKET" "$MINDWEAVE_S3_BUCKET"
    add_env "MINDWEAVE_S3_ENDPOINT_URL" "$MINDWEAVE_S3_ENDPOINT_URL"
    [[ -n "${MINDWEAVE_S3_REGION:-}" ]] && add_env "MINDWEAVE_S3_REGION" "$MINDWEAVE_S3_REGION"
  elif is_truthy "${ALLOW_SINGLE_NODE_LOCAL_BLOBS:-false}"; then
    MAX_INSTANCES="1"
    add_env "MINDWEAVE_BLOB_STORAGE_BACKEND" "local"
    add_env "MINDWEAVE_ALLOW_LOCAL_BLOB_STORAGE_IN_PROD" "true"
  else
    die "DEPLOY_MODE=prod forbids ephemeral local blob storage across Cloud Run instances. Configure MINDWEAVE_BLOB_STORAGE_BACKEND=s3 (with S3/OSS/R2 bucket & Secret Manager keys) or explicitly set ALLOW_SINGLE_NODE_LOCAL_BLOBS=true (forces MAX_INSTANCES=1)."
  fi

  add_env "MINDWEAVE_ENVIRONMENT" "$TARGET_ENV"
  add_env "MINDWEAVE_ALLOW_EPHEMERAL_DEMO" "false"
  add_env "MINDWEAVE_EXPOSE_DEV_OTP_IN_RESPONSE" "false"
  add_env "MINDWEAVE_ALLOW_DEV_MOCK_APPLE_AUTH" "false"
  add_env "MINDWEAVE_CORS_ORIGINS" "$CORS_ORIGINS_VALUE"
  add_env "MINDWEAVE_BLOB_STORAGE_DIR" "$BLOB_STORAGE_DIR"

  if [[ -n "${MINDWEAVE_APPLE_ALLOWED_AUDIENCES:-}" ]]; then
    add_env "MINDWEAVE_APPLE_ALLOWED_AUDIENCES" "$MINDWEAVE_APPLE_ALLOWED_AUDIENCES"
  fi
  if [[ -n "${MINDWEAVE_AI_PRIMARY_PROVIDER:-}" ]]; then
    add_env "MINDWEAVE_AI_PRIMARY_PROVIDER" "$MINDWEAVE_AI_PRIMARY_PROVIDER"
  fi
  if [[ -n "${MINDWEAVE_AI_FALLBACK_PROVIDER:-}" ]]; then
    add_env "MINDWEAVE_AI_FALLBACK_PROVIDER" "$MINDWEAVE_AI_FALLBACK_PROVIDER"
  fi
  if [[ -n "${MINDWEAVE_SMTP_HOST:-}" ]]; then
    add_env "MINDWEAVE_SMTP_HOST" "$MINDWEAVE_SMTP_HOST"
  fi
  if [[ -n "${MINDWEAVE_SMTP_PORT:-}" ]]; then
    add_env "MINDWEAVE_SMTP_PORT" "$MINDWEAVE_SMTP_PORT"
  fi
  if [[ -n "${MINDWEAVE_SMTP_FROM:-}" ]]; then
    add_env "MINDWEAVE_SMTP_FROM" "$MINDWEAVE_SMTP_FROM"
  fi

  if [[ -n "${MINDWEAVE_APP_DATABASE_URL:-}" ]] && [[ -n "${MINDWEAVE_SYSTEM_DATABASE_URL:-}" ]] && [[ "${MINDWEAVE_APP_DATABASE_URL}" == "${MINDWEAVE_SYSTEM_DATABASE_URL}" ]]; then
    die "DEPLOY_MODE=prod forbids reusing the same DB credentials for MINDWEAVE_APP_DATABASE_URL (NOBYPASSRLS) and MINDWEAVE_SYSTEM_DATABASE_URL (BYPASSRLS)."
  fi

  MEMORY="${MEMORY:-2Gi}"
  CPU="${CPU:-1}"
  MIN_INSTANCES="${MIN_INSTANCES:-1}"
  MAX_INSTANCES="${MAX_INSTANCES:-4}"
else
  # --------------------------------------------------------------------------
  # EXPLICIT OPT-IN EPHEMERAL DEMO MODE (DEPLOY_MODE=demo)
  # --------------------------------------------------------------------------
  cat >&2 <<'BANNER'
==============================================================================
⚠️  WARNING: DEPLOY_MODE=demo — EPHEMERAL STAGING / DEMO DEPLOYMENT ONLY!
  * Embedded PG15 is ephemeral: ALL DATA WILL BE LOST on scale-to-zero/redeploy.
  * Random per-deploy KEK & JWT secrets will be generated if not supplied.
  * NEVER use DEPLOY_MODE=demo for production user traffic.
==============================================================================
BANNER

  if ! has_secret_binding "MINDWEAVE_KEK_HEX"; then
    if [[ "${MINDWEAVE_KEK_HEX:-}" == "$DEFAULT_DEV_KEK_HEX" ]]; then
      die "MINDWEAVE_KEK_HEX must not equal repository public DEFAULT_DEV_KEK_HEX even in DEPLOY_MODE=demo."
    fi
    DEMO_KEK_HEX="${MINDWEAVE_KEK_HEX:-$(python3 -c 'import secrets; print(secrets.token_hex(32))')}"
    if [[ ! "$DEMO_KEK_HEX" =~ ^[0-9a-fA-F]{64}$ ]]; then
      die "MINDWEAVE_KEK_HEX must be exactly 64 hex characters."
    fi
    add_env "MINDWEAVE_KEK_HEX" "$DEMO_KEK_HEX"
  fi

  if ! has_secret_binding "MINDWEAVE_JWT_SECRET"; then
    if [[ "${MINDWEAVE_JWT_SECRET:-}" == "$DEFAULT_DEV_JWT_SECRET" ]]; then
      die "MINDWEAVE_JWT_SECRET must not equal repository public DEFAULT_DEV_JWT_SECRET even in DEPLOY_MODE=demo."
    fi
    DEMO_JWT_SECRET="${MINDWEAVE_JWT_SECRET:-$(python3 -c 'import secrets; print(secrets.token_urlsafe(48))')}"
    if [[ "${#DEMO_JWT_SECRET}" -lt 32 ]]; then
      die "MINDWEAVE_JWT_SECRET must be at least 32 characters."
    fi
    add_env "MINDWEAVE_JWT_SECRET" "$DEMO_JWT_SECRET"
  fi

  add_env "MINDWEAVE_ENVIRONMENT" "dev"
  add_env "MINDWEAVE_ALLOW_EPHEMERAL_DEMO" "true"
  add_env "MINDWEAVE_EXPOSE_DEV_OTP_IN_RESPONSE" "${MINDWEAVE_EXPOSE_DEV_OTP_IN_RESPONSE:-false}"
  add_env "MINDWEAVE_ALLOW_DEV_MOCK_APPLE_AUTH" "false"
  add_env "MINDWEAVE_BLOB_STORAGE_DIR" "${MINDWEAVE_BLOB_STORAGE_DIR:-/var/lib/mindweave/blobs}"
  if [[ -n "$CORS_ORIGINS_VALUE" ]]; then
    if [[ "$CORS_ORIGINS_VALUE" == *"*"* ]]; then
      die "Wildcard CORS_ORIGINS ('*') is forbidden even in DEPLOY_MODE=demo."
    fi
    add_env "MINDWEAVE_CORS_ORIGINS" "$CORS_ORIGINS_VALUE"
  fi

  MEMORY="${MEMORY:-1Gi}"
  CPU="${CPU:-1}"
  MIN_INSTANCES="${MIN_INSTANCES:-0}"
  MAX_INSTANCES="${MAX_INSTANCES:-1}"
fi

# Resolve GCP Project ID
PROJECT_ID="${PROJECT_ID:-$(gcloud config get-value project 2>/dev/null || true)}"
if [[ -z "$PROJECT_ID" || "$PROJECT_ID" == "(unset)" ]]; then
  echo "🔍 正在自动检测你账号下的 Google Cloud / AI Studio 项目..."
  PROJECT_ID="$(gcloud projects list --filter="lifecycleState:ACTIVE" --format="value(projectId)" --limit=1 2>/dev/null || true)"
  if [[ -z "$PROJECT_ID" ]]; then
    die "未检测到可用的 Google Cloud 项目。请先设置 PROJECT_ID=<你的项目ID>。"
  fi
  gcloud config set project "$PROJECT_ID" >/dev/null
fi

echo "🚀 目标 Google Cloud 项目: ${PROJECT_ID} (区域: ${REGION}, 模式: ${DEPLOY_MODE})"
echo "⏳ 正在开启 Cloud Run / Cloud Build / Secret Manager 服务接口..."
gcloud services enable \
  run.googleapis.com \
  cloudbuild.googleapis.com \
  artifactregistry.googleapis.com \
  secretmanager.googleapis.com \
  --project "$PROJECT_ID" \
  --quiet

ENV_VARS_ARG="^|^$(IFS='|'; echo "${ENV_ITEMS[*]}")"

DEPLOY_ARGS=(
  run deploy "$SERVICE_NAME"
  --source .
  --project "$PROJECT_ID"
  --region "$REGION"
  --platform managed
  --execution-environment gen2
  --cpu-boost
  --allow-unauthenticated
  --memory "$MEMORY"
  --cpu "$CPU"
  --min-instances "$MIN_INSTANCES"
  --max-instances "$MAX_INSTANCES"
  --timeout 300
  --port 8000
  --update-env-vars "$ENV_VARS_ARG"
  --quiet
)

if [[ "${#SECRET_ITEMS[@]}" -gt 0 ]]; then
  SECRETS_ARG="$(IFS=','; echo "${SECRET_ITEMS[*]}")"
  DEPLOY_ARGS+=(--set-secrets "$SECRETS_ARG")
fi

if [[ -n "${CLOUD_SQL_INSTANCES:-}" ]]; then
  DEPLOY_ARGS+=(--add-cloudsql-instances "$CLOUD_SQL_INSTANCES")
fi

echo "📦 正在构建容器并部署至 Google Cloud Run..."
gcloud "${DEPLOY_ARGS[@]}"

if [[ "$DEPLOY_MODE" == "prod" ]] && ! is_truthy "${MINDWEAVE_EMBED_WORKER_IN_API:-false}" && [[ "${DEPLOY_WORKER:-true}" != "false" ]]; then
  WORKER_SERVICE_NAME="${WORKER_SERVICE_NAME:-${SERVICE_NAME}-worker}"
  WORKER_DEPLOY_ARGS=(
    run deploy "$WORKER_SERVICE_NAME"
    --source .
    --project "$PROJECT_ID"
    --region "$REGION"
    --platform managed
    --execution-environment gen2
    --no-allow-unauthenticated
    --no-cpu-throttling
    --memory "${WORKER_MEMORY:-1Gi}"
    --cpu "${WORKER_CPU:-1}"
    --min-instances 1
    --max-instances "${WORKER_MAX_INSTANCES:-1}"
    --command python
    --args "-m,mindweave.workers"
    --update-env-vars "$ENV_VARS_ARG"
    --quiet
  )
  if [[ "${#SECRET_ITEMS[@]}" -gt 0 ]]; then
    WORKER_DEPLOY_ARGS+=(--set-secrets "$SECRETS_ARG")
  fi
  if [[ -n "${CLOUD_SQL_INSTANCES:-}" ]]; then
    WORKER_DEPLOY_ARGS+=(--add-cloudsql-instances "$CLOUD_SQL_INSTANCES")
  fi
  echo "⚙️  正在部署后台异步任务 Worker 服务 (${WORKER_SERVICE_NAME})..."
  gcloud "${WORKER_DEPLOY_ARGS[@]}"
fi

SERVICE_URL="$(gcloud run services describe "$SERVICE_NAME" --project "$PROJECT_ID" --region "$REGION" --format="value(status.url)")"
if [[ -z "$SERVICE_URL" ]]; then
  die "Failed to resolve deployed Cloud Run SERVICE_URL."
fi

echo "🔎 正在执行发布后 OpenAPI 与 Lumina v16 契约冒烟校验 (${SERVICE_URL})..."
bash "${SCRIPT_DIR}/verify_live_openapi.sh" "$SERVICE_URL"

echo ""
echo "=================================================================="
echo "✅ MindWeave (心络) 部署与契约校验通过！(模式: ${DEPLOY_MODE})"
echo "🌐 服务地址       : ${SERVICE_URL}"
echo "🩺 健康探针       : ${SERVICE_URL}/healthz"
echo "🩺 数据库就绪探针 : ${SERVICE_URL}/readyz"
echo "=================================================================="
