# One-shot setup for running the loop on a Windows machine / Windows Server.
#
# Run this from an elevated PowerShell inside the project directory:
#     cd C:\path\to\soccer-signal-pipeline
#     powershell -ExecutionPolicy Bypass -File deploy\setup-windows-server.ps1
#
# It installs the venv, verifies the API key, and registers a scheduled task that
# restarts the loop within ten minutes of it dying - the same arrangement that has
# kept the loop alive for weeks on the development machine.

param(
    [string]$ProjectDir = (Split-Path -Parent $PSScriptRoot),
    [int]$CheckSeconds  = 600,
    [switch]$SkipTask
)

$ErrorActionPreference = 'Stop'
Set-Location $ProjectDir
Write-Host "project: $ProjectDir"

# Everything (loop logs, watchdog log, archived signals) writes under these.
foreach ($sub in @('logs', 'signals')) {
    $path = Join-Path $ProjectDir $sub
    if (-not (Test-Path $path)) { New-Item -ItemType Directory -Path $path -Force | Out-Null }
}

# --- 1. Python version ------------------------------------------------------
# "python" on Windows is often the Microsoft Store stub in WindowsApps, which
# prints nothing and opens the store instead. Probe real interpreters and check
# that one actually answers before trusting it.
function Find-Python {
    $candidates = @(
        @{ Exe = 'python';  Pre = @() },
        @{ Exe = 'py';      Pre = @('-3') },
        @{ Exe = 'python3'; Pre = @() }
    )
    foreach ($candidate in $candidates) {
        $cmd = Get-Command $candidate.Exe -ErrorAction SilentlyContinue
        if (-not $cmd) { continue }
        if ($cmd.Source -like '*\WindowsApps\*') {
            Write-Host "  skipping store stub: $($cmd.Source)" -ForegroundColor DarkGray
            continue
        }
        try {
            $out = & $cmd.Source @($candidate.Pre) -c "import sys;print('%d.%d'%sys.version_info[:2])" 2>$null
        } catch { continue }
        if ("$out" -match '^\s*(\d+\.\d+)\s*$') {
            return @{ Exe = $cmd.Source; Pre = $candidate.Pre; Version = $Matches[1] }
        }
    }
    return $null
}

Write-Host "looking for Python 3.11+"
$found = Find-Python
if (-not $found) {
    Write-Host ""
    Write-Host "No working Python found." -ForegroundColor Red
    Write-Host "  - If 'python' opens the Microsoft Store, install the real thing:" -ForegroundColor Yellow
    Write-Host "      https://www.python.org/downloads/windows/  (3.12 or newer)" -ForegroundColor Yellow
    Write-Host "    and tick 'Add python.exe to PATH' during install." -ForegroundColor Yellow
    Write-Host "  - Then close and reopen PowerShell, and run this script again." -ForegroundColor Yellow
    throw "python not found"
}
$python  = $found.Exe
$pyPre   = $found.Pre
$version = $found.Version
Write-Host "python $version at $python"
if ([version]$version -lt [version]'3.11') {
    throw "need Python 3.11+, found $version at $python"
}

# --- 2. Virtual environment -------------------------------------------------
$venvPython = Join-Path $ProjectDir '.venv\Scripts\python.exe'
if (-not (Test-Path $venvPython)) {
    Write-Host "creating .venv"
    & $python @pyPre -m venv .venv
}
& $venvPython -m pip install -U pip --quiet
Write-Host "installing the project (this may take a minute)"
& "$ProjectDir\.venv\Scripts\pip.exe" install -e $ProjectDir --quiet
if ($LASTEXITCODE -ne 0) { throw "pip install -e . failed" }

# --- 3. API key -------------------------------------------------------------
$envFile = Join-Path $ProjectDir '.env'
if (-not (Test-Path $envFile)) {
    Write-Host ""
    Write-Host "No .env found. Create it with your OpenRouter key:" -ForegroundColor Yellow
    Write-Host '  "OPENROUTER_API_KEY=sk-or-v1-..." | Out-File -FilePath .env -Encoding ascii'
    throw ".env missing"
}
# UTF-8 with BOM is tolerated by the loader, but ASCII avoids the issue entirely.
$keyLine = Get-Content $envFile | Where-Object { $_ -match '^OPENROUTER_API_KEY=sk-or-' }
if (-not $keyLine) { throw ".env has no OPENROUTER_API_KEY=sk-or-... line" }

# --- 4. Verify --------------------------------------------------------------
Write-Host "verifying configuration"
& $venvPython -m soccer_signal_pipeline validate-config --simulate
if ($LASTEXITCODE -ne 0) { throw "validate-config failed" }

Write-Host "checking Polymarket reachability"
try {
    $r = Invoke-WebRequest -Uri 'https://gamma-api.polymarket.com/events?limit=1' -TimeoutSec 20 -UseBasicParsing
    Write-Host "  gamma HTTP $($r.StatusCode)"
} catch {
    Write-Host "  gamma unreachable: $($_.Exception.Message)" -ForegroundColor Red
    Write-Host "  fix networking (or a proxy) before starting the loop" -ForegroundColor Red
}

if ($SkipTask) { Write-Host "skipping task registration (-SkipTask)"; return }

# --- 5. Scheduled task: check every 10 minutes, start the loop if it is gone --
$watchdog = Join-Path $ProjectDir 'watchdog.ps1'
$action = 'powershell.exe -NoProfile -ExecutionPolicy Bypass -File "{0}" -Once -ProjectDir "{1}" -CheckSeconds {2}' -f $watchdog, $ProjectDir, $CheckSeconds

Write-Host "registering scheduled task SoccerSignalWatchdog"
schtasks /Create /TN "SoccerSignalWatchdog" /TR $action /SC MINUTE /MO 10 /F | Out-Null

# schtasks defaults are hostile to an unattended box: no start on battery, stop on
# battery, and a 3-day execution limit.
$task = Get-ScheduledTask -TaskName 'SoccerSignalWatchdog'
$task.Settings.DisallowStartIfOnBatteries = $false
$task.Settings.StopIfGoingOnBatteries     = $false
$task.Settings.StartWhenAvailable         = $true
$task.Settings.ExecutionTimeLimit         = 'PT0S'
Set-ScheduledTask -TaskName 'SoccerSignalWatchdog' -Settings $task.Settings | Out-Null

Write-Host "starting the loop now"
Start-ScheduledTask -TaskName 'SoccerSignalWatchdog'
Start-Sleep -Seconds 12

Write-Host ""
Write-Host "done. useful commands:" -ForegroundColor Green
Write-Host '  Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -like "*soccer_signal_pipeline*loop*" }'
Write-Host "  .venv\Scripts\python -m soccer_signal_pipeline results"
Write-Host "  Get-Content logs\watchdog.log -Tail 20"
Write-Host "  schtasks /Run /TN SoccerSignalWatchdog     # force a restart now"
