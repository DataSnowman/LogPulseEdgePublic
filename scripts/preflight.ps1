[CmdletBinding()]
param(
    [switch]$Install,
    [switch]$SkipWheel,
    [switch]$Help
)

$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot

function Fail([string]$Message) {
    [Console]::Error.WriteLine("ERROR: $Message")
    exit 1
}

$StepClock = [Diagnostics.Stopwatch]::StartNew()
function Write-Step([string]$Message) {
    Write-Output ("[{0,4:n0}s] {1}" -f $StepClock.Elapsed.TotalSeconds, $Message)
}

function Invoke-Checked {
    param([string]$File, [string[]]$Arguments)
    & $File @Arguments
    if ($LASTEXITCODE -ne 0) { Fail "$File $($Arguments -join ' ') failed with exit code $LASTEXITCODE" }
}

if ($Help) {
    Write-Output "Usage: .\scripts\preflight.ps1 [-Install] [-SkipWheel]"
    Write-Output "Developer preparation only: do not run this during routine ML artifact upload."
    Write-Output "Default: check existing dependencies and build the runtime wheel without downloads."
    Write-Output "-Install: restore local Python/build and locked npm dependencies first."
    Write-Output "-SkipWheel: check App/data/notebooks only; model runtime packaging remains pending."
    exit 0
}

Set-Location $Root

if (-not (Get-Command node -ErrorAction SilentlyContinue)) { Fail "Node.js 24 is required; select a Node 24 installation first." }
$NodeMajor = & node -p "process.versions.node.split('.')[0]"
if ($LASTEXITCODE -ne 0) { Fail "Could not determine the active Node.js version." }
if ($NodeMajor -ne "24") { Fail "This repo requires Node.js 24; active version is $(& node --version)." }
if (-not (Get-Command npm.cmd -ErrorAction SilentlyContinue)) { Fail "npm bundled with Node.js 24 is required." }

$VersionCheck = "import sys; raise SystemExit(0 if (3, 12) <= sys.version_info[:2] < (3, 15) else 1)"
$Python = $null
foreach ($candidate in @("python", "python3", "py")) {
    if (Get-Command $candidate -ErrorAction SilentlyContinue) {
        & $candidate -c $VersionCheck *> $null
        if ($LASTEXITCODE -eq 0) { $Python = $candidate; break }
    }
}
if (-not $Python) { Fail "This repo requires an installed Python >=3.12,<3.15." }

$Venv = Join-Path $Root ".venv"
$VenvPython = Join-Path $Venv "Scripts/python.exe"
if (-not (Test-Path $VenvPython)) {
    if (-not $Install) { Fail "Local Python environment missing. Run .\scripts\preflight.ps1 -Install for first-time setup." }
    Invoke-Checked $Python @("-m", "venv", $Venv)
}
& $VenvPython -c $VersionCheck
if ($LASTEXITCODE -ne 0) { Fail "The existing .venv uses an unsupported Python; recreate it with Python 3.12-3.14." }

$AppDir = Join-Path $Root "apps/lp-rayfin-app"
if ($Install) {
    Write-Step "Restoring the Python development and build dependencies..."
    Invoke-Checked $VenvPython @("-m", "pip", "install", "-e", "python", "setuptools>=68")
    Invoke-Checked $VenvPython @("-m", "pip", "install", "-r", "fabric/requirements-deploy.txt")
    Write-Step "Restoring the locked Rayfin app dependencies..."
    Push-Location $AppDir
    try { Invoke-Checked "npm.cmd" @("ci", "--no-audit", "--no-fund", "--prefer-offline") } finally { Pop-Location }
    Write-Step "Restoring the locked dashboard dependencies..."
    Push-Location (Join-Path $Root "apps/predictive-maintenance-dashboard")
    try {
        Invoke-Checked "npx.cmd" @("--yes", "pnpm@10.15.1", "install", "--frozen-lockfile")
        # The dashboard shares ~/.rayfin with the uploader; without native keytar/msal modules
        # its sign-in falls back to a plaintext cache and overwrites the uploader's session.
        Invoke-Checked "npx.cmd" @("--yes", "pnpm@10.15.1", "rebuild", "keytar", "@azure/msal-node-extensions", "@azure/msal-node-runtime")
        $Keytar = Get-ChildItem "node_modules/.pnpm" -Directory -Filter "keytar@*" | Select-Object -First 1
        if ($Keytar) {
            $KeytarDir = Join-Path $Keytar.FullName "node_modules/keytar"
            if (-not (Test-Path (Join-Path $KeytarDir "build/Release/keytar.node"))) {
                Push-Location $KeytarDir
                try { Invoke-Checked "npx.cmd" @("--yes", "prebuild-install") } finally { Pop-Location }
            }
        }
    } finally { Pop-Location }
} else {
    if (-not (Test-Path (Join-Path $AppDir "node_modules"))) {
        Fail "App dependencies missing. Run .\scripts\preflight.ps1 -Install for first-time setup."
    }
    Write-Output "Using existing dependencies; no packages will be installed."
}

& $VenvPython -c "import azure.storage.filedatalake"
if ($LASTEXITCODE -ne 0) { Fail "OneLake SDK dependencies missing. Run .\scripts\preflight.ps1 -Install." }

if (-not $SkipWheel) {
    & $VenvPython -c "import setuptools.build_meta"
    if ($LASTEXITCODE -ne 0) { Fail "Wheel build dependencies missing. Use -Install to restore them, or -SkipWheel for App/data/notebook deployment only." }
}

Write-Step "Validating the existing staged data and raw-log package..."
$Check = Join-Path ([System.IO.Path]::GetTempPath()) "logpulse-preflight-$PID.py"
@'
import sys
from pathlib import Path

from xray_predictive_maintenance_data.fabric_support import validate_dataset

staged_path, raw_path = map(Path, sys.argv[1:])
result = validate_dataset(staged_path)
logs = sorted(raw_path.rglob("*.log"))
if len(logs) != 48:
    raise SystemExit(f"Expected 48 existing monthly pilot logs; found {len(logs)}")
print(f"Verified {result['staged']['dataset_version']}: {len(logs)} raw logs")
'@ | Set-Content -Path $Check -Encoding utf8
try {
    Invoke-Checked $VenvPython @($Check, (Join-Path $Root "fabric/staging/pilot-gold"), (Join-Path $Root "data/rawlogs"))
} finally {
    Remove-Item $Check -ErrorAction SilentlyContinue
}

Write-Step "Building the Rayfin uploader app..."
Push-Location $AppDir
try { Invoke-Checked "npm.cmd" @("run", "build") } finally { Pop-Location }

if ($SkipWheel) {
    Write-Output "App/data/notebook preflight passed. Runtime wheel build was explicitly skipped."
    Write-Output "No Fabric resources changed. Model execution needs a built wheel installed in a compatible session."
    exit 0
}

$Wheels = Join-Path $Root "fabric/build/wheels"
New-Item -ItemType Directory -Force -Path $Wheels | Out-Null
Write-Step "Building the Python wheel..."
Invoke-Checked $VenvPython @("-m", "pip", "wheel", "--no-deps", "--no-build-isolation", "--no-index", (Join-Path $Root "python"), "--wheel-dir", $Wheels)

$Built = Get-ChildItem -Path $Wheels -Filter *.whl
if (-not $Built) { Fail "Wheel build produced no .whl file." }
foreach ($wheel in $Built) {
    "{0}  {1}" -f (Get-FileHash -Algorithm SHA256 $wheel.FullName).Hash.ToLower(), $wheel.FullName
}

Write-Step "Local preflight passed. No Fabric resources were created or changed."
