[CmdletBinding()]
param(
    [ValidateSet("all","foundation","app","ml","analytics")]
    [string]$Lane = "all",
    [string]$Resume,
    [ValidateSet("I","A","Interactive","Autopilot")]
    [string]$Mode,
    [switch]$Preflight,
    [switch]$NotebooksDone,
    [switch]$RetryFailedNotebooks,
    [switch]$RetryPublication,
    [string]$Tenant,
    [string]$Capacity,
    [string]$Workspace,
    [string]$Lakehouse,
    [switch]$Yes,
    [switch]$Help
)

$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot
$Node = Get-Command node -ErrorAction SilentlyContinue
if (-not $Node) {
    Write-Error "ERROR: Node.js 24 with bundled npm is required"
    exit 1
}
$NodeMajor = & node -p "process.versions.node.split('.')[0]"
if ($LASTEXITCODE -ne 0 -or $NodeMajor -ne "24") {
    $NodeVersion = & node --version
    Write-Error "ERROR: Node.js 24 is required; active runtime is $NodeVersion"
    exit 1
}
$Npm = Get-Command npm.cmd -ErrorAction SilentlyContinue
if (-not $Npm) {
    Write-Error "ERROR: npm bundled with Node.js 24 is required"
    exit 1
}

if ($Help) {
    Write-Output "Usage: .\scripts\deploy.ps1 [-Lane all|foundation|app|ml|analytics] [-Resume RUN_ID] [-Mode I|A|Interactive|Autopilot] [-NotebooksDone] [-RetryFailedNotebooks] [-RetryPublication] [-Preflight] [-Yes] [-Tenant GUID] [-Capacity NAME] [-Workspace NAME] [-Lakehouse NAME]"
    exit 0
}

$args = @("$Root/scripts/deploy.mjs", "--lane", $Lane)
if ($Resume) { $args += @("--resume", $Resume) }
if ($Mode) { $args += @("--mode", $Mode) }
if ($Preflight) { $args += "--preflight" }
if ($NotebooksDone) { $args += "--notebooks-done" }
if ($RetryFailedNotebooks) { $args += "--retry-failed-notebooks" }
if ($RetryPublication) { $args += "--retry-publication" }
if ($Tenant) { $args += @("--tenant", $Tenant) }
if ($Capacity) { $args += @("--capacity", $Capacity) }
if ($Workspace) { $args += @("--workspace", $Workspace) }
if ($Lakehouse) { $args += @("--lakehouse", $Lakehouse) }
if ($Yes) { $args += "--yes" }

Set-Location $Root
& node @args
exit $LASTEXITCODE
