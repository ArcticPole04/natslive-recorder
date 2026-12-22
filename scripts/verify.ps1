<#
.SYNOPSIS
  Thin entrypoint: all verification logic lives in the harness generic
  engine (tools\verify-engine.ps1); this project declares only WHAT to
  run, in verify.spec.json at the repo root.
#>
[CmdletBinding()]
param(
    [switch]$Fast
)

$ErrorActionPreference = "Stop"
$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$VerifyDir = Join-Path $RepoRoot ".verify"
$SpecPath = Join-Path $RepoRoot "verify.spec.json"

function Write-FailureStub {
    param([string]$Message, [int]$Code, [string]$HarnessPath)
    New-Item -ItemType Directory -Force -Path $VerifyDir | Out-Null
    $stamp = Get-Date
    $stub = [pscustomobject]@{
        schema = "harness-verify-results/v1"
        projectRoot = $RepoRoot
        specPath = $SpecPath
        harnessRoot = $HarnessPath
        fast = [bool]$Fast
        startedAt = $stamp.ToString("o")
        finishedAt = $stamp.ToString("o")
        elapsedSeconds = 0
        overall = "FAILED"
        exitCode = $Code
        steps = @()
    }
    $jsonText = $stub | ConvertTo-Json -Depth 6
    [System.IO.File]::WriteAllText((Join-Path $VerifyDir "results.json"), $jsonText, (New-Object System.Text.UTF8Encoding($false)))
    Add-Content -Path (Join-Path $VerifyDir "summary.log") -Value ("[{0}] FAILED (wrapper preflight): {1}" -f ($stamp.ToString("yyyy-MM-dd HH:mm:ss")), $Message) -Encoding UTF8
}

function Exit-WithStub {
    param([string]$Message, [string]$HarnessPath)
    Write-Host "FAILED: $Message" -ForegroundColor Red
    try { Write-FailureStub -Message $Message -Code 127 -HarnessPath $HarnessPath } catch { }
    exit 127
}

function Resolve-HarnessRoot {
    if ($env:DEV_HARNESS) { return $env:DEV_HARNESS }
    $u = [Environment]::GetEnvironmentVariable("DEV_HARNESS", "User")
    if ($u) { return $u }
    $m = [Environment]::GetEnvironmentVariable("DEV_HARNESS", "Machine")
    if ($m) { return $m }
    # Fallback inference: <Dev>\projects\<this-repo> -> <Dev>\_harness
    $candidate = Join-Path (Split-Path -Parent (Split-Path -Parent $RepoRoot)) "_harness"
    if (Test-Path -LiteralPath $candidate) { return $candidate }
    return $null
}

$HarnessRoot = Resolve-HarnessRoot
if (-not $HarnessRoot) {
    Exit-WithStub "DEV_HARNESS not set and harness root not inferable. Set DEV_HARNESS to the _harness directory." ""
}

$Engine = Join-Path $HarnessRoot "tools\verify-engine.ps1"
if (-not (Test-Path -LiteralPath $Engine)) {
    Exit-WithStub "Generic verify engine not found: $Engine" $HarnessRoot
}

if (-not (Test-Path -LiteralPath $SpecPath)) {
    Exit-WithStub "verify.spec.json missing at $SpecPath" $HarnessRoot
}

# Launch the engine as a child process so its exit code propagates
# reliably and its `exit` cannot terminate the caller's host session.
$ShellExe = (Get-Process -Id $PID).Path
$EngineArgs = @("-NoProfile", "-ExecutionPolicy", "Bypass", "-File", $Engine, "-SpecPath", $SpecPath, "-ProjectRoot", $RepoRoot)
if ($Fast) { $EngineArgs += "-Fast" }

$prevEap = $ErrorActionPreference
$ErrorActionPreference = "Continue"
& $ShellExe @EngineArgs
$code = $LASTEXITCODE
$ErrorActionPreference = $prevEap
if ($null -eq $code) { $code = 1 }
exit $code
