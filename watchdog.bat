@echo off
chcp 65001 >nul 2>&1
cd /d "%~dp0"
setlocal EnableDelayedExpansion

REM ---------------------------------------------------------------------------
REM Watch frontend vite on 3000 and backend kairos.main on one of PORTS.
REM
REM   backend down, frontend alive  -> restart the backend, keep watching
REM   frontend down, backend alive  -> kill the backend and exit
REM   both down                     -> exit
REM
REM Backend liveness is detected by LISTENING port, not by command line: a
REM half-started process can match the cmdline while nothing is listening.
REM
REM R38.6.5 fixes for the "kairos-backend window spam" report:
REM   * timeout /t needs an input handle and fails in a hidden console, so the
REM     loop spun freely and spawned 13 backends in 10 seconds. Use ping now.
REM   * start "title" /min batch.bat opens cmd /K, which keeps the console open
REM     forever after the batch ends, so dead attempts piled up as
REM     kairos-backend windows. Use start "" /b cmd /c batch.bat instead.
REM   * after a restart, wait for the port before looping so a slow boot
REM     cannot trigger a second spawn.
REM ---------------------------------------------------------------------------
set "PORTS=8900 9527 8964 8966 8909"
rem 8000 used to sit in this list as a "backend fallback" port, but it is the
rem most common dev port on any machine: a foreign vite/uvicorn listening on
rem 8000 made the watchdog believe the backend was alive, so the self-heal
rem never ran. The backend's real ports are below (serve=8900, launcher=9527).
set "KILLPORTS=8900 9527 8964 8966 8909"
set "NETFILE=%TEMP%\kairos_netstat.txt"

:loop
call :sleep 5
call :refresh
if defined BACKUP if defined FRONTUP goto loop
if defined BACKUP if not defined FRONTUP goto stop_backend
if not defined BACKUP if defined FRONTUP goto restart_backend
exit /b 0

:restart_backend
echo [watchdog] backend down - restarting
start "" /b cmd /c ""%~dp0start_backend.bat""
set /a WAITS=0
:wait_loop
call :sleep 3
call :refresh
if defined BACKUP goto loop
set /a WAITS+=1
if %WAITS% lss 8 goto wait_loop
echo [watchdog] backend still down after 24s - retrying
goto loop

:stop_backend
echo [watchdog] frontend gone - stopping backend
rem Scoped to processes started from THIS repo: killing by port alone would
rem take down whatever foreign app happens to listen on one of these ports.
powershell -NoProfile -Command "Get-CimInstance Win32_Process | Where-Object { ($_.Name -eq 'python.exe' -or $_.Name -eq 'node.exe') -and $_.CommandLine -like '*%~dp0*' } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }"
rem Fallback: the cmdline filter can match nothing (an older backend started
rem with a RELATIVE python path carries no repo path in its CommandLine),
rem which left an orphan holding the port forever - the next launch then hit
rem the stale-process problem stop.vbs documents. Kill by the backend's own
rem ports, the same scoped list stop.vbs uses.
netstat -aon | findstr /i "LISTENING" > "%NETFILE%" 2>nul
for %%p in (%KILLPORTS%) do call :kill_port %%p
exit /b 0

:kill_port
set "PIDS="
for /f "tokens=5" %%a in ('findstr /c:":%1 " "%NETFILE%"') do set "PIDS=!PIDS! %%a"
if not defined PIDS exit /b 0
for %%a in (!PIDS!) do taskkill /f /pid %%a >nul 2>&1
exit /b 0

:refresh
netstat -aon | findstr /i "LISTENING" > "%NETFILE%" 2>nul
set "BACKUP="
for %%p in (%PORTS%) do findstr /c:":%%p " "%NETFILE%" >nul 2>&1 && set "BACKUP=1"
set "FRONTUP="
findstr /c:":3000 " "%NETFILE%" >nul 2>&1 && set "FRONTUP=1"
exit /b 0

:sleep
ping -n %1 127.0.0.1 >nul 2>&1
exit /b 0
