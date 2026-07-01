# Shared environment discovery for the OPC-UA-Bridge helper scripts.
# Dot-sourced by install.ps1 / run.ps1. Locates the Python interpreter (a venv,
# shared at the parent folder or local), and the sibling "ThingWorx Python
# wrapper" project (or its built wheel) so the wrapper can be imported/installed.

function Resolve-TwxEnv {
    param([Parameter(Mandatory)][string]$AppDir)

    $parent = Split-Path -Parent $AppDir

    # 1) Interpreter: prefer a venv (shared at the parent, or local to this app).
    $venvCandidates = @(
        (Join-Path $parent ".venv\Scripts\python.exe"),
        (Join-Path $AppDir ".venv\Scripts\python.exe")
    )
    $python = $venvCandidates | Where-Object { Test-Path $_ } | Select-Object -First 1
    if (-not $python) { $python = "python" }

    # 2) Wrapper project: a sibling dir holding pyproject.toml + a thingworx/ pkg.
    $wrapperDir = $null
    $wrapperWheel = $null
    $sibs = @(Get-ChildItem -Path $parent -Directory -ErrorAction SilentlyContinue)
    foreach ($d in $sibs) {
        if ((Test-Path (Join-Path $d.FullName "pyproject.toml")) -and
            (Test-Path (Join-Path $d.FullName "thingworx"))) {
            $wrapperDir = $d.FullName; break
        }
    }
    # Fallback: a prebuilt wheel under any sibling's dist/.
    if (-not $wrapperDir) {
        foreach ($d in $sibs) {
            $whl = Get-ChildItem (Join-Path $d.FullName "dist") -Filter "thingworx_python-*.whl" `
                   -ErrorAction SilentlyContinue | Select-Object -First 1
            if ($whl) { $wrapperWheel = $whl.FullName; break }
        }
    }

    return [pscustomobject]@{
        AppDir       = $AppDir
        Parent       = $parent
        Python       = $python
        WrapperDir   = $wrapperDir
        WrapperWheel = $wrapperWheel
    }
}
