@echo off
setlocal enabledelayedexpansion
chcp 65001 >nul
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"
cd /d "%~dp0"

set "PY=%~dp0.venv\Scripts\python.exe"
if not exist "%PY%" set "PY=python"

set "REPORT=%~dp0_pytest_report.txt"

echo === Kairos tests (per-file, hang-isolated) ===
echo interpreter: %PY%
echo.

rem --- kill stray MCP servers from an aborted run ---
rem Scoped to node processes whose command line mentions THIS repo: a bare
rem `taskkill /F /IM node.exe` also killed the vite dev server and every
rem unrelated node app on the machine.
powershell -NoProfile -Command "Get-CimInstance Win32_Process | Where-Object { $_.Name -eq 'node.exe' -and $_.CommandLine -like '*%~dp0*' } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }"

rem --- per-test timeout so a single hung test is named and killed, not frozen ---
set "ARGS=-q --color=no -p no:cacheprovider"
"%PY%" -c "import pytest_timeout" >nul 2>&1 && set "ARGS=%ARGS% --timeout=120"

echo Kairos per-file run -- %DATE% %TIME% > "%REPORT%"
echo args: %ARGS% >> "%REPORT%"

for /r "%~dp0tests" %%F in (test_*.py) do (
  echo. >> "%REPORT%"
  echo ==== %%F ==== >> "%REPORT%"
  "%PY%" -m pytest %ARGS% "%%F" >> "%REPORT%" 2>&1
  echo [exit !ERRORLEVEL!] %%F
)

powershell -NoProfile -Command "Get-CimInstance Win32_Process | Where-Object { $_.Name -eq 'node.exe' -and $_.CommandLine -like '*%~dp0*' } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }"

echo.
echo ---- overall summary (passed/failed lines) ----
powershell -NoProfile -Command "Select-String -Path '%REPORT%' -Pattern 'passed','failed','error' | Select-Object -Last 15 | ForEach-Object { $_.Line }"
echo.
echo Full log: %REPORT%
