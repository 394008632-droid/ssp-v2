<#
.SYNOPSIS
    One-command launcher for soccer-signal-pipeline.

.DESCRIPTION
    Handles the three things that used to require manual setup:

    1. runs from the project directory no matter where you invoke it from;
    2. makes the package importable (installs it in editable mode on first run,
       or falls back to setting PYTHONPATH for this process only);
    3. forwards every argument to the CLI unchanged.

    Parameter names use -HomeTeam / -AwayTeam because $Home is a read-only
    PowerShell automatic variable and cannot be used as a parameter name.

.PARAMETER Command
    CLI sub-command: run | validate-config | show-latest | list-models.
    Defaults to "run".

.PARAMETER HomeTeam
    Home team name (required for "run").

.PARAMETER AwayTeam
    Away team name (required for "run").

.PARAMETER Slug
    Polymarket market slug (required for "run" unless -ConditionId is given).

.PARAMETER ConditionId
    Polymarket condition id, used instead of -Slug.

.PARAMETER Simulate
    Real model calls through OpenRouter with mocked order books.

.PARAMETER DryRun
    Fully offline: fixture models and fixture order books.

.PARAMETER Out
    Signal output directory (default: signals).

.PARAMETER NoFailFast
    Degrade instead of aborting when one step fails.

.PARAMETER Config
    Alternative config YAML path.

.PARAMETER Extra
    Any remaining CLI arguments, passed through verbatim.

.EXAMPLE
    .\run.ps1 -Command validate-config -Simulate

.EXAMPLE
    .\run.ps1 -HomeTeam "USA" -AwayTeam "Mexico" -Slug "usa-vs-mexico" -Simulate

.EXAMPLE
    .\run.ps1 -HomeTeam "USA" -AwayTeam "Mexico" -Slug "usa-vs-mexico" -DryRun
#>
[CmdletBinding()]
param(
    [ValidateSet('run', 'validate-config', 'show-latest', 'list-models', 'show-log',
                 'watch', 'calibrate', 'loop', 'record', 'results')]
    [string]$Command = 'run',

    [string]$HomeTeam,

    [string]$AwayTeam,

    [string]$Slug,
    [string]$ConditionId,
    [string]$Out,
    [string]$Config,

    [switch]$Simulate,
    [switch]$DryRun,
    [switch]$NoFailFast,
    [switch]$Auto,

    [Parameter(ValueFromRemainingArguments = $true)]
    [string[]]$Extra
)

$ErrorActionPreference = 'Stop'
# Redirected stderr is block-buffered on Windows, which makes log files lag by
# many minutes and look like a hung process. Unbuffered output keeps them live.
$env:PYTHONUNBUFFERED = '1'
$env:PYTHONIOENCODING = 'utf-8'
$projectRoot = $PSScriptRoot
Set-Location $projectRoot

# --- 1. make the package importable --------------------------------------
if (-not (Get-Command python -ErrorAction SilentlyContinue)) {
    Write-Error "python not found on PATH. Install Python 3.11+ first."
    exit 1
}

function Test-PackageInstalled {
    python -c "import soccer_signal_pipeline" 2>$null
    return ($LASTEXITCODE -eq 0)
}

if (-not (Test-PackageInstalled)) {
    Write-Host "[setup] package not importable, running 'pip install -e .' ..." -ForegroundColor Cyan
    python -m pip install -e . --no-deps --quiet 2>&1 | Out-Null
    if (-not (Test-PackageInstalled)) {
        Write-Host "[setup] install failed (no network?), falling back to PYTHONPATH" -ForegroundColor Yellow
        $env:PYTHONPATH = Join-Path $projectRoot 'src'
    }
}

# --- 2. warn early about a missing key, without blocking dry-run ---------
if ($Simulate -and -not $env:OPENROUTER_API_KEY) {
    $homeEnvFile = Join-Path ([Environment]::GetFolderPath('UserProfile')) '.env'
    if (-not (Test-Path $homeEnvFile) -and -not (Test-Path '.env')) {
        Write-Host "[warn] -Simulate needs OPENROUTER_API_KEY in .env or the environment" -ForegroundColor Yellow
    }
}

# --- 3. build the argument list ------------------------------------------
$configPath = if ($Config) { $Config } else { 'config/default.yaml' }
$cliArgs = @('--config', $configPath, $Command)

if ($Command -eq 'run') {
    # -Auto picks the match itself, so team names and slug are not required.
    if (-not $Auto) {
        if (-not $HomeTeam -or -not $AwayTeam) {
            Write-Error "run needs -HomeTeam and -AwayTeam (or use -Auto)"
            exit 1
        }
        if (-not $Slug -and -not $ConditionId) {
            Write-Error "run needs -Slug or -ConditionId (or use -Auto)"
            exit 1
        }
    }
    if ($HomeTeam) { $cliArgs += @('--home', $HomeTeam) }
    if ($AwayTeam) { $cliArgs += @('--away', $AwayTeam) }
    if ($Slug) { $cliArgs += @('--slug', $Slug) }
    if ($ConditionId) { $cliArgs += @('--condition-id', $ConditionId) }
    if ($Out) { $cliArgs += @('--out', $Out) }
    if ($Auto) { $cliArgs += '--auto' }
    if ($Simulate) { $cliArgs += '--simulate' }
    if ($DryRun) { $cliArgs += '--dry-run' }
    if ($NoFailFast) { $cliArgs += '--no-fail-fast' }
}
elseif ($Command -eq 'loop') {
    if ($Out) { $cliArgs += @('--out', $Out) }
    if ($Simulate) { $cliArgs += '--simulate' }
    if ($DryRun) { $cliArgs += '--dry-run' }
}
elseif ($Command -eq 'validate-config') {
    if ($Simulate) { $cliArgs += '--simulate' }
}
elseif ($Command -eq 'show-latest') {
    if ($Out) { $cliArgs += @('--out', $Out) }
}

if ($Extra) { $cliArgs += $Extra }

# --- 4. run --------------------------------------------------------------
Write-Host "[launch] python -m soccer_signal_pipeline $($cliArgs -join ' ')" -ForegroundColor DarkGray
python -m soccer_signal_pipeline @cliArgs
exit $LASTEXITCODE

