#!/usr/bin/env bash
set -euo pipefail

DEFAULT_DEV_KEK_HEX="0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
DEFAULT_DEV_JWT_SECRET="mindweave-dev-jwt-secret-change-in-production-32bytes!"
DEFAULT_DEV_APP_DB_URL="postgresql+asyncpg://mindweave_app:mindweave_app@127.0.0.1:55432/mindweave"

PG_BIN_DIR="${MINDWEAVE_PG_BIN_DIR:-/usr/lib/postgresql/15/bin}"
LOCAL_PGDATA="${MINDWEAVE_LOCAL_PGDATA:-/var/lib/mindweave/pgdata}"
LOCAL_PGPORT="${MINDWEAVE_LOCAL_PGPORT:-55432}"

# Fail-closed default: never silently default to `dev`.
ENVIRONMENT="${MINDWEAVE_ENVIRONMENT:-staging}"
export MINDWEAVE_ENVIRONMENT="$ENVIRONMENT"

ALLOW_EPHEMERAL_DEMO="${MINDWEAVE_ALLOW_EPHEMERAL_DEMO:-false}"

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
  echo "[mindweave] FATAL: $*" >&2
  exit 1
}

# Explicit opt-in ephemeral demo mode requires ALL THREE:
#   1. MINDWEAVE_ENVIRONMENT=dev
#   2. MINDWEAVE_ALLOW_EPHEMERAL_DEMO=true
#   3. No external MINDWEAVE_APP_DATABASE_URL configured
# Every other invocation runs in strict fail-closed production mode.
IS_EPHEMERAL_DEMO="false"
if [[ "$ENVIRONMENT" == "dev" ]] && is_truthy "$ALLOW_EPHEMERAL_DEMO" && [[ -z "${MINDWEAVE_APP_DATABASE_URL:-}" ]]; then
  IS_EPHEMERAL_DEMO="true"
fi

# Never silently forge MINDWEAVE_GEMINI_PAID_TIER_ACKNOWLEDGED=true or downgrade AI fallback to `fake` (BE-16).
if [[ "$IS_EPHEMERAL_DEMO" != "true" ]]; then
  # --------------------------------------------------------------------------
  # PRODUCTION MODE (Default) — Fail-Closed Hardening (MW-002, MW-003, MW-006)
  # --------------------------------------------------------------------------
  if is_truthy "$ALLOW_EPHEMERAL_DEMO" && [[ "$ENVIRONMENT" != "dev" ]]; then
    die "MINDWEAVE_ALLOW_EPHEMERAL_DEMO=true is strictly forbidden when MINDWEAVE_ENVIRONMENT='${ENVIRONMENT}' (only permitted with MINDWEAVE_ENVIRONMENT=dev)."
  fi

  if [[ -z "${MINDWEAVE_APP_DATABASE_URL:-}" ]]; then
    die "MINDWEAVE_APP_DATABASE_URL is required in production mode. Configure an external managed PostgreSQL database (or explicitly set MINDWEAVE_ENVIRONMENT=dev AND MINDWEAVE_ALLOW_EPHEMERAL_DEMO=true for ephemeral demo mode)."
  fi

  if [[ -z "${MINDWEAVE_SYSTEM_DATABASE_URL:-}" ]]; then
    die "MINDWEAVE_SYSTEM_DATABASE_URL is required in production mode."
  fi

  if [[ "$ENVIRONMENT" != "dev" ]] && [[ "${MINDWEAVE_APP_DATABASE_URL}" == "$DEFAULT_DEV_APP_DB_URL" ]]; then
    die "MINDWEAVE_APP_DATABASE_URL must not use the repository default local dev credentials in '${ENVIRONMENT}' mode."
  fi

  if is_truthy "${MINDWEAVE_MIGRATE_ON_BOOT:-false}" && [[ -z "${MINDWEAVE_MIGRATION_DATABASE_URL:-}" ]]; then
    die "MINDWEAVE_MIGRATION_DATABASE_URL is required when MINDWEAVE_MIGRATE_ON_BOOT=true in production mode."
  fi

  if [[ -z "${MINDWEAVE_KEK_HEX:-}" ]]; then
    die "MINDWEAVE_KEK_HEX is required in production mode (64 hex chars; generate with: python3 -c 'import secrets; print(secrets.token_hex(32))')."
  fi
  if [[ "${MINDWEAVE_KEK_HEX}" == "$DEFAULT_DEV_KEK_HEX" ]]; then
    die "MINDWEAVE_KEK_HEX must not equal the repository public DEFAULT_DEV_KEK_HEX."
  fi
  if [[ ! "${MINDWEAVE_KEK_HEX}" =~ ^[0-9a-fA-F]{64}$ ]]; then
    die "MINDWEAVE_KEK_HEX must be exactly 64 hexadecimal characters (256-bit key)."
  fi

  if [[ -z "${MINDWEAVE_JWT_SECRET:-}" ]]; then
    die "MINDWEAVE_JWT_SECRET is required in production mode (>= 32 characters)."
  fi
  if [[ "${MINDWEAVE_JWT_SECRET}" == "$DEFAULT_DEV_JWT_SECRET" ]]; then
    die "MINDWEAVE_JWT_SECRET must not equal the repository public DEFAULT_DEV_JWT_SECRET."
  fi
  if [[ "${#MINDWEAVE_JWT_SECRET}" -lt 32 ]]; then
    die "MINDWEAVE_JWT_SECRET must be at least 32 characters long."
  fi

  # Hard-lock dev auth shortcuts OFF in production mode.
  export MINDWEAVE_EXPOSE_DEV_OTP_IN_RESPONSE="${MINDWEAVE_EXPOSE_DEV_OTP_IN_RESPONSE:-false}"
  export MINDWEAVE_ALLOW_DEV_MOCK_APPLE_AUTH="${MINDWEAVE_ALLOW_DEV_MOCK_APPLE_AUTH:-false}"

  if is_truthy "$MINDWEAVE_EXPOSE_DEV_OTP_IN_RESPONSE"; then
    die "MINDWEAVE_EXPOSE_DEV_OTP_IN_RESPONSE=true is strictly forbidden in production mode."
  fi
  if is_truthy "$MINDWEAVE_ALLOW_DEV_MOCK_APPLE_AUTH"; then
    die "MINDWEAVE_ALLOW_DEV_MOCK_APPLE_AUTH=true is strictly forbidden in production mode."
  fi

  # Refuse wildcard CORS in production mode (never default to ["*"]).
  if [[ -n "${MINDWEAVE_CORS_ORIGINS:-}" ]] && [[ "${MINDWEAVE_CORS_ORIGINS}" == *"*"* ]]; then
    die "Wildcard MINDWEAVE_CORS_ORIGINS ('*') is strictly forbidden in production mode; configure explicit origins."
  fi

  # Persistent blob storage default (NEVER /tmp/mindweave-blobs tmpfs).
  BLOB_DIR="${MINDWEAVE_BLOB_STORAGE_DIR:-/var/lib/mindweave/blobs}"
  case "$BLOB_DIR" in
    /tmp|/tmp/*|/dev/shm|/dev/shm/*)
      die "MINDWEAVE_BLOB_STORAGE_DIR='${BLOB_DIR}' points to volatile in-memory tmpfs (/tmp or /dev/shm), which causes OOM crashes and permanent data loss on Cloud Run gen2. Mount persistent storage (e.g. /var/lib/mindweave/blobs)."
      ;;
  esac
  export MINDWEAVE_BLOB_STORAGE_DIR="$BLOB_DIR"
  mkdir -p "$MINDWEAVE_BLOB_STORAGE_DIR"

  if is_truthy "${MINDWEAVE_MIGRATE_ON_BOOT:-false}"; then
    echo "[mindweave] Acquiring PostgreSQL advisory lock for alembic upgrade head..." >&2
    python3 - <<'PY'
import os, subprocess, sys
mig_url = os.environ.get("MINDWEAVE_MIGRATION_DATABASE_URL", "")
if mig_url:
    import asyncio, asyncpg
    dsn = mig_url
    for prefix in ("postgresql+asyncpg://", "postgresql+psycopg://", "postgresql+psycopg2://"):
        if dsn.startswith(prefix):
            dsn = "postgresql://" + dsn[len(prefix):]
            break
    async def _run() -> None:
        conn = await asyncpg.connect(dsn, statement_cache_size=0)
        locked = False
        try:
            await conn.execute("SET lock_timeout = '30s'")
            await conn.execute("SELECT pg_advisory_lock(84291731)")
            locked = True
            res = subprocess.run(["alembic", "upgrade", "head"], check=False)
            if res.returncode != 0:
                sys.exit(res.returncode)
        finally:
            if locked:
                await conn.execute("SELECT pg_advisory_unlock(84291731)")
            await conn.close()
    asyncio.run(_run())
else:
    res = subprocess.run(["alembic", "upgrade", "head"], check=False)
    if res.returncode != 0:
        sys.exit(res.returncode)
PY
  fi

  # MW-006: --no-access-log prevents raw query strings (?token=, ?uid=&exp=&sig=) from leaking to stdout;
  # --proxy-headers ensures Cloud Run / reverse-proxy client IP & HTTPS proto are honored safely.
  exec uvicorn mindweave.main:app \
    --host 0.0.0.0 \
    --port "${PORT:-8000}" \
    --proxy-headers \
    --forwarded-allow-ips "${MINDWEAVE_FORWARDED_ALLOW_IPS:-*}" \
    --no-access-log
fi

# ----------------------------------------------------------------------------
# EXPLICIT OPT-IN EPHEMERAL DEMO MODE (MINDWEAVE_ENVIRONMENT=dev AND MINDWEAVE_ALLOW_EPHEMERAL_DEMO=true)
# ----------------------------------------------------------------------------
cat >&2 <<'BANNER'
==============================================================================
[mindweave] WARNING: EPHEMERAL DEMO MODE ACTIVE (EMBEDDED POSTGRESQL 15)
  * ALL accounts, memories, photos, and reminders WILL BE LOST on restart.
  * NEVER enable MINDWEAVE_ALLOW_EPHEMERAL_DEMO=true for production traffic.
==============================================================================
BANNER

if [[ ! -x "$PG_BIN_DIR/initdb" ]] || [[ ! -x "$PG_BIN_DIR/postgres" ]] || [[ ! -x "$PG_BIN_DIR/pg_ctl" ]]; then
  die "Embedded PostgreSQL 15 binaries not found in ${PG_BIN_DIR}."
fi

BLOB_DIR="${MINDWEAVE_BLOB_STORAGE_DIR:-/var/lib/mindweave/blobs}"
export MINDWEAVE_BLOB_STORAGE_DIR="$BLOB_DIR"
mkdir -p "$MINDWEAVE_BLOB_STORAGE_DIR"

# Refuse repo public dev secrets even in demo mode; generate fresh per-boot secrets if omitted.
if [[ "${MINDWEAVE_KEK_HEX:-}" == "$DEFAULT_DEV_KEK_HEX" ]]; then
  die "MINDWEAVE_KEK_HEX must not equal the repository public DEFAULT_DEV_KEK_HEX even in demo mode."
fi
if [[ -z "${MINDWEAVE_KEK_HEX:-}" ]]; then
  MINDWEAVE_KEK_HEX="$(python3 -c 'import secrets; print(secrets.token_hex(32))')"
  export MINDWEAVE_KEK_HEX
  echo "[mindweave] Generated ephemeral per-boot MINDWEAVE_KEK_HEX for demo mode." >&2
fi

if [[ "${MINDWEAVE_JWT_SECRET:-}" == "$DEFAULT_DEV_JWT_SECRET" ]]; then
  die "MINDWEAVE_JWT_SECRET must not equal the repository public DEFAULT_DEV_JWT_SECRET even in demo mode."
fi
if [[ -z "${MINDWEAVE_JWT_SECRET:-}" ]]; then
  MINDWEAVE_JWT_SECRET="$(python3 -c 'import secrets; print(secrets.token_urlsafe(48))')"
  export MINDWEAVE_JWT_SECRET
  echo "[mindweave] Generated ephemeral per-boot MINDWEAVE_JWT_SECRET for demo mode." >&2
fi

PG_STARTED_BY_ENTRYPOINT="false"
UVICORN_PID=""

cleanup_ephemeral_pg() {
  local exit_code=$?
  trap - TERM INT EXIT
  if [[ -n "$UVICORN_PID" ]] && kill -0 "$UVICORN_PID" 2>/dev/null; then
    kill -TERM "$UVICORN_PID" 2>/dev/null || true
    wait "$UVICORN_PID" 2>/dev/null || true
  fi
  if [[ "$PG_STARTED_BY_ENTRYPOINT" == "true" ]] && [[ -x "$PG_BIN_DIR/pg_ctl" ]]; then
    echo "[mindweave] Gracefully stopping embedded PostgreSQL 15..." >&2
    "$PG_BIN_DIR/pg_ctl" -D "$LOCAL_PGDATA" -m fast -w stop >/dev/null 2>&1 || true
  fi
  exit "$exit_code"
}
trap cleanup_ephemeral_pg TERM INT EXIT

PG_APP_PASS="$(python3 -c 'import secrets; print(secrets.token_hex(16))')"
PG_SYS_PASS="$(python3 -c 'import secrets; print(secrets.token_hex(16))')"
PG_OWN_PASS="$(python3 -c 'import secrets; print(secrets.token_hex(16))')"

if ! "$PG_BIN_DIR/pg_isready" -h 127.0.0.1 -p "$LOCAL_PGPORT" >/dev/null 2>&1; then
  echo "[mindweave] Bootstrapping ephemeral embedded PostgreSQL 15 in ${LOCAL_PGDATA}..." >&2
  if [[ ! -s "$LOCAL_PGDATA/PG_VERSION" ]]; then
    mkdir -p "$LOCAL_PGDATA"
    chmod 700 "$LOCAL_PGDATA"
    "$PG_BIN_DIR/initdb" \
      -D "$LOCAL_PGDATA" \
      --username=postgres \
      --auth-local=trust \
      --auth-host=scram-sha-256 \
      --encoding=UTF8 \
      --locale=C.UTF-8 >/dev/null
  fi
  rm -f "$LOCAL_PGDATA/postmaster.pid"
  "$PG_BIN_DIR/pg_ctl" \
    -D "$LOCAL_PGDATA" \
    -o "-p ${LOCAL_PGPORT} -h 127.0.0.1 -k /tmp -c dynamic_shared_memory_type=mmap -c shared_buffers=64MB" \
    -w -t 30 start >/dev/null
  PG_STARTED_BY_ENTRYPOINT="true"
fi

psql -h /tmp -p "$LOCAL_PGPORT" -U postgres -d postgres \
  -v own_pass="$PG_OWN_PASS" \
  -v app_pass="$PG_APP_PASS" \
  -v sys_pass="$PG_SYS_PASS" <<'SQL' >/dev/null
SELECT format('CREATE ROLE mindweave_owner LOGIN PASSWORD %L CREATEDB', :'own_pass')
WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'mindweave_owner')\gexec
SELECT format('ALTER ROLE mindweave_owner WITH PASSWORD %L', :'own_pass')\gexec

SELECT format('CREATE ROLE mindweave_app LOGIN PASSWORD %L NOSUPERUSER NOBYPASSRLS', :'app_pass')
WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'mindweave_app')\gexec
SELECT format('ALTER ROLE mindweave_app WITH PASSWORD %L', :'app_pass')\gexec

SELECT format('CREATE ROLE mindweave_system LOGIN PASSWORD %L NOSUPERUSER BYPASSRLS', :'sys_pass')
WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'mindweave_system')\gexec
SELECT format('ALTER ROLE mindweave_system WITH PASSWORD %L', :'sys_pass')\gexec

SELECT 'CREATE DATABASE mindweave OWNER mindweave_owner'
WHERE NOT EXISTS (SELECT 1 FROM pg_database WHERE datname = 'mindweave')\gexec
SQL

psql -h /tmp -p "$LOCAL_PGPORT" -U postgres -d mindweave <<'SQL' >/dev/null
GRANT ALL PRIVILEGES ON DATABASE mindweave TO mindweave_owner;
ALTER SCHEMA public OWNER TO mindweave_owner;
GRANT USAGE, CREATE ON SCHEMA public TO mindweave_owner;
GRANT USAGE ON SCHEMA public TO mindweave_app, mindweave_system;
SQL

export MINDWEAVE_APP_DATABASE_URL="postgresql+asyncpg://mindweave_app:${PG_APP_PASS}@127.0.0.1:${LOCAL_PGPORT}/mindweave"
export MINDWEAVE_SYSTEM_DATABASE_URL="postgresql+asyncpg://mindweave_system:${PG_SYS_PASS}@127.0.0.1:${LOCAL_PGPORT}/mindweave"
export MINDWEAVE_MIGRATION_DATABASE_URL="postgresql+asyncpg://mindweave_owner:${PG_OWN_PASS}@127.0.0.1:${LOCAL_PGPORT}/mindweave"
export MINDWEAVE_MIGRATE_ON_BOOT="true"
export MINDWEAVE_EMBED_WORKER_IN_API="${MINDWEAVE_EMBED_WORKER_IN_API:-true}"
export MINDWEAVE_EXPOSE_DEV_OTP_IN_RESPONSE="${MINDWEAVE_EXPOSE_DEV_OTP_IN_RESPONSE:-false}"
export MINDWEAVE_ALLOW_DEV_MOCK_APPLE_AUTH="${MINDWEAVE_ALLOW_DEV_MOCK_APPLE_AUTH:-false}"

echo "[mindweave] Running alembic upgrade head..." >&2
alembic upgrade head

uvicorn mindweave.main:app \
  --host 0.0.0.0 \
  --port "${PORT:-8000}" \
  --proxy-headers \
  --forwarded-allow-ips "${MINDWEAVE_FORWARDED_ALLOW_IPS:-*}" \
  --no-access-log &
UVICORN_PID=$!

wait "$UVICORN_PID"
