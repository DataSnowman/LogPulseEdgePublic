#!/bin/sh
set -eu

SCRIPT_DIR=$(CDPATH= cd "$(dirname "$0")" && pwd)
ROOT=$(CDPATH= cd "$SCRIPT_DIR/.." && pwd)
cd "$ROOT"

fail() {
  printf 'ERROR: %s\n' "$*" >&2
  exit 1
}

INSTALL=false
BUILD_WHEEL=true
for arg in "$@"; do
  case "$arg" in
    --install) INSTALL=true ;;
    --skip-wheel) BUILD_WHEEL=false ;;
    --help|-h)
      printf '%s\n' \
        "Usage: sh scripts/preflight.sh [--install] [--skip-wheel]" \
        "Developer preparation only: do not run this during routine ML artifact upload." \
        "Default: check existing dependencies and build the runtime wheel without downloads." \
        "--install: restore local Python/build and locked npm dependencies first." \
        "--skip-wheel: check App/data/notebooks only; model runtime packaging remains pending."
      exit 0
      ;;
    *) fail "Unknown option: $arg. Use --help for usage." ;;
  esac
done

command -v node >/dev/null 2>&1 || fail "Node.js 24 is required; select a Node 24 installation first."
NODE_MAJOR=$(node -p 'process.versions.node.split(".")[0]' 2>/dev/null) ||
  fail "Could not determine the active Node.js version."
[ "$NODE_MAJOR" = "24" ] ||
  fail "This repo requires Node.js 24; active version is $(node --version)."
command -v npm >/dev/null 2>&1 || fail "npm bundled with Node.js 24 is required."

PYTHON=
for candidate in python3 python; do
  if command -v "$candidate" >/dev/null 2>&1 &&
    "$candidate" -c 'import sys; raise SystemExit(0 if (3, 12) <= sys.version_info[:2] < (3, 15) else 1)' >/dev/null 2>&1; then
    PYTHON=$candidate
    break
  fi
done
[ -n "$PYTHON" ] || fail "This repo requires an installed Python >=3.12,<3.15."

VENV="$ROOT/.venv"
VENV_PYTHON="$VENV/bin/python"
if [ -x "$VENV/Scripts/python.exe" ]; then
  VENV_PYTHON="$VENV/Scripts/python.exe"
fi
if [ ! -x "$VENV_PYTHON" ]; then
  if [ "$INSTALL" = true ]; then
    "$PYTHON" -m venv "$VENV"
    if [ -x "$VENV/Scripts/python.exe" ]; then
      VENV_PYTHON="$VENV/Scripts/python.exe"
    fi
  else
    fail "Local Python environment missing. Run sh scripts/preflight.sh --install for first-time setup."
  fi
fi
if ! "$VENV_PYTHON" -c 'import sys; raise SystemExit(0 if (3, 12) <= sys.version_info[:2] < (3, 15) else 1)'; then
  fail "The existing .venv uses an unsupported Python; recreate it with Python 3.12-3.14."
fi

if [ "$INSTALL" = true ]; then
  printf '%s\n' "Restoring the Python development and build dependencies..."
  "$VENV_PYTHON" -m pip install -e python 'setuptools>=68'
  "$VENV_PYTHON" -m pip install -r fabric/requirements-deploy.txt
  printf '%s\n' "Restoring the locked Rayfin app dependencies..."
  (cd "$ROOT/apps/lp-rayfin-app" && npm ci --no-audit --no-fund --prefer-offline)
  printf '%s\n' "Restoring the locked dashboard dependencies..."
  (
    cd "$ROOT/apps/predictive-maintenance-dashboard" &&
    npx --yes pnpm@10.15.1 install --frozen-lockfile &&
    # The dashboard shares ~/.rayfin with the uploader; without native keytar/msal modules
    # its sign-in falls back to a plaintext cache and overwrites the uploader's session.
    npx --yes pnpm@10.15.1 rebuild keytar @azure/msal-node-extensions @azure/msal-node-runtime &&
    for keytar_dir in node_modules/.pnpm/keytar@*/node_modules/keytar; do
      [ -d "$keytar_dir" ] || continue
      [ -f "$keytar_dir/build/Release/keytar.node" ] || (cd "$keytar_dir" && npx --yes prebuild-install)
    done
  )
else
  [ -d "$ROOT/apps/lp-rayfin-app/node_modules" ] ||
    fail "App dependencies missing. Run sh scripts/preflight.sh --install for first-time setup."
  printf '%s\n' "Using existing dependencies; no packages will be installed."
fi

"$VENV_PYTHON" -c 'import azure.storage.filedatalake' ||
  fail "OneLake SDK dependencies missing. Run sh scripts/preflight.sh --install."

if [ "$BUILD_WHEEL" = true ]; then
  "$VENV_PYTHON" -c 'import setuptools.build_meta' ||
    fail "Wheel build dependencies missing. Use --install to restore them, or --skip-wheel for App/data/notebook deployment only."
fi

printf '%s\n' "Validating the existing staged data and raw-log package..."
"$VENV_PYTHON" - "$ROOT/fabric/staging/pilot-gold" "$ROOT/data/rawlogs" <<'PY'
import sys
from pathlib import Path

from xray_predictive_maintenance_data.fabric_support import validate_dataset

staged_path, raw_path = map(Path, sys.argv[1:])
result = validate_dataset(staged_path)
logs = sorted(raw_path.rglob("*.log"))
if len(logs) != 48:
    raise SystemExit(f"Expected 48 existing monthly pilot logs; found {len(logs)}")
print(f"Verified {result['staged']['dataset_version']}: {len(logs)} raw logs")
PY

printf '%s\n' "Building the Rayfin uploader app..."
(
  cd "$ROOT/apps/lp-rayfin-app"
  npm run build
)

if [ "$BUILD_WHEEL" = false ]; then
  printf '%s\n' \
    "App/data/notebook preflight passed. Runtime wheel build was explicitly skipped." \
    "No Fabric resources changed. Model execution needs a built wheel installed in a compatible session."
  exit 0
fi

WHEELS="$ROOT/fabric/build/wheels"
mkdir -p "$WHEELS"
printf '%s\n' "Building the Python wheel..."
"$VENV_PYTHON" -m pip wheel --no-deps --no-build-isolation --no-index "$ROOT/python" --wheel-dir "$WHEELS"

set -- "$WHEELS"/*.whl
[ -f "$1" ] || fail "Wheel build produced no .whl file."
if command -v shasum >/dev/null 2>&1; then
  shasum -a 256 "$@"
elif command -v sha256sum >/dev/null 2>&1; then
  sha256sum "$@"
else
  fail "Install shasum or sha256sum to report the wheel hash."
fi

printf '%s\n' "Local preflight passed. No Fabric resources were created or changed."
