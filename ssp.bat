@echo off
setlocal EnableDelayedExpansion

rem ===========================================================================
rem  soccer-signal-pipeline launcher for cmd.exe / double-click
rem
rem  Forwards every argument to run.ps1 unchanged, so all commands work:
rem    ssp.bat                      interactive menu
rem    ssp.bat run                  pipeline (dry-run by default)
rem    ssp.bat run --simulate       real models, mocked order book
rem    ssp.bat watch --discover 3   sample books, no model calls
rem    ssp.bat calibrate            spread/depth report
rem    ssp.bat validate-config
rem
rem  Why a launcher is needed: windows blocks .ps1 by default (execution
rem  policy), and `python -m soccer_signal_pipeline` only resolves after an
rem  editable install or from the project root.
rem ===========================================================================

set "PROJECT_DIR=%~dp0"
pushd "%PROJECT_DIR%" >nul 2>&1
if errorlevel 1 (
    echo [ERROR] cannot enter project directory: %PROJECT_DIR%
    pause
    exit /b 1
)

rem --- 1. locate PowerShell (prefer pwsh 7, fall back to Windows PowerShell) --
set "PS="
where pwsh >nul 2>&1 && set "PS=pwsh"
if not defined PS (
    where powershell >nul 2>&1 && set "PS=powershell"
)
if not defined PS (
    echo [ERROR] PowerShell not found. Windows 10+ ships powershell.exe;
    echo         if this is a stripped-down environment, install PowerShell 7.
    popd >nul
    pause
    exit /b 1
)

rem --- 2. locate python ------------------------------------------------------
where python >nul 2>&1
if errorlevel 1 (
    echo [ERROR] python not found on PATH.
    echo         Install Python 3.11+ and enable "Add python.exe to PATH".
    popd >nul
    pause
    exit /b 1
)

if "%~1"=="" goto :menu
if /i "%~1"=="help" goto :help
if /i "%~1"=="menu" goto :menu

rem --- 3. validate the sub-command before invoking PowerShell ----------------
set "KNOWN="
for %%C in (run loop settle results validate-config show-latest list-models show-log watch calibrate) do (
    if /i "%~1"=="%%C" set "KNOWN=1"
)
if not defined KNOWN (
    echo [ERROR] unknown command: %~1
    echo.
    echo Run "ssp.bat help" to see the available commands.
    popd >nul
    exit /b 1
)

rem --- 4. pass through to run.ps1 -------------------------------------------
%PS% -NoProfile -ExecutionPolicy Bypass -File "%PROJECT_DIR%run.ps1" %*
set "EXITCODE=%ERRORLEVEL%"
popd >nul
exit /b %EXITCODE%

:menu
cls
echo ============================================================
echo   soccer-signal-pipeline
echo   project: %PROJECT_DIR%
echo ============================================================
echo.
echo   1^) dry-run        offline: fixtures, no keys, no network
echo   2^) auto           next real match on Polymarket (no team names!)
echo   3^) loop           RUN CONTINUOUSLY: every match of the day
echo   4^) results        win-rate track record of past predictions
echo   5^) simulate       real models via OpenRouter, mocked book
echo   6^) validate       check API keys and model routing
echo   7^) list-models    which models this region can reach
echo   8^) watch          sample order books (no model calls)
echo   9^) calibrate      spread/depth report from collected books
echo   a^) show-latest    print the current signal
echo   b^) settle         grade finished predictions now
echo   c^) tests          run the pytest suite
echo   0^) exit
echo.

:menu_prompt
set "CHOICE="
set /p "CHOICE=select (0-9/a-c, q to quit): "
rem set /p leaves the variable undefined when it hits EOF (piped/redirected input
rem with no more lines). Looping back would wait forever, so exit instead.
if not defined CHOICE goto :end

rem Trim accidental whitespace and a trailing carriage return.
set "CHOICE=%CHOICE: =%"
if not defined CHOICE goto :menu_prompt_retry
if /i "%CHOICE%"=="q" goto :end
if /i "%CHOICE%"=="quit" goto :end
if /i "%CHOICE%"=="exit" goto :end

if "%CHOICE%"=="1" set "TARGET=run-dry" & goto :menu_run
if "%CHOICE%"=="2" goto :menu_auto
if "%CHOICE%"=="3" goto :menu_loop
if "%CHOICE%"=="4" goto :menu_results
if "%CHOICE%"=="5" set "TARGET=run-sim" & goto :menu_run
if "%CHOICE%"=="6" goto :menu_validate
if "%CHOICE%"=="7" goto :menu_models
if "%CHOICE%"=="8" goto :menu_watch
if "%CHOICE%"=="9" goto :menu_calibrate
if /i "%CHOICE%"=="a" goto :menu_latest
if /i "%CHOICE%"=="b" goto :menu_settle
if /i "%CHOICE%"=="c" goto :menu_tests
if "%CHOICE%"=="0" goto :end
echo   [ not a valid choice: "%CHOICE%" - enter 0-9/a-c, or q to quit ]
goto :menu_prompt

:menu_prompt_retry
echo   [ nothing entered - enter 0-9/a-c, or q to quit ]
goto :menu_prompt

:menu_loop
echo.
echo   CONTINUOUS MODE
echo   ---------------
echo   Analyses every football match of the day, records each edge it finds,
echo   and grades finished matches so the win rate can be measured.
echo   Costs OpenRouter credit for every match it analyses. Ctrl+C to stop.
echo.
set "LOOP_WINDOW="
set /p "LOOP_WINDOW=how many hours ahead count as today? (default 24): "
if not defined LOOP_WINDOW set "LOOP_WINDOW=24"
set "LOOP_EVERY="
set /p "LOOP_EVERY=seconds between passes? (default 900): "
if not defined LOOP_EVERY set "LOOP_EVERY=900"
set "LOOP_CYCLES="
set /p "LOOP_CYCLES=how many passes? (default 0 = run until Ctrl+C): "
if not defined LOOP_CYCLES set "LOOP_CYCLES=0"
echo.
call :launch loop --window !LOOP_WINDOW! --every !LOOP_EVERY! --cycles !LOOP_CYCLES! --simulate
goto :after

:menu_results
echo.
call :launch results
goto :after

:menu_settle
echo.
call :launch settle
goto :after

:menu_auto
echo.
echo   The pipeline will find the next football match on Polymarket that kicks
echo   off within the window and already lists a home/draw/away market.
echo.
set "WINDOW="
set /p "WINDOW=look ahead how many hours? (default 24): "
if not defined WINDOW set "WINDOW=24"
set "PICK="
set /p "PICK=which one? 1 = next to kick off, 2 = the one after, ... (default 1): "
if not defined PICK set "PICK=1"
call :launch run --auto --window !WINDOW! --next !PICK! --simulate
goto :after

:menu_run
echo.
set "HOME_TEAM="
set "AWAY_TEAM="
set "SLUG="
set /p "HOME_TEAM=home team (e.g. USA): "
if not defined HOME_TEAM goto :menu_run_missing
set /p "AWAY_TEAM=away team (e.g. Mexico): "
if not defined AWAY_TEAM goto :menu_run_missing
set /p "SLUG=polymarket slug (e.g. usa-vs-mexico): "
if not defined SLUG goto :menu_run_missing
echo.
if "!TARGET!"=="run-dry" (
    call :launch run --home "!HOME_TEAM!" --away "!AWAY_TEAM!" --slug "!SLUG!" --dry-run
    goto :after
)
call :launch run --home "!HOME_TEAM!" --away "!AWAY_TEAM!" --slug "!SLUG!" --simulate
goto :after

:menu_run_missing
echo.
echo   [cancelled: all three fields are required]
echo.
echo   Tip: for non-interactive use, skip the menu and pass flags directly:
echo        ssp.bat run --home USA --away Mexico --slug usa-vs-mexico --dry-run
timeout /t 3 >nul
goto :menu

:menu_validate
echo.
call :launch validate-config
goto :after

:menu_models
echo.
call :launch list-models
goto :after

:menu_watch
echo.
echo   sweeps the lowest-liquidity noise out first (--max-spread 0.5)
echo.
set /p "ROUNDS=rounds (default 1): "
if "!ROUNDS!"=="" set "ROUNDS=1"
call :launch watch --discover 3 --max-spread 0.5 --rounds !ROUNDS! --interval 600
goto :after

:menu_calibrate
echo.
call :launch calibrate --live-only
goto :after

:menu_latest
echo.
call :launch show-latest
goto :after

:menu_tests
echo.
echo running pytest...
%PS% -NoProfile -ExecutionPolicy Bypass -Command ^
  "if (Test-Path '%PROJECT_DIR%\.venv\Scripts\python.exe') { & '%PROJECT_DIR%\.venv\Scripts\python.exe' -m pytest } else { python -m pytest }"
goto :after

:launch
echo ------------------------------------------------------------
%PS% -NoProfile -ExecutionPolicy Bypass -File "%PROJECT_DIR%run.ps1" %*
set "EXITCODE=%ERRORLEVEL%"
echo ------------------------------------------------------------
echo exit code: %EXITCODE%
exit /b %EXITCODE%

:after
echo.
rem `pause` waits for a key press that never arrives when stdin is redirected
rem (piping, scheduled task, CI), which would hang the caller forever. Ask
rem PowerShell whether stdin is a real console before waiting.
%PS% -NoProfile -Command "if ([Console]::IsInputRedirected) { exit 1 } else { exit 0 }"
if not errorlevel 1 pause
goto :menu

:help
echo.
echo soccer-signal-pipeline launcher
echo.
echo   ssp.bat                          interactive menu
echo   ssp.bat run --home A --away B --slug S [--dry-run^|--simulate]
echo   ssp.bat watch --discover 3 --rounds 12 --interval 600
echo   ssp.bat calibrate --live-only
echo   ssp.bat validate-config --simulate
echo   ssp.bat list-models
echo   ssp.bat show-latest
echo   ssp.bat show-log --live-only
echo.
echo all arguments are forwarded to run.ps1 unchanged
popd >nul
exit /b 0

:end
popd >nul
exit /b 0
