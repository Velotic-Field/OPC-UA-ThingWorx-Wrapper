<#
.SYNOPSIS
  Launch the OPC-UA -> ThingWorx bridge (and its tooling) from this folder.

.DESCRIPTION
  Run this script directly from the OPC-UA-Bridge root folder. The Python
  package lives in the nested opcua_bridge/ subfolder; this script makes it
  importable, finds the sibling "ThingWorx Python wrapper" project so
  `import thingworx` resolves, points the native-SDK loader at this folder
  (which ships twCSdk.dll + the OpenSSL DLLs), then runs the requested entry
  point with the default config files under opcua_bridge/config/.

.PARAMETER Command
  Which entry point to run:
    bridge    (default) run the live OPC-UA -> ThingWorx bridge
    discover  walk the OPC-UA server and emit opcua_bridge/config/mapping.yaml
    export    render mapping.yaml into importable TWX XML (opcua_bridge/out/)
    import    POST the generated XML into ThingWorx (ordered)

.PARAMETER Rest
  Any extra arguments are passed straight through to the entry point.

.EXAMPLE
  .\run.ps1
.EXAMPLE
  .\run.ps1 discover
.EXAMPLE
  .\run.ps1 bridge --log-level DEBUG
#>
[CmdletBinding()]
param(
    [Parameter(Position = 0)]
    [ValidateSet("bridge", "run", "discover", "export", "import")]
    [string]$Command = "bridge",

    [Parameter(ValueFromRemainingArguments = $true)]
    [string[]]$Rest
)

$ErrorActionPreference = "Stop"
. (Join-Path $PSScriptRoot "_env.ps1")
$ctx = Resolve-TwxEnv -AppDir $PSScriptRoot

# --- Make packages importable + locate the native SDK ------------------------
# $AppDir on the path makes the nested opcua_bridge package importable;
# the wrapper dir makes `import thingworx` work even without a pip install.
$env:PYTHONPATH      = "$($ctx.AppDir);$($ctx.WrapperDir);$env:PYTHONPATH"
$env:TWCSDK_LIB_PATH = $ctx.AppDir      # all three DLLs live here
$env:PYTHONUTF8      = "1"              # avoid cp1252 UnicodeEncodeError on Windows

$module = switch ($Command) {
    "bridge"   { "opcua_bridge" }
    "run"      { "opcua_bridge" }
    "discover" { "opcua_bridge.discover" }
    "export"   { "opcua_bridge.export_twx" }
    "import"   { "opcua_bridge.import_to_twx" }
}

# Run from this folder so the default opcua_bridge/config/ and out/ paths resolve.
Push-Location $ctx.AppDir
try {
    Write-Host "==> $($ctx.Python) -m $module $($Rest -join ' ')" -ForegroundColor Cyan
    & $ctx.Python -m $module @Rest
    exit $LASTEXITCODE
} finally {
    Pop-Location
}
