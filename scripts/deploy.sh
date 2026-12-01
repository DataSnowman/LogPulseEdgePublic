#!/bin/sh
set -eu

SCRIPT_DIR=$(CDPATH= cd "$(dirname "$0")" && pwd)
ROOT=$(CDPATH= cd "$SCRIPT_DIR/.." && pwd)
cd "$ROOT"

LANE=all
RESUME=
PREFLIGHT=false
MODE=
NOTEBOOKS_DONE=false
RETRY_FAILED_NOTEBOOKS=false
RETRY_PUBLICATION=false
TENANT=
CAPACITY=
WORKSPACE=
LAKEHOUSE=
YES=false

while [ "$#" -gt 0 ]; do
  case "$1" in
    --tenant|--capacity|--workspace|--lakehouse)
      [ "$#" -ge 2 ] || { printf 'ERROR: %s requires a value\n' "$1" >&2; exit 1; }
      case "$1" in
        --tenant) TENANT=$2 ;;
        --capacity) CAPACITY=$2 ;;
        --workspace) WORKSPACE=$2 ;;
        --lakehouse) LAKEHOUSE=$2 ;;
      esac
      shift 2
      ;;
    --yes)
      YES=true
      shift
      ;;
    --lane)
      [ "$#" -ge 2 ] || { printf 'ERROR: --lane requires a value\n' >&2; exit 1; }
      LANE=$2
      shift 2
      ;;
    --resume)
      [ "$#" -ge 2 ] || { printf 'ERROR: --resume requires a run ID\n' >&2; exit 1; }
      RESUME=$2
      shift 2
      ;;
    --mode)
      [ "$#" -ge 2 ] || { printf 'ERROR: --mode requires a value\n' >&2; exit 1; }
      MODE=$2
      shift 2
      ;;
    --notebooks-done)
      NOTEBOOKS_DONE=true
      shift
      ;;
    --retry-failed-notebooks)
      RETRY_FAILED_NOTEBOOKS=true
      shift
      ;;
    --retry-publication)
      RETRY_PUBLICATION=true
      shift
      ;;
    --preflight)
      PREFLIGHT=true
      shift
      ;;
    --help|-h)
      printf '%s\n' "Usage: sh scripts/deploy.sh [--lane all|foundation|app|ml|analytics] [--resume RUN_ID] [--mode I|A|Interactive|Autopilot] [--notebooks-done] [--retry-failed-notebooks] [--retry-publication] [--preflight] [--yes] [--tenant GUID] [--capacity NAME] [--workspace NAME] [--lakehouse NAME]"
      exit 0
      ;;
    *)
      printf 'ERROR: Unknown argument: %s\n' "$1" >&2
      exit 1
      ;;
  esac
done

case "$LANE" in
  all|foundation|app|ml|analytics) ;;
  *)
    printf 'ERROR: Invalid lane: %s\n' "$LANE" >&2
    exit 1
    ;;
esac

command -v node >/dev/null 2>&1 || { printf 'ERROR: Node.js 24 with bundled npm is required\n' >&2; exit 1; }
NODE_MAJOR=$(node -p 'process.versions.node.split(".")[0]' 2>/dev/null) ||
  { printf 'ERROR: Could not determine the active Node.js version\n' >&2; exit 1; }
[ "$NODE_MAJOR" = "24" ] ||
  { printf 'ERROR: Node.js 24 is required; active runtime is %s\n' "$(node --version)" >&2; exit 1; }

set -- node scripts/deploy.mjs --lane "$LANE"
if [ "$PREFLIGHT" = true ]; then
  set -- "$@" --preflight
fi
if [ -n "$RESUME" ]; then
  set -- "$@" --resume "$RESUME"
fi
if [ -n "$MODE" ]; then
  set -- "$@" --mode "$MODE"
fi
if [ "$NOTEBOOKS_DONE" = true ]; then
  set -- "$@" --notebooks-done
fi
if [ "$RETRY_FAILED_NOTEBOOKS" = true ]; then
  set -- "$@" --retry-failed-notebooks
fi
if [ "$RETRY_PUBLICATION" = true ]; then
  set -- "$@" --retry-publication
fi
[ -z "$TENANT" ] || set -- "$@" --tenant "$TENANT"
[ -z "$CAPACITY" ] || set -- "$@" --capacity "$CAPACITY"
[ -z "$WORKSPACE" ] || set -- "$@" --workspace "$WORKSPACE"
[ -z "$LAKEHOUSE" ] || set -- "$@" --lakehouse "$LAKEHOUSE"
[ "$YES" = false ] || set -- "$@" --yes
"$@"
