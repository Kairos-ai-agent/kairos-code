"""Diagnostics: what is this process doing *right now*.

Every "又卡住了，但不知道卡在哪" report so far had to be answered by
reconstructing timestamps after the fact, because nothing exposed the state of
the thing that was stuck. Reading a log after a restart cannot answer it at all.

Three read-only views:

* ``/api/diagnostics/llm-calls`` — in-flight model calls with phase + silence
* ``/api/diagnostics/asyncio``   — every live task and the line it is parked on
* ``/api/diagnostics/stack``     — plain thread stacks, for a wedged thread

These expose internal paths, task names and provider metadata. They are
protected by ``require_admin`` (token, or loopback peer when no token is
configured) — the old "all local, the server binds 127.0.0.1" assumption no
longer holds once the server is bound for IM callbacks. The thread stack dump
is additionally opt-in via ``KAIROS_ENABLE_STACK_DUMP=1``.
"""
from __future__ import annotations

import asyncio
import faulthandler
import os
import tempfile
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import PlainTextResponse

from api.auth import redact_sensitive_text, require_admin
from kairos.llm import live_calls

router = APIRouter(dependencies=[Depends(require_admin)])

#: Frames per task. A deep asyncio chain is mostly framework plumbing; the
#: innermost few frames are where the wait actually is.
_FRAME_LIMIT = 8


def _redact(value: Any) -> Any:
    if isinstance(value, str):
        return redact_sensitive_text(value)
    if isinstance(value, dict):
        return {k: _redact(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_redact(v) for v in value]
    return value


@router.get("/llm-calls")
async def llm_calls() -> dict:
    """Every model call currently in flight, oldest first.

    Empty means the process is not waiting on a provider — so a task that is
    "running" but has no call here is stuck somewhere else (a tool, a lock, an
    MCP server), which is exactly the distinction the UI could not make.
    """
    rows = live_calls.snapshot()
    return {
        "count": len(rows),
        "summary": _redact(live_calls.summary()),
        "calls": _redact(rows),
    }


@router.get("/asyncio")
async def asyncio_tasks() -> dict:
    """Live asyncio tasks and the source line each one is parked on."""
    out = []
    for task in asyncio.all_tasks():
        stack = task.get_stack(limit=_FRAME_LIMIT)
        out.append({
            "name": task.get_name(),
            "coro": getattr(task.get_coro(), "__qualname__",
                            str(task.get_coro())),
            "done": task.done(),
            "frames": [
                redact_sensitive_text(
                    f"{frame.f_code.co_filename}:{frame.f_lineno} "
                    f"in {frame.f_code.co_name}")
                for frame in stack
            ],
        })
    out.sort(key=lambda row: row["name"])
    return {"count": len(out), "tasks": out}


@router.get("/stack", response_class=PlainTextResponse)
def thread_stack() -> str:
    """Full thread dump — the fallback when a *thread* is wedged, not a task.

    ``faulthandler`` needs a real file descriptor, so a ``StringIO`` is not an
    option (it raises ``fileno``); a temporary file is. Disabled by default
    because a full dump includes every source path and local symbol name.
    """
    if os.environ.get("KAIROS_ENABLE_STACK_DUMP", "").strip().lower() not in (
            "1", "true", "yes"):
        raise HTTPException(404, "thread stack dump is disabled")
    try:
        with tempfile.TemporaryFile(mode="w+", encoding="utf-8",
                                    errors="replace") as handle:
            faulthandler.dump_traceback(file=handle, all_threads=True)
            handle.seek(0)
            return redact_sensitive_text(handle.read(), redact_paths=False)
    except Exception as exc:  # noqa: BLE001 - diagnostics must not 500
        return f"stack dump unavailable: {type(exc).__name__}\n"
