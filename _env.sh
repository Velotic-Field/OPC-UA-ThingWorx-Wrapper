# Shared environment discovery for the OPC-UA-Bridge helper scripts.
# Sourced by install.sh / run.sh. Sets:
#   TWX_PARENT        parent of the app folder
#   TWX_PYTHON        python interpreter (a venv if found, else python3)
#   TWX_WRAPPER_DIR   sibling wrapper project (pyproject.toml + thingworx/) or ""
#   TWX_WRAPPER_WHEEL prebuilt wheel under a sibling dist/ (fallback) or ""
#
# Requires TWX_APP_DIR to be set by the caller before sourcing.

resolve_twx_env() {
    TWX_PARENT="$(cd "$TWX_APP_DIR/.." && pwd)"

    # 1) Interpreter: prefer a venv (shared at the parent, or local).
    if   [[ -x "$TWX_PARENT/.venv/bin/python" ]];          then TWX_PYTHON="$TWX_PARENT/.venv/bin/python"
    elif [[ -x "$TWX_PARENT/.venv/Scripts/python.exe" ]];  then TWX_PYTHON="$TWX_PARENT/.venv/Scripts/python.exe"
    elif [[ -x "$TWX_APP_DIR/.venv/bin/python" ]];         then TWX_PYTHON="$TWX_APP_DIR/.venv/bin/python"
    elif [[ -x "$TWX_APP_DIR/.venv/Scripts/python.exe" ]]; then TWX_PYTHON="$TWX_APP_DIR/.venv/Scripts/python.exe"
    else TWX_PYTHON="python3"; fi

    # 2) Wrapper project: a sibling dir holding pyproject.toml + thingworx/.
    TWX_WRAPPER_DIR=""
    TWX_WRAPPER_WHEEL=""
    for d in "$TWX_PARENT"/*/; do
        if [[ -f "${d}pyproject.toml" && -d "${d}thingworx" ]]; then
            TWX_WRAPPER_DIR="${d%/}"; break
        fi
    done
    if [[ -z "$TWX_WRAPPER_DIR" ]]; then
        for d in "$TWX_PARENT"/*/; do
            whl=$(ls "${d}dist/"thingworx_python-*.whl 2>/dev/null | head -n 1 || true)
            if [[ -n "$whl" ]]; then TWX_WRAPPER_WHEEL="$whl"; break; fi
        done
    fi
}
