"""REST surface for durable chat-turn tasks (P1 task lane).

All paths live under ``/api/projects`` next to the legacy ``/chat`` handler.
The legacy endpoint is deliberately untouched: IM lanes, older clients and a
large body of tests still depend on its synchronous ``{"reply": ...}`` shape.
The UI now uses this lane instead.
"""
from __future__ import annotations

import logging
from typing import List

from fastapi import APIRouter, Depends, Header, HTTPException
from pydantic import BaseModel

from api.auth import require_admin
from kairos import cost as _cost
from kairos.chat_tasks import get_service, retry_slots_left
from kairos.llm import live_calls

logger = logging.getLogger(__name__)
# The entire task lane used to rely on the global middleware alone. Keep an
# explicit dependency here too so a router mounted on another app stays gated.
router = APIRouter(dependencies=[Depends(require_admin)])


class SubmitTaskRequest(BaseModel):
    message: str
    attachments: List[str] = []
    voice_mode: bool = False
    # P1-8: optional client-supplied key. Same key + same project => the
    # original task is returned instead of starting a duplicate LLM run.
    client_request_id: str = ""


# The header pill needs the tasks that are still working in *any* project:
# switching projects does not stop a task, so a project-scoped list would go
# blank exactly when the user has walked away from the running work. Kept on
# its own router because its path has no ``{project_id}`` prefix.
global_router = APIRouter(dependencies=[Depends(require_admin)])


def _public(rec: dict) -> dict:
    """Trim the row to what the UI needs (never leak the whole checkpoint)."""
    ckpt = rec.get("checkpoint") or {}
    progress = rec.get("progress") or {}
    return {
        "id": rec.get("id"),
        "project_id": rec.get("project_id"),
        "status": rec.get("status"),
        "message": rec.get("message", ""),
        "reply": rec.get("result", ""),
        "error": rec.get("error", ""),
        "steps": int(progress.get("steps") or len(ckpt.get("steps") or [])),
        # D-7: the completion criterion the next resume() will check. The
        # pill can show "交付物已核对" without reading the checkpoint itself.
        "deliverables": [str(d) for d in (ckpt.get("deliverables") or []) if d],
        "last_tool": (ckpt.get("last_tool") or progress.get("last_tool") or ""),
        "reason": ckpt.get("reason", ""),
        # Finer than ``reason``: a stall and a dropped socket are both
        # "network" for retrying, but "模型长时间没有响应" and "连接中断" are
        # not the same message to a user.
        "failure_kind": str(ckpt.get("failure_kind") or ""),
        # Finding #8: retryable / manual / terminal is a *verdict*, not just a
        # provider error string. The pill uses it to say "fix your key and
        # continue" instead of offering a pointless blind retry.
        "failure_action": str(ckpt.get("failure_action") or ""),
        # Cumulative LLM spend for this task chain. Since P0-1 this figure
        # also drives the per-task cap; ``token_estimated`` flags figures
        # derived from the weighted estimator rather than provider usage.
        "usage": dict(ckpt.get("usage") or progress.get("usage") or {}),
        # D-9: the call that was in flight when a hard kill happened.
        "interrupted_call": ckpt.get("interrupted_call"),
        "elapsed_s": progress.get("elapsed_s", 0),
        "parent_task_id": rec.get("parent_task_id", ""),
        "created_at": rec.get("created_at", 0),
        "updated_at": rec.get("updated_at", 0),
        # A running task is not something to "resume" — the old rule
        # (``or bool(ckpt.get("steps"))``) only worked because steps were
        # persisted at pause time. Now that the checkpoint is written while
        # the task runs, that test would offer "continue" on live work.
        "resumable": rec.get("status") in ("paused", "failed", "cancelled"),
        # True while a recovery timer is still going to pick this task up by
        # itself: a restart-parked row at boot, a network-interrupted or a
        # budget-spent one waiting out its retry delay. Lets the pill say
        # "resuming automatically" instead of offering a button that is
        # about to be handled anyway.
        # The slot is *windowed* (retry_slots_left): the lifetime
        # ``auto_resumed`` counter would still claim "pending" for a chain
        # that spent its two attempts days ago, which is exactly the row the
        # sweeper is now re-offering.
        "auto_resume_pending": (
            rec.get("status") == "paused"
            and str(ckpt.get("reason") or "") in ("restart", "network",
                                                  "timeout")
            and retry_slots_left(ckpt) > 0
        ),
        # What the process is waiting on right now (a running task), or what it
        # was waiting on when it was paused (frozen into the checkpoint). This
        # is the field that answers "卡在哪里" without reading a log: without
        # it the only visible fact was the last step that had *finished*.
        "live": _live_of(ckpt, str(rec.get("id") or "")),
    }


def _live_of(ckpt: dict, task_id: str = ""):
    """Live call for *this* task: frozen one if paused, else its running one.

    D-2: ``rows[0]`` used to pick the globally oldest in-flight call, so with
    two concurrent tasks both pills showed — and both watchdogs judged — the
    same call. Filter by task id; legacy frozen checkpoints without an id are
    still accepted for backwards compatibility.
    """
    frozen = ckpt.get("live")
    if frozen:
        owner = frozen.get("task_id")
        if not owner or not task_id or owner == task_id:
            return frozen
        return None
    try:
        rows = live_calls.task_lane_snapshot(task_id or None)
    except Exception:  # noqa: BLE001 - the list must render without telemetry
        logger.debug("live-call snapshot failed; omitting the field",
                     exc_info=True)
        return None
    return rows[0] if rows else None


@router.post("/{project_id}/chat/tasks", status_code=202)
async def submit_chat_task(
    project_id: str, request: SubmitTaskRequest,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
):
    """Create + start a task, returning its id immediately (no long socket).

    A repeated ``client_request_id`` (body) or ``Idempotency-Key`` header
    returns the existing task with HTTP 202 — no second task, no new spend.
    """
    if not (request.message or "").strip() and not request.attachments:
        raise HTTPException(status_code=400, detail="message is required")
    header_key = idempotency_key.strip() \
        if isinstance(idempotency_key, str) else ""
    key = (request.client_request_id or "").strip() or header_key
    svc = get_service()
    # Typed explicitly (not a dict splat) so mypy checks every argument
    # against submit()'s keyword-only signature.
    try:
        rec = await svc.submit(
            project_id, request.message,
            attachments=request.attachments,
            voice_mode=request.voice_mode,
            client_request_id=key,
        )
    except _cost.DailyBudgetExceeded as exc:
        raise HTTPException(status_code=503, detail=str(exc))
    except _cost.BudgetExceeded as exc:
        raise HTTPException(status_code=409, detail=exc.resume_message())
    return {"task": _public(rec), "accepted": True}


@router.get("/{project_id}/chat/tasks")
async def list_chat_tasks(project_id: str, active_only: bool = False,
                         limit: int = 50):
    """Task list; ``active_only`` powers the refresh/reconnect recovery."""
    recs = get_service().list(project_id, active_only=active_only,
                              limit=min(max(limit, 1), 200))
    return {"tasks": [_public(r) for r in recs]}


@global_router.get("/chat/tasks")
async def list_open_chat_tasks(limit: int = 20):
    """Every unfinished task, across projects — the header pill's source.

    Unfinished means queued, running or paused: the pill is the only place a
    background task is listed, so a paused one still has to be there to offer
    "resume".

    Local single-user app, so "all projects" is the user's own work; nothing
    is filtered by ownership here because nothing else is either.
    """
    svc = get_service()
    recs = svc.list_open(limit=min(max(limit, 1), 100))
    names = svc.project_names()
    out = []
    for rec in recs:
        item = _public(rec)
        item["project_name"] = names.get(str(rec.get("project_id")), "")
        out.append(item)
    return {"tasks": out}


@router.get("/{project_id}/chat/tasks/{task_id}")
async def get_chat_task(project_id: str, task_id: str):
    rec = get_service().get(task_id)
    if rec is None or rec.get("project_id") != project_id:
        raise HTTPException(status_code=404, detail="task not found")
    return {"task": _public(rec)}


def _guard(project_id: str, task_id: str) -> dict:
    rec = get_service().get(task_id)
    if rec is None or rec.get("project_id") != project_id:
        raise HTTPException(status_code=404, detail="task not found")
    return rec


@router.post("/{project_id}/chat/tasks/{task_id}/pause")
async def pause_chat_task(project_id: str, task_id: str, reason: str = "user"):
    _guard(project_id, task_id)
    try:
        rec = await get_service().pause(task_id, reason=reason)
    except KeyError:
        raise HTTPException(status_code=404, detail="task not found")
    return {"task": _public(rec), "paused": True}


@router.post("/{project_id}/chat/tasks/{task_id}/resume")
async def resume_chat_task(project_id: str, task_id: str):
    """Continue a paused/failed task from its checkpoint as a new turn."""
    _guard(project_id, task_id)
    try:
        rec = await get_service().resume(task_id)
    except KeyError:
        raise HTTPException(status_code=404, detail="task not found")
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    return {"task": _public(rec), "resumed": True}


@router.post("/{project_id}/chat/tasks/{task_id}/cancel")
async def cancel_chat_task(project_id: str, task_id: str):
    _guard(project_id, task_id)
    try:
        rec = await get_service().cancel(task_id)
    except KeyError:
        raise HTTPException(status_code=404, detail="task not found")
    return {"task": _public(rec), "cancelled": True}
