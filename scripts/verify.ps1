<#
.SYNOPSIS
  Project verify stub: locates the harness shared wrapper
  (bin\verify-wrapper.ps1) and delegates to it. All verification
  logic lives in the harness; this project declares steps in
  scripts\verify.spec.json (next to this stub).
#>
[CmdletBinding()]
param(
    [switch]$Fast
)

$ErrorActionPreference = "Stop"
$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path

function Resolve-HarnessRoot {
    if ($env:DEV_HARNESS) { return $env:DEV_HARNESS }
    $u = [Environment]::GetEnvironmentVariable("DEV_HARNESS", "User")
    if ($u) { return $u }
    $m = [Environment]::GetEnvironmentVariable("DEV_HARNESS", "Machine")
    if ($m) { return $m }
    $candidate = Join-Path (Split-Path -Parent (Split-Path -Parent $RepoRoot)) "_harness"
    if (Test-Path -LiteralPath $candidate) { return $candidate }
    return $null
}

function Write-MinimalStub {
    param([string]$Message, [string]$HarnessPath)
    $verifyDir = Join-Path $RepoRoot ".verify"
    New-Item -ItemType Directory -Force -Path $verifyDir | Out-Null
    $stamp = Get-Date
    $stub = [pscustomobject]@{
        schema = "harness-verify-results/v1"
        projectRoot = $RepoRoot
        specPath = (Join-Path $RepoRoot "scripts\verify.spec.json")
        harnessRoot = $HarnessPath
        fast = [bool]$Fast
        startedAt = $stamp.ToString("o")
        finishedAt = $stamp.ToString("o")
        elapsedSeconds = 0
        overall = "FAILED"
        exitCode = 127
        steps = @()
    }
    $jsonText = $stub | ConvertTo-Json -Depth 6
    [System.IO.File]::WriteAllText((Join-Path $verifyDir "results.json"), $jsonText, (New-Object System.Text.UTF8Encoding($false)))
    Add-Content -Path (Join-Path $verifyDir "summary.log") -Value ("[{0}] FAILED (stub preflight): {1}" -f ($stamp.ToString("yyyy-MM-dd HH:mm:ss")), $Message) -Encoding UTF8
}

$HarnessRoot = Resolve-HarnessRoot
$Wrapper = if ($HarnessRoot) { Join-Path $HarnessRoot "bin\verify-wrapper.ps1" } else { $null }
if (-not $Wrapper -or -not (Test-Path -LiteralPath $Wrapper)) {
    Write-Host "FAILED: Harness verify wrapper not found (set DEV_HARNESS to the _harness directory)." -ForegroundColor Red
    try { Write-MinimalStub -Message "harness verify wrapper not found" -HarnessPath $HarnessRoot } catch { }
    exit 127
}

$ShellExe = (Get-Process -Id $PID).Path
$WrapperArgs = @("-NoProfile", "-ExecutionPolicy", "Bypass", "-File", $Wrapper, "-ProjectRoot", $RepoRoot)
if ($Fast) { $WrapperArgs += "-Fast" }

$prevEap = $ErrorActionPreference
$ErrorActionPreference = "Continue"
& $ShellExe @WrapperArgs
$code = $LASTEXITCODE
$ErrorActionPreference = $prevEap
if ($null -eq $code) { $code = 1 }
exit $code
