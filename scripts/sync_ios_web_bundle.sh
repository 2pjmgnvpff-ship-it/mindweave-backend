#!/usr/bin/env bash
set -euo pipefail

# Single-Source-of-Truth atomic sync: src/mindweave/webapp/ -> ios/MindWeave/WebBundle/
# Stages the live MindWeave v16 Lumina webapp into a sibling staging directory
# (`WebBundle.staging.$$`), validates artifact integrity, JSON validity, and JS/MJS syntax
# with `node --check` BEFORE atomically swapping into `WebBundle/`.
#
# Flags:
#   --release        Strip unused legacy demo asset directories (`assets/gleb`, `assets/photos`)
#                    and enforce Release bundle size hygiene (used by build-ios-ipa.yml).
#   --src <dir>      Override webapp source directory (default: src/mindweave/webapp).
#   --dest <dir>     Override bundle destination directory (default: ios/MindWeave/WebBundle).

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SRC_DIR="${REPO_ROOT}/src/mindweave/webapp"
DEST_DIR="${REPO_ROOT}/ios/MindWeave/WebBundle"
RELEASE_MODE=0
MAX_RELEASE_KB="${MINDWEAVE_MAX_RELEASE_BUNDLE_KB:-10240}"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --release)
      RELEASE_MODE=1
      shift
      ;;
    --src)
      if [[ $# -lt 2 ]]; then
        echo "error: --src requires a directory argument" >&2
        exit 1
      fi
      SRC_DIR="$2"
      shift 2
      ;;
    --dest)
      if [[ $# -lt 2 ]]; then
        echo "error: --dest requires a directory argument" >&2
        exit 1
      fi
      DEST_DIR="$2"
      shift 2
      ;;
    -h|--help)
      echo "Usage: $0 [--release] [--src <dir>] [--dest <dir>]"
      exit 0
      ;;
    *)
      echo "error: unknown argument: $1" >&2
      exit 1
      ;;
  esac
done

if [[ ! -d "${SRC_DIR}" ]]; then
  echo "error: webapp source directory not found: ${SRC_DIR}" >&2
  exit 1
fi

if ! command -v node >/dev/null 2>&1; then
  echo "error: node is required to verify JS/MJS syntax before swapping WebBundle" >&2
  exit 1
fi

DEST_PARENT="$(dirname "${DEST_DIR}")"
DEST_BASE="$(basename "${DEST_DIR}")"
mkdir -p "${DEST_PARENT}"

STAGING_DIR="${DEST_PARENT}/${DEST_BASE}.staging.$$"
BACKUP_DIR="${DEST_PARENT}/${DEST_BASE}.old.$$"
SWAPPED=0

cleanup() {
  if [[ -e "${STAGING_DIR}" ]]; then
    rm -rf "${STAGING_DIR}"
  fi
  if [[ "${SWAPPED}" -eq 0 && -e "${BACKUP_DIR}" && ! -e "${DEST_DIR}" ]]; then
    mv "${BACKUP_DIR}" "${DEST_DIR}" || true
  fi
  if [[ "${SWAPPED}" -eq 1 && -e "${BACKUP_DIR}" ]]; then
    rm -rf "${BACKUP_DIR}"
  fi
}
trap cleanup EXIT

rm -rf "${STAGING_DIR}"
mkdir -p "${STAGING_DIR}"

RSYNC_ARGS=(
  -a
  --delete
  --exclude '.DS_Store'
  --exclude 'tests/'
  --exclude 'screenshots/'
  --exclude '*.mp4'
  --exclude '*.webm'
)

if [[ "${RELEASE_MODE}" -eq 1 ]]; then
  RSYNC_ARGS+=(
    --exclude 'assets/gleb/'
    --exclude 'assets/photos/'
    --exclude 'assets/v16/seed_bundle.json'
    --exclude 'assets/v16/yf_*.webp'
  )
fi

rsync "${RSYNC_ARGS[@]}" "${SRC_DIR}/" "${STAGING_DIR}/"

REQUIRED_ARTIFACTS=(
  "index.html"
  "favicon.ico"
  "styles/app.css"
  "scripts/app.mjs"
  "scripts/native_bridge.mjs"
  "scripts/dom_safe.mjs"
  "scripts/state_epoch.mjs"
  "scripts/modules/pinyin_and_text.mjs"
  "scripts/modules/dates_and_lunar.mjs"
  "scripts/modules/ios_multipart.mjs"
  "scripts/modules/chroma_and_oklab.mjs"
  "assets/cupid/arrow_pin_gold.webp"
  "assets/cupid/arrow_pin_silver.webp"
  "assets/cupid/arrow_pin_crystal.webp"
)

if [[ "${RELEASE_MODE}" -eq 0 ]]; then
  REQUIRED_ARTIFACTS+=(
    "assets/v16/seed_bundle.json"
    "assets/v16/yf_manzi_hero.webp"
  )
fi

MISSING_COUNT=0
for required in "${REQUIRED_ARTIFACTS[@]}"; do
  if [[ ! -e "${STAGING_DIR}/${required}" ]]; then
    echo "error: missing required v16 bundled artifact: ${STAGING_DIR}/${required}" >&2
    MISSING_COUNT=$((MISSING_COUNT + 1))
  fi
done
if [[ "${MISSING_COUNT}" -gt 0 ]]; then
  echo "error: ${MISSING_COUNT} required v16 artifact(s) missing from staging bundle" >&2
  exit 1
fi

if [[ -d "${STAGING_DIR}/tests" || -d "${STAGING_DIR}/screenshots" ]]; then
  echo "error: test or screenshot directories leaked into staging bundle" >&2
  exit 1
fi

if [[ "${RELEASE_MODE}" -eq 1 ]]; then
  if [[ -d "${STAGING_DIR}/assets/gleb" || -d "${STAGING_DIR}/assets/photos" ]]; then
    echo "error: unused demo asset directories (assets/gleb or assets/photos) leaked into --release bundle" >&2
    exit 1
  fi
  if [[ -e "${STAGING_DIR}/assets/v16/seed_bundle.json" ]]; then
    echo "error: demo seed_bundle.json leaked into --release bundle" >&2
    exit 1
  fi
  LEAKED_DEMO_WEBP="$(find "${STAGING_DIR}/assets/v16" -maxdepth 1 -type f -name 'yf_*.webp' 2>/dev/null || true)"
  if [[ -n "${LEAKED_DEMO_WEBP}" ]]; then
    echo "error: demo yf_*.webp files leaked into --release bundle:" >&2
    echo "${LEAKED_DEMO_WEBP}" >&2
    exit 1
  fi
fi

LEAKED_VIDEOS="$(find "${STAGING_DIR}" -type f \( -name '*.mp4' -o -name '*.webm' \))"
if [[ -n "${LEAKED_VIDEOS}" ]]; then
  echo "error: QA video files leaked into staging bundle:" >&2
  echo "${LEAKED_VIDEOS}" >&2
  exit 1
fi

# Verify syntax of EVERY .js/.mjs file inside staging BEFORE touching DEST_DIR!
JS_CHECKED=0
while IFS= read -r -d '' js_file; do
  if ! node --check "${js_file}"; then
    echo "error: JS syntax check failed in staging: ${js_file}" >&2
    exit 1
  fi
  JS_CHECKED=$((JS_CHECKED + 1))
done < <(find "${STAGING_DIR}" -type f \( -name '*.js' -o -name '*.mjs' \) -print0)

if [[ "${JS_CHECKED}" -eq 0 ]]; then
  echo "error: no .js/.mjs files found in staging bundle" >&2
  exit 1
fi

# Verify EVERY .json file inside staging parses cleanly before swapping.
while IFS= read -r -d '' json_file; do
  if ! node -e "JSON.parse(require('fs').readFileSync(process.argv[1], 'utf8'))" "${json_file}"; then
    echo "error: invalid JSON in staging bundle: ${json_file}" >&2
    exit 1
  fi
done < <(find "${STAGING_DIR}" -type f -name '*.json' -print0)

BUNDLE_KB="$(du -sk "${STAGING_DIR}" | awk '{print $1}')"
if [[ "${RELEASE_MODE}" -eq 1 && "${BUNDLE_KB}" -gt "${MAX_RELEASE_KB}" ]]; then
  echo "error: --release bundle size (${BUNDLE_KB} KB) exceeds limit (${MAX_RELEASE_KB} KB)" >&2
  exit 1
fi

# Atomic directory swap on the same filesystem: preserve existing DEST_DIR until staging is verified.
if [[ -e "${DEST_DIR}" ]]; then
  mv "${DEST_DIR}" "${BACKUP_DIR}"
fi
mv "${STAGING_DIR}" "${DEST_DIR}"
SWAPPED=1
if [[ -e "${BACKUP_DIR}" ]]; then
  rm -rf "${BACKUP_DIR}"
fi

FILE_COUNT="$(find "${DEST_DIR}" -type f | wc -l | tr -d ' ')"
BUNDLE_SIZE="$(du -sh "${DEST_DIR}" | awk '{print $1}')"
MODE_LABEL="standard"
if [[ "${RELEASE_MODE}" -eq 1 ]]; then
  MODE_LABEL="release"
fi
echo "Synced ${FILE_COUNT} files (${BUNDLE_SIZE}, ${JS_CHECKED} JS/MJS verified, mode=${MODE_LABEL}) -> ${DEST_DIR} (atomic swap complete)"

