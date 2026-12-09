@echo off
chcp 65001 >nul 2>&1
cd /d "%~dp0"

REM ---------------------------------------------------------------------------
REM Single source of truth for starting the Kairos backend.
REM Called by start.vbs on first launch and by watchdog.bat for auto-heal.
REM
REM R38.6.4: call the venv interpreter by ABSOLUTE PATH. Do NOT go back to
REM "activate.bat then python -m kairos.main". That activate.bat still
REM hard-codes the OLD repo location while the repo has since moved (E:,
REM then F:), so it prepended a non-existent Scripts dir to PATH
REM and "python" resolved to a foreign interpreter without pydantic_settings.
REM The backend then died in under a second, nothing listened on any port and
REM the UI showed HTTP 500 upstream returned text/plain on every /api call.
REM
REM Output is appended to logs\backend_out.log so a crash is diagnosable.
REM ---------------------------------------------------------------------------

if not exist logs mkdir logs

rem NOTE: no literal parentheses inside the echo lines below - inside a
rem parenthesized `if (...)` block, an unquoted `)` closes the block early and
rem silently breaks everything after it (that is exactly how this check used
rem to break the whole launcher).
if not exist ".venv\Scripts\python.exe" (
    echo [start_backend] .venv\Scripts\python.exe not found. 1>&2
    echo [start_backend] Create it first:  python -m venv .venv 1>&2
    echo [start_backend] then install:  ".venv\Scripts\python.exe" -m pip install -e ".[dev]" 1>&2
    echo [start_backend] this used to fail silently inside the log file. 1>&2
    exit /b 1
)

set "KAIROS_SKIP_WORKTREES=1"
if not defined KAIROS_PORT set "KAIROS_PORT=9527"

rem Start by ABSOLUTE interpreter path. A relative "./.venv/Scripts/python.exe"
rem works for the process itself, but its CommandLine then contains no repo
rem path, so watchdog.bat's "stopped from THIS repo" filter matches nothing
rem and the auto-heal path can never stop this backend.
"%~dp0.venv\Scripts\python.exe" -m kairos.main >> logs\backend_out.log 2>&1
