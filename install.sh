#!/usr/bin/env bash
# ----------------------------------------------------------------------
# Install everything the OPC-UA -> ThingWorx bridge needs.
#
# Run from the OPC-UA-Bridge root folder. Creates (or reuses) a virtual
# environment (shared at the parent folder), finds the sibling "ThingWorx
# Python wrapper" project, installs it with the `opc` extra (asyncua +
# pyyaml), and checks for the native SDK DLLs in this folder.
#
# Usage:
#   ./install.sh [--python PYTHON] [--recreate]
# ----------------------------------------------------------------------
set -euo pipefail

PYTHON_BASE=python3
RECREATE=0

while [[ $# -gt 0 ]]; do
    case "$1" in
        --python)   PYTHON_BASE="$2"; shift 2 ;;
        --recreate) RECREATE=1; shift ;;
        -h|--help)  sed -n '2,13p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
        *) echo "Unknown argument: $1" >&2; exit 1 ;;
    esac
done

TWX_APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=_env.sh
source "$TWX_APP_DIR/_env.sh"
resolve_twx_env

step() { printf '\n\033[36m==> %s\033[0m\n' "$*"; }

VENV_DIR="$TWX_PARENT/.venv"
if [[ -x "$VENV_DIR/bin/python" ]]; then VENV_PY="$VENV_DIR/bin/python"
else VENV_PY="$VENV_DIR/Scripts/python.exe"; fi

if [[ $RECREATE -eq 1 && -d "$VENV_DIR" ]]; then
    step "Removing existing venv"; rm -rf "$VENV_DIR"
fi
if [[ ! -x "$VENV_PY" ]]; then
    step "Creating virtual environment at $VENV_DIR"
    "$PYTHON_BASE" -m venv "$VENV_DIR"
    [[ -x "$VENV_DIR/bin/python" ]] && VENV_PY="$VENV_DIR/bin/python" || VENV_PY="$VENV_DIR/Scripts/python.exe"
else
    printf '\033[90mReusing venv at %s\033[0m\n' "$VENV_DIR"
fi

step "Upgrading pip"
"$VENV_PY" -m pip install --upgrade pip

if [[ -n "$TWX_WRAPPER_DIR" ]]; then
    step "Installing wrapper (editable) + 'opc' extra from: $TWX_WRAPPER_DIR"
    "$VENV_PY" -m pip install -e "${TWX_WRAPPER_DIR}[opc]"
elif [[ -n "$TWX_WRAPPER_WHEEL" ]]; then
    step "Installing wrapper from wheel: $TWX_WRAPPER_WHEEL"
    "$VENV_PY" -m pip install "$TWX_WRAPPER_WHEEL" asyncua pyyaml
else
    echo "ERROR: could not find the ThingWorx wrapper (sibling pyproject.toml + thingworx/, or a sibling dist/*.whl)." >&2
    exit 1
fi

step "Checking native SDK libraries in this folder"
missing=()
for lib in twCSdk.dll libcrypto-3-x64.dll libssl-3-x64.dll libtwCSdk.so; do :; done
if [[ -f "$TWX_APP_DIR/libtwCSdk.so" ]]; then
    printf '\033[32mFound libtwCSdk.so\033[0m\n'
else
    for dll in twCSdk.dll libcrypto-3-x64.dll libssl-3-x64.dll; do
        [[ -f "$TWX_APP_DIR/$dll" ]] || missing+=("$dll")
    done
    if [[ ${#missing[@]} -gt 0 ]]; then
        printf '\033[33mWARNING: missing %s. Place the SDK libs here or set TWCSDK_LIB_PATH.\033[0m\n' "${missing[*]}"
    else
        printf '\033[32mAll native DLLs present.\033[0m\n'
    fi
fi

echo
printf '\033[32mInstall complete. Start the bridge with:  ./run.sh\033[0m\n'
printf '\033[32mFirst-time setup (discover -> export -> import): see GETTING_STARTED.md\033[0m\n'
