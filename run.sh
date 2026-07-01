#!/usr/bin/env bash
# ----------------------------------------------------------------------
# Launch the OPC-UA -> ThingWorx bridge (and its tooling) from this folder.
#
# Run directly from the OPC-UA-Bridge root folder. The Python package lives in
# the nested opcua_bridge/ subfolder; this script makes it importable, finds the
# sibling "ThingWorx Python wrapper" so `import thingworx` resolves, points the
# native-SDK loader at this folder (which ships the SDK DLLs), then runs the
# requested entry point with the default config under opcua_bridge/config/.
#
# Usage:
#   ./run.sh [bridge|discover|export|import] [extra args...]
# ----------------------------------------------------------------------
set -euo pipefail

TWX_APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=_env.sh
source "$TWX_APP_DIR/_env.sh"
resolve_twx_env

COMMAND="${1:-bridge}"
[[ $# -gt 0 ]] && shift || true

case "$COMMAND" in
    bridge|run) MODULE="opcua_bridge" ;;
    discover)   MODULE="opcua_bridge.discover" ;;
    export)     MODULE="opcua_bridge.export_twx" ;;
    import)     MODULE="opcua_bridge.import_to_twx" ;;
    -h|--help)  sed -n '2,12p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) echo "Unknown command: $COMMAND (use bridge|discover|export|import)" >&2; exit 1 ;;
esac

# Make the nested opcua_bridge package and the wrapper importable; locate the SDK.
export PYTHONPATH="$TWX_APP_DIR:${TWX_WRAPPER_DIR:-}:${PYTHONPATH:-}"
export TWCSDK_LIB_PATH="$TWX_APP_DIR"
export PYTHONUTF8=1   # avoid cp1252 UnicodeEncodeError on Windows consoles

# Run from this folder so the default opcua_bridge/config/ and out/ paths resolve.
cd "$TWX_APP_DIR"
printf '\033[36m==> python -m %s %s\033[0m\n' "$MODULE" "$*"
exec "$TWX_PYTHON" -m "$MODULE" "$@"
