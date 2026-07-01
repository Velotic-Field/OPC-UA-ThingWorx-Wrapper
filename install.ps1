<#
.SYNOPSIS
  Install everything the OPC-UA -> ThingWorx bridge needs.

.DESCRIPTION
  Run this from the OPC-UA-Bridge root folder. It creates (or reuses) a virtual
  environment (shared at the parent folder), finds the sibling "ThingWorx Python
  wrapper" project, installs it together with the `opc` extra (asyncua + pyyaml),
  and checks that the native ThingWorx SDK DLLs are present in this folder.

.PARAMETER Python
  Base interpreter used to create the venv if none exists yet (default: python).

.PARAMETER Recreate
  Delete and recreate the venv before installing.

.EXAMPLE
  .\install.ps1
#>
[CmdletBinding()]
param(
    [string]$Python = "python",
    [switch]$Recreate
)

$ErrorActionPreference = "Stop"
. (Join-Path $PSScriptRoot "_env.ps1")
$ctx = Resolve-TwxEnv -AppDir $PSScriptRoot

function Write-Step($m) { Write-Host ""; Write-Host "==> $m" -ForegroundColor Cyan }

# --- Virtual environment (shared at the parent folder) ------------------------
$venvDir = Join-Path $ctx.Parent ".venv"
$venvPy  = Join-Path $venvDir "Scripts\python.exe"

if ($Recreate -and (Test-Path $venvDir)) {
    Write-Step "Removing existing venv"; Remove-Item -Recurse -Force $venvDir
}
if (-not (Test-Path $venvPy)) {
    Write-Step "Creating virtual environment at $venvDir"
    & $Python -m venv $venvDir
    if ($LASTEXITCODE -ne 0) { throw "Failed to create venv." }
} else {
    Write-Host "Reusing venv at $venvDir" -ForegroundColor DarkGray
}

Write-Step "Upgrading pip"
& $venvPy -m pip install --upgrade pip

# --- Install the wrapper ------------------------------------------------------
if ($ctx.WrapperDir) {
    Write-Step "Installing wrapper (editable) + 'opc' extra from: $($ctx.WrapperDir)"
    & $venvPy -m pip install -e "$($ctx.WrapperDir)[opc]"
    if ($LASTEXITCODE -ne 0) { throw "Wrapper install failed." }
} elseif ($ctx.WrapperWheel) {
    Write-Step "Installing wrapper from wheel: $($ctx.WrapperWheel)"
    & $venvPy -m pip install $ctx.WrapperWheel asyncua pyyaml
    if ($LASTEXITCODE -ne 0) { throw "Wrapper install failed." }
} else {
    throw ("Could not find the ThingWorx wrapper. Expected a sibling folder " +
           "containing pyproject.toml + thingworx/ (e.g. 'ThingWorx Python wrapper'), " +
           "or a sibling dist/thingworx_python-*.whl.")
}

# --- Native SDK check ---------------------------------------------------------
Write-Step "Checking native SDK DLLs in this folder"
$need = @("twCSdk.dll", "libcrypto-3-x64.dll", "libssl-3-x64.dll")
$missing = $need | Where-Object { -not (Test-Path (Join-Path $PSScriptRoot $_)) }
if ($missing) {
    Write-Warning ("Missing DLL(s): {0}. The bridge will fail to load the SDK until they are present here (or set TWCSDK_LIB_PATH)." -f ($missing -join ", "))
} else {
    Write-Host "All native DLLs present." -ForegroundColor Green
}

Write-Host ""
Write-Host "Install complete. Start the bridge with:  .\run.ps1" -ForegroundColor Green
Write-Host "First-time setup (discover -> export -> import): see GETTING_STARTED.md" -ForegroundColor Green
