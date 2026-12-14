# Keep the unattended loop alive without a human watching.
#
# The stall threshold must exceed the worst legitimate gap between log lines:
# 30 min of sleep plus up to 11.7 min of discovery, 4 min of settlement and 15 min
# of analysis budget - roughly 61 min. At 45 min it killed a healthy process whose
# cycle had simply been slow, which cost a restart and a lost analysis window.
#
# Two failures actually happened while running overnight:
#   1. the process died and nobody noticed for hours;
#   2. the process stayed alive but stopped logging - a stalled DNS lookup froze it
#      for 73 minutes and then for nearly two hours.
#
# So this checks both: is the process there, and is it still making progress. It
# reads the timestamp of the LAST LOG LINE rather than the file's LastWriteTime,
# because Windows keeps a stale mtime on a file that is held open by a writer.

param(
    [int]$CheckSeconds   = 600,
    [int]$StallMinutes   = 80,
    [string]$ProjectDir  = "D:\soccer-signal-pipeline",
    [string]$LogName     = "logs\loop_err.log",
    # On a server the loop must run inside the project's venv, not the system
    # Python that happens to be first on PATH.
    [string]$PythonExe   = "",
    # Scheduled-task mode: check once and exit. The harness kills anything it
    # spawned when it restarts, so a self-healing timer task is what actually keeps
    # the loop alive across host restarts.
    [switch]$Once
)

$ErrorActionPreference = 'Continue'
Set-Location $ProjectDir

# The archive ships without a logs directory, so create it before anything tries to
# write there: Start-Process redirection fails outright when the target folder is
# missing, which silently left the loop never starting.
$logsDir = Join-Path $ProjectDir 'logs'
if (-not (Test-Path $logsDir)) { New-Item -ItemType Directory -Path $logsDir -Force | Out-Null }

$watchLog = Join-Path $ProjectDir 'logs\watchdog.log'
$loopLog  = Join-Path $ProjectDir $LogName

function Write-Watch([string]$Message) {
    $line = "{0} | {1}" -f (Get-Date -Format 'yyyy-MM-dd HH:mm:ss'), $Message
    Add-Content -Path $watchLog -Value $line -Encoding UTF8
}

function Get-LoopProcess {
    Get-CimInstance Win32_Process -Filter "Name='python.exe'" -ErrorAction SilentlyContinue |
        Where-Object { $_.CommandLine -like '*soccer_signal_pipeline*loop*' }
}

function Get-LastLogTime {
    if (-not (Test-Path $loopLog)) { return $null }
    $tail = Get-Content -Path $loopLog -Encoding UTF8 -Tail 1 -ErrorAction SilentlyContinue
    if (-not $tail) { return $null }
    # Strip ANSI colour codes, then read the leading HH:mm:ss.
    $clean = $tail -replace "\x1b\[[0-9;]*m", ''
    if ($clean -match '^(\d{2}):(\d{2}):(\d{2})') {
        $stamp = (Get-Date).Date.AddHours([int]$Matches[1]).AddMinutes([int]$Matches[2]).AddSeconds([int]$Matches[3])
        # The log line carries no date. Just after midnight the last line belongs to
        # yesterday, which would otherwise read as "23 hours in the future" and hide
        # a real stall.
        if ($stamp -gt (Get-Date).AddHours(1)) { $stamp = $stamp.AddDays(-1) }
        return $stamp
    }
    return $null
}

function Start-Loop {
    $env:PYTHONUNBUFFERED = '1'
    $env:PYTHONIOENCODING = 'utf-8'
    # The single-instance guard leaves its PID behind when a process is killed
    # outright. Clear it, or a recycled PID could block the restart forever.
    $pidFile = Join-Path $ProjectDir 'signals\loop.pid'
    if (Test-Path $pidFile) { Remove-Item $pidFile -Force -ErrorAction SilentlyContinue }
    # Roll the previous log so the stall detector reads a fresh file.
    if (Test-Path $loopLog) {
        Copy-Item $loopLog (Join-Path $ProjectDir 'logs\loop_err_prev.log') -Force -ErrorAction SilentlyContinue
    }
    $python = $PythonExe
    if (-not $python) {
        $venvPython = Join-Path $ProjectDir '.venv\Scripts\python.exe'
        $python = if (Test-Path $venvPython) { $venvPython } else { 'python' }
    }
    $proc = Start-Process -FilePath $python `
        -ArgumentList '-u', '-m', 'soccer_signal_pipeline', 'loop',
                      '--simulate', '--window', '24', '--every', '1800',
                      '--cycles', '0', '--out', 'signals' `
        -WorkingDirectory $ProjectDir `
        -RedirectStandardError $loopLog `
        -RedirectStandardOutput (Join-Path $ProjectDir 'logs\loop_out.log') `
        -WindowStyle Hidden -PassThru
    Write-Watch ("started loop PID {0} via {1}" -f $proc.Id, $python)
    return $proc
}

if (-not $Once) {
    Write-Watch ("watchdog started | check {0}s | stall {1}m" -f $CheckSeconds, $StallMinutes)
}

while ($true) {
    try {
        $proc = Get-LoopProcess

        if (-not $proc) {
            Write-Watch 'loop process is gone -> restarting'
            Start-Loop | Out-Null
        }
        else {
            $last = Get-LastLogTime
            if ($null -eq $last) {
                Write-Watch 'loop alive but the log has no readable timestamp; leaving it alone'
            }
            else {
                $age = ((Get-Date) - $last).TotalMinutes
                if ($age -gt $StallMinutes) {
                    Write-Watch ("loop PID {0} stalled: last log {1:N0} min old -> killing and restarting" -f $proc.ProcessId, $age)
                    Stop-Process -Id $proc.ProcessId -Force -ErrorAction SilentlyContinue
                    Start-Sleep -Seconds 3
                    Start-Loop | Out-Null
                }
            }
        }
    }
    catch {
        Write-Watch ("watchdog error: {0}" -f $_.Exception.Message)
    }
    if ($Once) { break }
    Start-Sleep -Seconds $CheckSeconds
}
