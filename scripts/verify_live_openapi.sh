#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"

BASE_URL="${1:-https://mindweave-backend-kou46qyjxa-de.a.run.app}"
BASE_URL="${BASE_URL%/}"
REPO_OPENAPI="${REPO_OPENAPI_PATH:-${REPO_ROOT}/openapi/openapi.json}"
TIMEOUT_SECS="${VERIFY_TIMEOUT_SECONDS:-15}"

if [[ ! -f "$REPO_OPENAPI" ]]; then
  echo "❌ [verify_live_openapi] Repo OpenAPI snapshot not found: ${REPO_OPENAPI}" >&2
  exit 1
fi

TMP_DIR="$(mktemp -d)"
cleanup() {
  rm -rf "$TMP_DIR"
}
trap cleanup EXIT

FAILURES=0
pass() {
  echo "✅ [PASS] $*"
}
fail() {
  echo "❌ [FAIL] $*" >&2
  FAILURES=$((FAILURES + 1))
}

http_get() {
  local url="$1"
  local out_file="$2"
  curl -sS --max-time "$TIMEOUT_SECS" -o "$out_file" -w "%{http_code}" "$url" || echo "000"
}

echo "🔎 Verifying MindWeave deployment alignment: ${BASE_URL}"
echo "   Repo OpenAPI baseline: ${REPO_OPENAPI}"

# 1. /readyz must return HTTP 200 and status=ready
READY_OK=0
READY_CODE="$(http_get "${BASE_URL}/readyz" "${TMP_DIR}/readyz.json")"
if [[ "$READY_CODE" == "200" ]] && python3 -c '
import json, sys
data = json.load(open(sys.argv[1], encoding="utf-8"))
assert data.get("status") == "ready", f"unexpected readyz payload: {data!r}"
' "${TMP_DIR}/readyz.json" 2>/dev/null; then
  READY_OK=1
  pass "GET /readyz -> 200 (status=ready)"
else
  fail "GET /readyz -> HTTP ${READY_CODE} (expected 200 with status=ready)"
fi

# 2. /healthz must return HTTP 200 (or Google Cloud Run GFE edge-intercepted HTML 404 ONLY when /readyz is 200)
HEALTH_CODE="$(http_get "${BASE_URL}/healthz" "${TMP_DIR}/healthz.json")"
if [[ "$HEALTH_CODE" == "200" ]] && python3 -c '
import json, sys
data = json.load(open(sys.argv[1], encoding="utf-8"))
assert data.get("status") == "ok", f"unexpected healthz payload: {data!r}"
' "${TMP_DIR}/healthz.json" 2>/dev/null; then
  pass "GET /healthz -> 200 (status=ok)"
elif [[ "$HEALTH_CODE" == "404" && "$READY_OK" == "1" ]] && python3 -c '
import pathlib, sys
body = pathlib.Path(sys.argv[1]).read_text(encoding="utf-8", errors="replace")
low = body.lower()
assert ("<html" in low and "google" in low and "/healthz" in body)
' "${TMP_DIR}/healthz.json" 2>/dev/null; then
  pass "GET /healthz -> 404 (Google Cloud Run GFE reserved path; service verified ready via /readyz)"
else
  fail "GET /healthz -> HTTP ${HEALTH_CODE} (expected 200 with status=ok)"
fi

# 3. GET / must serve v16 Lumina HTML (app.mjs, glebTriDock, dockCupidOrb) and NOT legacy pre-v16 shell
ROOT_CODE="$(http_get "${BASE_URL}/" "${TMP_DIR}/root.html")"
if [[ "$ROOT_CODE" != "200" ]]; then
  fail "GET / -> HTTP ${ROOT_CODE} (expected 200)"
else
  if python3 - "${TMP_DIR}/root.html" <<'PY'
import pathlib, sys
html = pathlib.Path(sys.argv[1]).read_text(encoding="utf-8", errors="replace")
required = ["app.mjs", "glebTriDock", "dockCupidOrb"]
missing = [tok for tok in required if tok not in html]
legacy_markers = ["./scripts/main.js", 'data-journal-edition="cotton"']
found_legacy = [tok for tok in legacy_markers if tok in html]
if missing:
    print(f"Missing v16 Lumina HTML markers: {missing}", file=sys.stderr)
    sys.exit(1)
if found_legacy:
    print(f"Detected legacy pre-v16 HTML markers: {found_legacy}", file=sys.stderr)
    sys.exit(1)
PY
  then
    pass "GET / -> 200 v16 Lumina HTML verified (app.mjs, glebTriDock, dockCupidOrb)"
  else
    fail "GET / HTML drifted from v16 Lumina baseline"
  fi
fi

# 4. Static v16 module /scripts/app.mjs must be served (HTTP 200)
APP_MJS_CODE="$(http_get "${BASE_URL}/scripts/app.mjs" "${TMP_DIR}/app.mjs")"
if [[ "$APP_MJS_CODE" == "200" ]] && [[ -s "${TMP_DIR}/app.mjs" ]]; then
  pass "GET /scripts/app.mjs -> 200 (non-empty ES module)"
else
  fail "GET /scripts/app.mjs -> HTTP ${APP_MJS_CODE} (expected 200 non-empty)"
fi

# 5. /openapi.json contract diff against repo openapi/openapi.json (with hardened-prod 404 route fallback)
OPENAPI_CODE="$(http_get "${BASE_URL}/openapi.json" "${TMP_DIR}/live_openapi.json")"
if [[ "$OPENAPI_CODE" == "200" ]]; then
  if python3 - "$REPO_OPENAPI" "${TMP_DIR}/live_openapi.json" <<'PY'
import json, sys

repo = json.load(open(sys.argv[1], encoding="utf-8"))
live = json.load(open(sys.argv[2], encoding="utf-8"))

HTTP_METHODS = {"get", "post", "put", "patch", "delete", "options", "head"}

def extract_ops(spec: dict) -> set[tuple[str, str]]:
    ops: set[tuple[str, str]] = set()
    for path, methods in spec.get("paths", {}).items():
        if not isinstance(methods, dict):
            continue
        for method in methods:
            if method.lower() in HTTP_METHODS:
                ops.add((path, method.lower()))
    return ops

errors: list[str] = []

repo_ops = extract_ops(repo)
live_ops = extract_ops(live)

missing_ops = sorted(repo_ops - live_ops)
extra_ops = sorted(live_ops - repo_ops)
if missing_ops:
    errors.append(f"Missing repo OpenAPI operations on live target ({len(missing_ops)}): {missing_ops[:10]}")
if extra_ops:
    errors.append(f"Unexpected stale/diverged operations on live target ({len(extra_ops)}): {extra_ops[:10]}")

repo_schemas = repo.get("components", {}).get("schemas", {})
live_schemas = live.get("components", {}).get("schemas", {})

missing_schemas = sorted(set(repo_schemas) - set(live_schemas))
if missing_schemas:
    errors.append(f"Missing OpenAPI schemas on live target ({len(missing_schemas)}): {missing_schemas[:10]}")

# Explicit MW-001 v16 + compliance contract invariants
for required_op in (
    ("/v1/persons/{person_id}/background:from-material", "post"),
    ("/v1/companion/forget", "post"),
    ("/v1/auth/capabilities", "get"),
    ("/v1/me/ai-consent", "get"),
    ("/v1/me/ai-consent", "put"),
):
    if required_op not in live_ops:
        errors.append(f"Missing required route: {required_op[1].upper()} {required_op[0]}")

def check_props(schema_name: str, required_props: list[str]) -> None:
    schema = live_schemas.get(schema_name)
    if not isinstance(schema, dict):
        errors.append(f"Missing schema: {schema_name}")
        return
    props = schema.get("properties", {})
    missing = [p for p in required_props if p not in props]
    if missing:
        errors.append(f"Schema {schema_name} missing required v16 properties: {missing}")

def check_enum(schema_name: str, required_values: list[str]) -> None:
    schema = live_schemas.get(schema_name)
    if not isinstance(schema, dict):
        errors.append(f"Missing enum schema: {schema_name}")
        return
    enum_vals = set(schema.get("enum", []))
    missing = [v for v in required_values if v not in enum_vals]
    if missing:
        errors.append(f"Enum {schema_name} missing required v16 values: {missing} (live={sorted(enum_vals)})")

check_props("MaterialPatchRequest", ["isFavorite", "cardMeta"])
check_props("MaterialDto", ["isFavorite", "cardMeta"])
check_props("BootstrapMaterialPreviewDTO", ["isFavorite", "cardMeta", "reviewState", "version"])
check_props("BootstrapPersonDTO", ["facts", "upcomingReminders", "coolingCount"])
check_enum("Edition", ["lumina"])
check_enum("RecordKind", ["chat", "draft"])

if errors:
    for err in errors:
        print(f"  - {err}", file=sys.stderr)
    sys.exit(1)

print(
    f"OpenAPI contract verified: {len(live_ops)} operations, {len(live_schemas)} schemas "
    "(background:from-material, isFavorite/cardMeta, lumina edition, chat/draft kinds OK)"
)
PY
  then
    pass "GET /openapi.json -> 200 matches repo openapi/openapi.json & v16 Lumina contract"
  else
    fail "GET /openapi.json drifted from repo openapi/openapi.json"
  fi
elif [[ "$OPENAPI_CODE" == "404" ]]; then
  echo "ℹ️  /openapi.json is disabled (HTTP 404 — hardened production mode); probing key v16 routes..."
  BG_CODE="$(curl -sS --max-time "$TIMEOUT_SECS" -o "${TMP_DIR}/bg.json" -w "%{http_code}" -X POST "${BASE_URL}/v1/persons/00000000-0000-0000-0000-000000000000/background:from-material" || echo "000")"
  if [[ "$BG_CODE" == "401" || "$BG_CODE" == "403" || "$BG_CODE" == "422" ]]; then
    pass "POST /v1/persons/{id}/background:from-material -> HTTP ${BG_CODE} (v16 route registered)"
  else
    fail "POST /v1/persons/{id}/background:from-material -> HTTP ${BG_CODE} (expected 401/403/422; 404 indicates pre-v16 drift!)"
  fi

  STALE_CAP_CODE="$(curl -sS --max-time "$TIMEOUT_SECS" -o "${TMP_DIR}/stale_cap.json" -w "%{http_code}" -X GET "${BASE_URL}/v1/captures" || echo "000")"
  if [[ "$STALE_CAP_CODE" == "405" || "$STALE_CAP_CODE" == "404" ]]; then
    pass "GET /v1/captures -> HTTP ${STALE_CAP_CODE} (no stale pre-v16 route drift)"
  else
    fail "GET /v1/captures -> HTTP ${STALE_CAP_CODE} (expected 405/404; unexpected legacy route presence)"
  fi
else
  fail "GET /openapi.json -> unexpected HTTP ${OPENAPI_CODE}"
fi

if [[ "$FAILURES" -gt 0 ]]; then
  echo "❌ [verify_live_openapi] Verification FAILED with ${FAILURES} error(s) against ${BASE_URL}." >&2
  exit 1
fi

echo "🎉 [verify_live_openapi] All live alignment checks PASSED for ${BASE_URL}."
