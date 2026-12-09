"""Durable chat-turn tasks — the P1 ("task lane") execution service.

Why this exists
---------------
``POST /api/projects/{id}/chat`` used to *be* the execution: one HTTP request
awaited the whole Coder turn. Every guard we added around it (120s axios
timeout, 300s server deadline, 240s coder budget) was a workaround for the
same structural problem — the turn's lifetime was tied to a socket. Raise the
timeout and long tasks still die; lower it and normal work gets cut in half.

This module promotes a turn into a **task**:

* ``submit()`` writes a row and returns immediately (no socket to time out).
* The turn runs in a tracked ``asyncio.Task``; a bus listener records real
  progress (``tool.call`` / ``tool.result`` / ``agent.chat``) into a checkpoint.
* There is **no per-turn duration ceiling**. A task is only retired when it makes
  no *substantive* progress for ``KAIROS_CHAT_TASK_IDLE_S`` (default: long
  enough for one full model call, i.e. the per-call LLM budget + 60s).
  A reasoning tail or a heartbeat does NOT count as progress — that is what
  distinguishes "stuck" from "working on a long job". The one ceiling is the
  *chain* total: ``KAIROS_CHAT_TASK_CHAIN_DEADLINE_S`` (default 12h) caps the
  whole resume chain on wall-clock time, so a task that keeps being revived
  still stops. When it fires the task is paused with its checkpoint intact
  and no automatic retry; ``resume()`` refuses an expired chain the same way,
  so the user starts a fresh task instead.
* On idle / pause / cancel / restart the checkpoint survives in SQLite, so
  ``resume()`` starts a new turn with an explicit "don't redo these steps"
  handoff instead of making the model re-investigate the workspace for two
  minutes.

This is a **context-level resume**, not a mid-LLM-call stack resume: the Coder
loop is not rewindable without a much larger refactor. What is preserved is
the original request, the ordered list of completed operations, and the
interruption point — which is what the user actually needs to continue.

The synchronous ``/chat`` endpoint stays untouched for IM lanes and older
clients. Both lanes share ``_chat_turn_impl``, so routing, memory, artifacts
and message persistence behave identically.
"""
# Split (item 7, step 2): the former single-file service is now three
# modules. Pure helpers and constants live in ``kairos.chat_tasks_helpers``,
# ``_Runtime`` lives in ``kairos.chat_tasks_runtime``, and this file keeps
# the service itself (``ChatTaskService`` with ``_run`` / ``_watchdog`` /
# sweeps), the process singleton, and ``retry_slots_left``.
#
# Why the service stays here instead of moving to a ``service.py``:
# ``tests/test_chat_tasks.py`` monkeypatches module attributes on THIS
# module (``WATCHDOG_TICK_S``, ``model_silence_guard_s``,
# ``_complete_budget_s``, ``auto_resume_enabled``, ``NETWORK_RESUME_DELAY_S``)
# and the code under test reads those names as the globals of the module
# where it is *defined*. Moving ``_watchdog`` / ``schedule_retry`` /
# ``resume_after_restart`` / ``sweep_parked_retries`` (or ``retry_slots_left``)
# to another module would silently unplug those patch points: the tests
# would read the unpatched values (5s tick, ~150s silence guard, 30s retry
# delay, auto-resume on). The silent-model-call and network-retry tests
# depend on the patched values to pass at all, not just to run fast. Any
# later step that moves the service must first move those patch points to
# the new module and update the tests; until then the class stays here.
# The sibling-module layout (instead of a ``chat_tasks/`` package) is the
# same one step 1 used for ``api/routes/projects.py``: the MuseLink helper
# has no delete operation, so ``kairos/chat_tasks.py`` cannot be removed to
# make room for a package directory.
from __future__ import annotations

import asyncio
import logging
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from kairos import cost as _cost
from kairos.chat_tasks_helpers import (
    _COST_CALLBACKS_INSTALLED,
    _REASON_LABELS,
    _RESUME_PREFIX,
    _STATUS_RANK,
    _chain_deadline_failure_kind,
    _chain_deadline_message,
    _chain_started_wall,
    _complete_budget_s,
    _format_tokens,
    _llm_budget_s,
    _record_auto_attempt,
    _short_duration,
    _usage_suffix,
    _window_attempts,
    AUTO_RETRY_REASONS,
    AUTO_RESUME_DELAY_S,
    AUTO_RESUME_ENV,
    AUTO_RESUME_MAX_AGE_S,
    AUTO_RESUME_MAX_ATTEMPTS,
    AUTO_RESUME_WINDOW_S,
    CHAIN_DEADLINE_KIND,
    COMPLETE_STALL_BUDGET_S,
    DEFAULT_CHAIN_DEADLINE_S,
    DEFAULT_IDLE_S,
    FAILED_IN_PILL_LIMIT,
    FAILED_IN_PILL_MAX_AGE_S,
    IDLE_AFTER_LLM_BUDGET_S,
    IDLE_RESUME_DELAY_S,
    MAX_CHECKPOINT_STEPS,
    NETWORK_RESUME_DELAY_S,
    PROGRESS_EMIT_INTERVAL_S,
    PROGRESS_TOPICS,
    RETRY_SWEEP_INTERVAL_S,
    STALE_RUNNING_S,
    SWEEP_MAX_AGE_S,
    TASK_TOPICS,
    TIMEOUT_RESUME_DELAY_S,
    TOPIC_CANCELLED,
    TOPIC_FAILED,
    TOPIC_PAUSED,
    TOPIC_PREFIX,
    TOPIC_PROGRESS,
    TOPIC_RESUMED,
    TOPIC_STARTED,
    TOPIC_SUCCEEDED,
    WATCHDOG_TICK_S,
    auto_resume_enabled,
    build_resume_message,
    chain_deadline_s,
    chain_expired,
    classify_failure,
    completed_step_count,
    ensure_cost_callbacks,
    harvest_deliverables,
    idle_timeout_s,
    llm_budget_s,
    missing_deliverables,
    model_silence_guard_s,
    unwrap_resume_intent,
)
from kairos.chat_tasks_runtime import _Runtime
from kairos.core.chat_task_states import (
    ACTIVE_STATUSES, CANCELLED, FAILED, PAUSED, QUEUED, RESUMABLE_STATUSES,
    RESUMED, RETRYABLE_KINDS, RUNNING, SUCCEEDED, TERMINAL_STATUSES,
    failure_action,
)
from kairos.core.message_bus import Message
from kairos.llm import live_calls
from kairos.task_lane import TASK_LANE  # re-exported for existing callers
from kairos.turn_outcome import OK as OUTCOME_OK
from kairos.turn_outcome import TIMEOUT as OUTCOME_TIMEOUT

logger = logging.getLogger(__name__)

__all__ = [
    "ACTIVE_STATUSES", "AUTO_RETRY_REASONS", "AUTO_RESUME_DELAY_S",
    "AUTO_RESUME_ENV", "AUTO_RESUME_MAX_AGE_S", "AUTO_RESUME_MAX_ATTEMPTS",
    "AUTO_RESUME_WINDOW_S", "CANCELLED", "CHAIN_DEADLINE_KIND",
    "COMPLETE_STALL_BUDGET_S", "ChatTaskService", "DEFAULT_CHAIN_DEADLINE_S",
    "DEFAULT_IDLE_S", "FAILED", "FAILED_IN_PILL_LIMIT",
    "FAILED_IN_PILL_MAX_AGE_S", "IDLE_AFTER_LLM_BUDGET_S",
    "IDLE_RESUME_DELAY_S", "MAX_CHECKPOINT_STEPS", "NETWORK_RESUME_DELAY_S",
    "OUTCOME_OK", "OUTCOME_TIMEOUT", "PAUSED", "PROGRESS_EMIT_INTERVAL_S",
    "PROGRESS_TOPICS", "QUEUED", "RESUMABLE_STATUSES", "RESUMED",
    "RETRYABLE_KINDS", "RETRY_SWEEP_INTERVAL_S", "RUNNING", "STALE_RUNNING_S",
    "SUCCEEDED", "SWEEP_MAX_AGE_S", "TASK_LANE", "TASK_TOPICS",
    "TERMINAL_STATUSES", "TIMEOUT_RESUME_DELAY_S", "TOPIC_CANCELLED",
    "TOPIC_FAILED", "TOPIC_PAUSED", "TOPIC_PREFIX", "TOPIC_PROGRESS",
    "TOPIC_RESUMED", "TOPIC_STARTED", "TOPIC_SUCCEEDED", "WATCHDOG_TICK_S",
    "_COST_CALLBACKS_INSTALLED", "_REASON_LABELS", "_RESUME_PREFIX",
    "_Runtime", "_STATUS_RANK", "_chain_deadline_failure_kind",
    "_chain_deadline_message", "_chain_started_wall", "_complete_budget_s",
    "_format_tokens", "_llm_budget_s", "_record_auto_attempt",
    "_short_duration", "_usage_suffix", "_window_attempts",
    "auto_resume_enabled", "build_resume_message", "chain_deadline_s",
    "chain_expired", "classify_failure", "completed_step_count",
    "ensure_cost_callbacks", "get_service", "harvest_deliverables",
    "idle_timeout_s", "llm_budget_s", "missing_deliverables",
    "model_silence_guard_s", "retry_slots_left", "set_service",
    "unwrap_resume_intent",
]

def retry_slots_left(ckpt: Dict[str, Any]) -> int:
    """Automatic retries the chain still has (0 = the user must click 继续).

    Finding #9: the old bus text promised "稍后自动重试" whenever the env
    switch was on, but ``schedule_retry()`` silently returns once
    ``AUTO_RESUME_MAX_ATTEMPTS`` is spent. The pill already knew that; the
    bubble did not. Both now read the same number.

    The count is windowed (see :data:`AUTO_RESUME_WINDOW_S`): attempts older
    than the window no longer count, so a provider that failed all afternoon
    does not silently steal every retry the chain will ever have. Checkpoints
    written before the window existed carry only the lifetime ``auto_resumed``
    counter and no timestamps; those keep their exact old verdict so an elder
    chain is never suddenly granted fresh attempts.
    """
    if not auto_resume_enabled():
        return 0
    return max(0, AUTO_RESUME_MAX_ATTEMPTS - _window_attempts(ckpt))

def _default_orch() -> Any:
    """Resolve the live orchestrator lazily (avoids an app import cycle)."""
    from api import deps
    return deps.orchestrator

class ChatTaskService:
    """One instance per process; installed on ``app.state`` at startup."""

    def __init__(self, orch_getter: Optional[Callable[[], Any]] = None):
        self._orch_getter = orch_getter or _default_orch
        self._runtime: Dict[str, _Runtime] = {}
        # Filled by reconcile(), drained by resume_after_restart().
        self._orphans: List[str] = []
        # Delayed retries of network-interrupted tasks. Held so they are not
        # garbage-collected mid-sleep and so shutdown can cancel them.
        self._retry_tasks: set = set()
        # The one background sweeper that re-offers parked retries whose
        # windowed budget has freed up (see sweep_parked_retries).
        self._sweeper: Optional[asyncio.Task] = None
        # D-1 / 性能 P0-1: ONE listener for the whole service. The old code
        # registered one *sync* lambda per running task on every message bus
        # event — O(N) unfiltered calls, all on the event-loop thread.
        self._dispatch_token: Optional[int] = None
        self._dispatch_bus: Any = None

    # ---------------------------------------------------------------- infra
    def _orch(self) -> Any:
        return self._orch_getter()

    def _project_root(self, project_id: str) -> Optional[Path]:
        """The project's working directory, or None when unresolvable.

        Mirrors the API layer's resolution (``work_dir`` wins over
        ``workspace``) without importing the API package — deliverable
        bookkeeping must work for background turns and must never be the
        thing that fails a turn.
        """
        if not project_id:
            return None
        try:
            project = self._orch().get_project(project_id)
        except Exception:  # noqa: BLE001 - bookkeeping must not raise
            logger.debug("project %s unresolvable for deliverables",
                         project_id, exc_info=True)
            return None
        raw = getattr(project, "work_dir", None) \
            or getattr(project, "workspace", None)
        if not raw:
            return None
        try:
            return Path(str(raw)).resolve()
        except OSError:
            logger.debug("project %s root unresolvable: %r",
                         project_id, raw, exc_info=True)
            return None

    @property
    def _bus(self):
        return self._orch().message_bus

    def _db(self):
        orch = self._orch()
        return getattr(orch, "_db", None) or getattr(orch, "db", None)

    async def _emit(self, topic: str, rec: Dict[str, Any], *,
                    content: str = "", status: str = "", **extra: Any) -> None:
        """Publish one task event on the existing bus/WS channel.

        ``sender`` keeps the ``<project_id>.`` prefix and ``metadata`` carries
        ``project_id``, so the frontend's cross-project isolation works
        unchanged. Task topics are intentionally NOT in ``CHAT_TOPICS``: they
        drive the status bar, never a conversation bubble.
        """
        meta: Dict[str, Any] = {
            "project_id": rec["project_id"],
            "task_id": rec["id"],
            "status": status or rec.get("status", ""),
            **extra,
        }
        try:
            await self._bus.publish(Message(
                sender=f"{rec['project_id']}.coder",
                receiver="user",
                topic=topic,
                content=content,
                msg_type="status",
                metadata=meta,
            ))
        except Exception:  # noqa: BLE001 - telemetry must never break a turn
            logger.debug("chat task event publish failed: %s", topic,
                         exc_info=True)

    def _write(self, task_id: str, **patch: Any) -> Optional[Dict[str, Any]]:
        return self._db().update_chat_task(task_id, **patch)

    # ---------------------------------------------------------------- public
    def get(self, task_id: str) -> Optional[Dict[str, Any]]:
        return self._db().load_chat_task(task_id)

    def list(self, project_id: str, *, active_only: bool = False,
             limit: int = 50) -> List[Dict[str, Any]]:
        return self._db().list_chat_tasks(project_id, active_only=active_only,
                                           limit=limit)

    def list_open(self, *, limit: int = 20) -> List[Dict[str, Any]]:
        """Every task that is not finished, across all projects.

        Drives the task pill above the composer. It has to be cross-project:
        leaving a project does not stop its task, so a project-scoped list
        would hide exactly the work the pill exists to surface. Newest first,
        because that is the order the user recognizes.

        ``paused`` is included with the live ones on purpose. A paused task is
        not finished, it is waiting for the user — and since the pill is now
        the only surface that lists background work, leaving paused out would
        make a stopped task unresumable the moment it left the screen.

        ``failed`` joins them for the same reason: a turn that died mid-way is
        work (26 steps in the case that prompted this) and it used to be
        reachable from nowhere at all — not the pill, not the thread. Recent
        ones only, so the pill never becomes a graveyard.
        """
        db = self._db()
        rows = db.list_chat_tasks_by_status(
            (QUEUED, RUNNING, PAUSED), limit=limit)
        failed = db.list_chat_tasks_since(
            (FAILED,), time.time() - FAILED_IN_PILL_MAX_AGE_S,
            limit=FAILED_IN_PILL_LIMIT)
        # Only failures that no later turn has taken over: resume() marks the
        # parent terminal, so this is belt-and-braces for rows edited by hand.
        taken = {str(r.get("parent_task_id") or "") for r in rows}
        failed = [r for r in failed if str(r.get("id")) not in taken]
        merged = sorted(
            [*rows, *failed],
            key=lambda r: (_STATUS_RANK.get(str(r.get("status")), 9),
                           -(r.get("created_at") or 0)),
        )
        return merged[:max(1, int(limit))]

    def project_names(self) -> Dict[str, str]:
        """``{project_id: name}`` for labelling the pill rows."""
        try:
            rows = self._db().load_projects(include_archived=True)
        except Exception:  # noqa: BLE001 - a label must never fail the list
            logger.debug("project name lookup failed", exc_info=True)
            return {}
        return {str(r.get("id")): str(r.get("name") or "") for r in rows}

    async def submit(self, project_id: str, message: str, *,
                     attachments: Optional[List[str]] = None,
                     voice_mode: bool = False,
                     parent_task_id: str = "",
                     resume_attempts: int = 0,
                     resume_log: Optional[List[float]] = None,
                     inherited_usage: Optional[Dict[str, Any]] = None,
                     client_request_id: str = "",
                     chain_started_wall: Optional[float] = None,
                     ) -> Dict[str, Any]:
        """Create a task and start it in the background; return immediately.

        ``inherited_usage`` carries the parent chain's recorded spend into the
        child so the pill shows one honest total instead of resetting to zero
        on every resume. It now also seeds the task's cost baseline (P0-1), so
        the cap covers the whole chain rather than a single row.
        ``resume_log`` carries the chain's windowed auto-resume timestamps,
        so a hop does not silently reset the retry budget.
        ``chain_started_wall`` carries the chain's wall-clock start (see
        ``chain_deadline_s``); a resume passes the parent's value so a hop
        cannot reset the total-time clock. ``None`` starts a fresh chain now.
        An already-expired chain is refused with ``ValueError`` — no row, no
        turn — so a stale resume cannot spend another call before the
        watchdog notices.
        ``client_request_id`` enforces submission idempotency (P1-8): a repeat
        returns the EXISTING task instead of starting a second LLM run.
        """
        db = self._db()
        # P1-8: idempotency FIRST — a duplicate must return its original task
        # even if a daily cap has since been reached.
        key = str(client_request_id or "").strip()
        if key:
            existing = db.find_chat_task_by_request_id(project_id, key)
            if existing is not None:
                logger.info("chat task idempotent hit: project=%s key=%s -> %s",
                            project_id, key, existing["id"])
                return existing
        # P0-1: global daily gate at submission time only (80% warn, 100% refuse).
        _cost.enforce_daily_budget()

        inherited_cost = 0.0
        if inherited_usage:
            try:
                inherited_cost = float(inherited_usage.get("cost_usd") or 0)
            except (TypeError, ValueError):
                inherited_cost = 0.0
        task_id = "ct-" + uuid.uuid4().hex[:12]
        # P0-1 / P1-10: pre-flight check with a weighted estimate of the first
        # call so an obviously over-budget chain is refused before any spend.
        est_tokens = _cost.estimate_tokens(message)
        meta_cap = (inherited_usage or {}).get("cost_cap_usd")
        try:
            meta_cap = float(meta_cap) if meta_cap is not None else None
        except (TypeError, ValueError):
            meta_cap = None
        decision = _cost.check_task_budget(
            task_id, model=str(getattr(self, "_model", "") or ""),
            prompt_tokens=est_tokens, cap_usd=meta_cap,
        )
        # The per-row baseline is empty for a fresh id; use the inherited cost
        # directly for the pre-flight so a resume cannot reset the budget.
        inherited_cap = decision.cap_usd
        if inherited_cap > 0 and inherited_cost + decision.estimated_next_usd > inherited_cap:
            raise _cost.BudgetExceeded(
                task_id, inherited_cost, inherited_cap,
                estimated_next_usd=decision.estimated_next_usd)
        _cost.set_task_baseline(task_id, inherited_cost)
        now = time.time()
        try:
            chain_start = (float(chain_started_wall)
                           if chain_started_wall is not None else now)
        except (TypeError, ValueError):
            chain_start = now
        if chain_expired(chain_start, now=now):
            raise ValueError(
                f"chat task chain started at {chain_start} already exceeded "
                f"the chain deadline ({chain_deadline_s():.0f}s)")
        initial_ckpt: Dict[str, Any] = {"chain_started_wall": chain_start}
        if resume_attempts:
            initial_ckpt["auto_resumed"] = int(resume_attempts)
        log = [t for t in (resume_log or []) if isinstance(t, (int, float))]
        if log:
            initial_ckpt["auto_resume_log"] = log
        if inherited_usage:
            initial_ckpt["usage"] = dict(inherited_usage)
        rec: Dict[str, Any] = {
            "id": task_id,
            "project_id": project_id,
            "status": QUEUED,
            "message": message or "",
            "attachments": list(attachments or []),
            "voice_mode": "1" if voice_mode else "",
            "result": "",
            "error": "",
            "checkpoint": initial_ckpt,
            "progress": {"steps": 0, "last_tool": ""},
            "heartbeat_at": now,
            "created_at": now,
            "updated_at": now,
            "parent_task_id": parent_task_id or "",
            "client_request_id": key,
        }
        try:
            db.save_chat_task(rec)
        except Exception as exc:  # noqa: BLE001 - UNIQUE race on (project, key)
            if key:
                winner = db.find_chat_task_by_request_id(project_id, key)
                if winner is not None:
                    logger.info("chat task idempotent race resolved: %s", exc)
                    return winner
            raise
        rt = _Runtime()
        rt.cost_cap_usd = meta_cap
        rt.chain_started_wall = chain_start
        rt.auto_resumed = max(0, int(resume_attempts or 0))
        rt.auto_resume_log = list(log)
        if inherited_usage:
            try:
                rt.usage = {
                    "cost_usd": float(inherited_usage.get("cost_usd") or 0),
                    "tokens": int(inherited_usage.get("tokens") or 0),
                    "calls": int(inherited_usage.get("calls") or 0),
                    "token_estimated": bool(inherited_usage.get(
                        "token_estimated", False)),
                }
            except (TypeError, ValueError):
                logger.debug("unreadable inherited usage for %s", task_id)
        if meta_cap is not None:
            rt.usage["cost_cap_usd"] = meta_cap  # carried in every checkpoint
        self._runtime[task_id] = rt
        rt.task = asyncio.create_task(self._run(task_id))
        rt.task.add_done_callback(lambda _t: None)  # keep a strong ref
        # Return the queued row; callers poll/subscribe for the running state.
        return rec

    async def pause(self, task_id: str, *, reason: str = "user") -> Dict[str, Any]:
        """Checkpoint and stop the turn without discarding its context."""
        rec = self.get(task_id)
        if rec is None:
            raise KeyError(task_id)
        if rec["status"] in TERMINAL_STATUSES:
            return rec
        rt = self._runtime.get(task_id)
        ckpt = rt.checkpoint(reason, rec["message"]) if rt else {
            **(rec.get("checkpoint") or {}), "reason": reason}
        # Freeze what the process was waiting on at this instant. The turn is
        # cancelled a few lines down, which empties the live registry, so this
        # is the last chance to explain a pause the user did not ask for.
        live = live_calls.task_lane_snapshot()[:1]
        if live:
            ckpt["live"] = live[0]
        retry_left = retry_slots_left(ckpt)
        rec = self._write(task_id, status=PAUSED, checkpoint=ckpt,
                          error="", heartbeat_at=time.time()) or rec
        await self._emit(TOPIC_PAUSED, rec, status=PAUSED,
                         content=self._pause_message(reason, live, retry_left),
                         reason=reason, steps=len(ckpt.get("steps") or []),
                         live=list(live), retry_left=retry_left)
        if rt is not None:
            rt.paused_by = reason
            if rt.task is not None and not rt.task.done():
                rt.task.cancel()
        return rec

    @staticmethod
    def _pause_message(reason: str,
                       live: List[Dict[str, Any]],
                       retry_left: int = 0) -> str:
        """One sentence that says what stopped and whether it will resume.

        ``retry_left`` is the *actual* number of automatic attempts left. When
        it is zero the sentence must not promise a retry the scheduler has
        already refused (finding #9).
        """
        label = _REASON_LABELS.get(reason, reason)
        auto = reason in AUTO_RETRY_REASONS
        if live:
            row = live[0]
            model = row.get("model") or row.get("provider") or "模型"
            waited = _short_duration(
                row.get("phase_s") or row.get("elapsed_s") or 0)
            if auto:
                if reason == "network":
                    # Keep the "没有返回" wording: it is the honest description
                    # of a silent model call and several callers/tests key on it.
                    if retry_left > 0:
                        return (f"任务已暂停：{model} 已 {waited} 没有返回，"
                                f"稍后自动重试（还可重试 {retry_left} 次）。")
                    return (f"任务已暂停：{model} 已 {waited} 没有返回，"
                            "自动重试次数已用尽，进度已保留，可点击继续。")
                if retry_left > 0:
                    return (f"任务已暂停（{label}）：{model} 已 {waited}，"
                            f"稍后自动重试（还可重试 {retry_left} 次）。")
                return (f"任务已暂停（{label}）：{model} 已 {waited}，"
                        "自动重试次数已用尽，进度已保留，可点击继续。")
            return (f"任务已暂停（{label}）：{model} 已 {waited}，"
                    "进度已保留，可点击继续。")
        if auto and retry_left > 0:
            return (f"任务已暂停（{label}），稍后自动重试"
                    f"（还可重试 {retry_left} 次）。")
        return f"任务已暂停（{label}），进度已保留，可点击继续接着做。"

    async def cancel(self, task_id: str) -> Dict[str, Any]:
        rec = self.get(task_id)
        if rec is None:
            raise KeyError(task_id)
        # Finding #7: pause() had this guard, cancel() did not — a succeeded
        # row could be rewritten as cancelled. The persistence layer now
        # rejects the transition too; this stops the misleading bus event as
        # well as the bad write.
        if rec["status"] in TERMINAL_STATUSES:
            return rec
        rt = self._runtime.get(task_id)
        ckpt = rt.checkpoint("cancelled", rec["message"]) if rt else \
            {**(rec.get("checkpoint") or {}), "reason": "cancelled"}
        rec = self._write(task_id, status=CANCELLED, checkpoint=ckpt,
                          heartbeat_at=time.time()) or rec
        await self._emit(TOPIC_CANCELLED, rec, status=CANCELLED,
                         content="任务已取消。", steps=len(ckpt.get("steps") or []))
        if rt is not None and rt.task is not None and not rt.task.done():
            rt.task.cancel()
        return rec

    async def resume(self, task_id: str) -> Dict[str, Any]:
        """Continue a paused task from its checkpoint as a fresh turn."""
        rec = self.get(task_id)
        if rec is None:
            raise KeyError(task_id)
        if rec["status"] not in RESUMABLE_STATUSES:
            raise ValueError(f"task {task_id} is {rec['status']}, not resumable")
        ckpt = rec.get("checkpoint") or {}
        # D-7: the checkpoint may carry the previous run's deliverable list.
        # If every entry is already a real, non-empty file in the workspace,
        # the goal is achieved — starting another turn is exactly the 11-09
        # "task re-runs for ever" failure this check exists to stop.
        deliverables = [str(d) for d in (ckpt.get("deliverables") or []) if d]
        if deliverables:
            root = self._project_root(rec["project_id"])
            missing = missing_deliverables(deliverables, root)
            if not missing:
                shown = "、".join(f"`{d}`" for d in deliverables[:8])
                more = (f" 等 {len(deliverables)} 项"
                        if len(deliverables) > 8 else "")
                result_text = (f"任务目标已达成，无需继续。已核对交付物："
                               f"{shown}{more}。")
                rec = self._write(task_id, status=SUCCEEDED,
                                  result=result_text,
                                  heartbeat_at=time.time()) or rec
                await self._emit(TOPIC_SUCCEEDED, rec, status=SUCCEEDED,
                                 content="任务已完成（交付物已核对，无需继续）。",
                                 reply=result_text,
                                 deliverables=list(deliverables))
                return rec
        message = build_resume_message(ckpt, rec.get("message") or "")
        if deliverables:
            root = self._project_root(rec["project_id"])
            missing = missing_deliverables(deliverables, root)
            achieved = [d for d in deliverables if d not in missing]
            if achieved:
                # Tell the continuation what is already on disk so the child
                # turn does not regenerate finished work.
                message += ("\n\n已确认完成的交付物："
                            + "、".join(f"`{d}`" for d in achieved)
                            + "；请勿重复生成这些文件。")
        # Chain deadline: a chain that already spent its total budget must
        # not start another turn. Keep the parent paused (checkpoint intact)
        # and say so, instead of spawning a child the watchdog would retire
        # at once. The checkpoint carries the chain start; rows written
        # before the chain clock existed fall back to their created_at.
        chain_start = _chain_started_wall(ckpt, rec)
        if chain_expired(chain_start):
            logger.warning("chat task %s chain started at %s exceeded the "
                           "chain deadline; not resuming", task_id, chain_start)
            ckpt = dict(ckpt)
            ckpt["reason"] = "chain_deadline"
            ckpt["failure_kind"] = _chain_deadline_failure_kind()
            ckpt["failure_action"] = failure_action(ckpt["failure_kind"])
            rec = self._write(task_id, status=PAUSED, checkpoint=ckpt,
                              heartbeat_at=time.time()) or rec
            await self._emit(TOPIC_PAUSED, rec, status=PAUSED,
                             content=_chain_deadline_message(),
                             reason="chain_deadline",
                             steps=len(ckpt.get("steps") or []),
                             failure_kind=ckpt["failure_kind"],
                             failure_action=ckpt["failure_action"],
                             retry_left=0)
            return rec
        # Finding #2: claim the handoff with a compare-and-swap *before* the
        # first await. The old code checked the status, awaited submit(), then
        # wrote RESUMED — two concurrent resume() calls both passed the check
        # and each spawned a child (duplicate work + duplicate spend). Only one
        # caller can now flip paused/failed/cancelled -> resumed.
        claimed = self._db().update_chat_task(
            task_id, status=RESUMED, heartbeat_at=time.time(),
            expected_status=rec["status"])
        if claimed is None:
            raise ValueError(
                f"task {task_id} was already resumed or changed state")
        try:
            child = await self.submit(
                rec["project_id"], message,
                attachments=rec.get("attachments") or [],
                voice_mode=rec.get("voice_mode") == "1",
                parent_task_id=task_id,
                resume_attempts=int(ckpt.get("auto_resumed") or 0),
                resume_log=ckpt.get("auto_resume_log"),
                inherited_usage=ckpt.get("usage"),
                chain_started_wall=chain_start,
            )
        except Exception:
            # Compensating write: submit() failed, so hand the parent back to
            # the state the caller found it in. CAS-guarded and explicitly
            # marked as an override because RESUMED is otherwise terminal.
            #
            # Narrow-window guard found in the re-review: submit() writes its
            # row *before* scheduling the child, so an exception raised after
            # that point means a child may already be running. Rolling the
            # parent back then would let a second resume start a duplicate.
            kids = [r for r in self.list(rec["project_id"], limit=20)
                    if str(r.get("parent_task_id") or "") == task_id]
            if kids:
                logger.warning(
                    "chat task %s submit raised after child %s was created; "
                    "keeping the parent RESUMED to avoid a duplicate turn",
                    task_id, kids[0].get("id"))
            else:
                self._db().update_chat_task(
                    task_id, status=rec["status"], heartbeat_at=time.time(),
                    expected_status=RESUMED, allow_status_override=True)
            raise
        await self._emit(TOPIC_RESUMED, child, status=QUEUED,
                         content="正在从上次中断处继续。",
                         parent_task_id=task_id)
        return child

    def schedule_retry(self, task_id: str, *,
                       delay: Optional[float] = None) -> None:
        """Retry a network-interrupted task once, shortly, by itself.

        The turn died in transport, not in reasoning: the checkpoint is intact,
        so waiting a few seconds and picking it back up is the useful answer.
        Bounded by the same attempt chain as a restart, which is why a provider
        that is genuinely down leaves a paused row instead of a retry loop.
        """
        if not auto_resume_enabled():
            return
        task = asyncio.create_task(
            self._retry_later(task_id,
                              NETWORK_RESUME_DELAY_S if delay is None else delay))
        self._retry_tasks.add(task)
        task.add_done_callback(self._retry_tasks.discard)

    async def _retry_later(self, task_id: str, delay: float) -> None:
        try:
            await asyncio.sleep(delay)
            rec = self.get(task_id)
            if rec is None or rec.get("status") != PAUSED:
                return
            ckpt = dict(rec.get("checkpoint") or {})
            if str(ckpt.get("reason") or "") not in AUTO_RETRY_REASONS:
                return  # paused for something else (or resumed by hand)
            if retry_slots_left(ckpt) <= 0:
                logger.info("chat task %s has no retry slot left in the "
                            "current window", task_id)
                return
            project = str(rec.get("project_id") or "")
            if self._project_busy(project):
                logger.info("chat task %s retry skipped: project %s is busy",
                            task_id, project)
                return
            # Count the attempt on the parent *before* the handoff so the child
            # inherits it and a flapping link cannot loop for ever.
            ckpt = _record_auto_attempt(ckpt)
            self._write(task_id, checkpoint=ckpt, error="")
            child = await self.resume(task_id)
            logger.info("chat task %s retried after interruption as %s",
                        task_id, child.get("id"))
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - a retry must not kill the app
            logger.exception("retry of chat task %s failed", task_id)

    def cancel_auto_tasks(self) -> int:
        """Cancel pending retries (app shutdown). Returns how many it stopped."""
        pending = [t for t in self._retry_tasks if not t.done()]
        for task in pending:
            task.cancel()
        self._retry_tasks.clear()
        if self._sweeper is not None and not self._sweeper.done():
            self._sweeper.cancel()
            pending.append(self._sweeper)
        self._sweeper = None
        return len(pending)

    def reconcile(self) -> int:
        """Mark orphaned tasks paused after a process restart.

        ``asyncio.Task`` objects do not survive a restart, so any row still
        marked ``running``/``queued`` is necessarily abandoned. Keeping it
        resumable (instead of deleting it) is the whole point of persisting
        tasks in the first place.

        Every parked id is remembered in ``self._orphans`` so
        ``resume_after_restart()`` can put the work back on the rails once the
        app is actually up.
        """
        db = self._db()
        if db is None:
            return 0
        rows = db.list_chat_tasks_by_status([QUEUED, RUNNING])
        changed = 0
        self._orphans = []
        seen: set = set()
        # D-9: a hard kill leaves an ``enter`` with no ``close`` in the
        # live-call journal. Freeze that call into the checkpoint so the pill
        # can say which model was in flight when the process died. Read-only
        # replay: it is never re-registered as a live call.
        interrupted: Dict[str, Dict[str, Any]] = {}
        for call in live_calls.journal_unclosed():
            tid = str(call.get("task_id") or "")
            if tid and tid not in interrupted:
                interrupted[tid] = call
        for rec in rows:
            ckpt = dict(rec.get("checkpoint") or {})
            ckpt.setdefault("original_message", rec.get("message", ""))
            ckpt["reason"] = "restart"
            ckpt["at"] = time.time()
            ckpt["auto_resumed"] = int(ckpt.get("auto_resumed") or 0)
            if rec["id"] in interrupted:
                ckpt["interrupted_call"] = interrupted[rec["id"]]
            db.update_chat_task(rec["id"], status=PAUSED, checkpoint=ckpt)
            self._orphans.append(rec["id"])
            seen.add(rec["id"])
            changed += 1
        # Tasks parked by an *earlier* boot are candidates too. The pill tells
        # the user "resuming automatically" for them, so the timer has to mean
        # it — otherwise an upgrade would leave yesterday's restart row saying
        # "resuming" for ever. resume_after_restart() is what applies the caps.
        #
        # One exclusion: a paused row that already has a child was handed off
        # long ago (that is how every resume worked before `resumed` existed).
        # Reviving it would redo work a later turn already finished, so it is
        # migrated to the terminal `resumed` state instead — which also clears
        # the phantom "paused" rows older builds left in the pill.
        for rec in db.list_chat_tasks_by_status([PAUSED]):
            if rec["id"] in seen:
                continue
            ckpt = rec.get("checkpoint") or {}
            if str(ckpt.get("reason") or "") != "restart":
                continue
            if self._has_child(rec):
                db.update_chat_task(rec["id"], status=RESUMED)
                continue
            self._orphans.append(rec["id"])
        return changed

    def _project_busy(self, project: str) -> bool:
        """Whether a project already has live work (queued or running).

        Shared by every auto-resumer: a retry that starts a second turn in a
        project already running one doubles the spend and corrupts both
        checkpoints, so "busy" always means "not now".
        """
        if not project:
            return False
        try:
            rows = self.list(project, active_only=True, limit=10)
        except Exception:  # noqa: BLE001 - a lookup must never break a retry
            logger.debug("busy check failed for project %s", project,
                         exc_info=True)
            return False
        return any(r.get("status") in (QUEUED, RUNNING) for r in rows)

    def _has_child(self, rec: Dict[str, Any]) -> bool:
        """Whether a later turn already took this task over."""
        try:
            rows = self.list(str(rec.get("project_id") or ""), limit=100)
        except Exception:  # noqa: BLE001 - a lookup must never block boot
            logger.debug("child lookup failed for %s", rec.get("id"),
                         exc_info=True)
            return False
        return any(r.get("parent_task_id") == rec.get("id") for r in rows)

    async def resume_after_restart(self, *,
                                   delay: Optional[float] = None) -> List[str]:
        """Continue the tasks a restart interrupted — once the app is up.

        Called at the end of startup. Only *restart*-parked rows qualify (a
        user pause or an idle stall is a decision, not an accident), at most
        one per project, and only while the task chain has auto-resumed fewer
        than ``AUTO_RESUME_MAX_ATTEMPTS`` times: a crash loop must not turn
        into an unattended token furnace. Returns the task ids it revived.
        """
        if not auto_resume_enabled():
            logger.info("chat task auto-resume disabled by %s", AUTO_RESUME_ENV)
            return []
        await asyncio.sleep(AUTO_RESUME_DELAY_S if delay is None else delay)
        revived: List[str] = []
        seen_projects: set = set()
        for task_id in list(self._orphans):
            rec = self.get(task_id)
            if rec is None or rec.get("status") != PAUSED:
                continue
            ckpt = rec.get("checkpoint") or {}
            if str(ckpt.get("reason") or "") != "restart":
                continue
            if not str(rec.get("message") or "").strip():
                continue
            if retry_slots_left(ckpt) <= 0:
                logger.info("chat task %s has no resume slot left in the "
                            "current window", task_id)
                continue
            age = time.time() - float(rec.get("updated_at") or 0)
            if age > AUTO_RESUME_MAX_AGE_S:
                continue
            project = str(rec.get("project_id") or "")
            if project in seen_projects:
                continue  # one revival per project per boot
            if self._project_busy(project):
                logger.info("chat task %s not auto-resumed: project %s is "
                            "already busy", task_id, project)
                continue
            ckpt = _record_auto_attempt(ckpt)
            self._write(task_id, checkpoint=ckpt, error="")
            try:
                child = await self.resume(task_id)
            except (KeyError, ValueError) as exc:
                logger.warning("chat task %s auto-resume failed: %s",
                               task_id, exc)
                continue
            if str(child.get("id") or "") == task_id:
                # resume() refused: the chain already hit its total-time
                # deadline, so the parent stays paused — not revived.
                continue
            revived.append(task_id)
            seen_projects.add(project)
            logger.info("chat task %s auto-resumed after restart as %s",
                        task_id, child.get("id"))
        self._orphans = []
        return revived

    # ------------------------------------------------------------ retry sweep
    def start_retry_sweeper(self) -> None:
        """Start the one background loop that re-offers parked retries.

        Idempotent, and safe to call at startup next to
        ``resume_after_restart()``. Without it, a task whose retry budget was
        spent during an outage stays parked forever: the window frees slots
        again half an hour later, but nothing wakes up to spend them — which
        is exactly the "the task stopped and never came back" report.
        """
        if self._sweeper is not None and not self._sweeper.done():
            return
        self._sweeper = asyncio.create_task(self._retry_sweeper_loop())

    async def _retry_sweeper_loop(self) -> None:
        while True:
            try:
                await asyncio.sleep(RETRY_SWEEP_INTERVAL_S)
                await self.sweep_stale_running()
                await self.sweep_parked_retries()
                self._publish_task_gauge()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - the sweep must never die
                logger.exception("retry sweep failed")

    def _publish_task_gauge(self) -> None:
        """Mirror the durable-task state distribution into Prometheus.

        Runs on the sweep tick (every RETRY_SWEEP_INTERVAL_S) — cheap, and it
        means ``kairos_chat_tasks{state}`` is eventually-consistent rather
        than dead.
        """
        try:
            from kairos import metrics as _metrics

            counts: dict = {}
            rows = self._db().list_chat_tasks_by_status(
                list(ACTIVE_STATUSES) + list(TERMINAL_STATUSES), limit=2000)
            for row in rows or []:
                state = str(row.get("status") or "unknown")
                counts[state] = counts.get(state, 0) + 1
            _metrics.set_chat_task_counts(counts)
        except Exception:  # noqa: BLE001 - observability must never break sweeps
            logger.debug("task gauge export failed", exc_info=True)

    async def sweep_stale_running(self) -> List[str]:
        """Retire RUNNING rows whose coroutine no longer exists.

        A turn can end without a terminal write — a cancellation from outside
        the lane, a crash between two writes, or a previous process that died
        mid-turn. The row then says ``running`` for ever: no watchdog (it died
        with the runtime), no retry (the parked-task sweep only looks at
        ``paused``), and the pill spins indefinitely.

        Ownership is the test, not elapsed time alone: a RUNNING row with no
        entry in ``_runtime`` has nobody in this process advancing it. The age
        gate only covers the tiny submit()/dispatch race. Live tasks are left
        strictly alone, including during a long silent model call whose
        heartbeat legitimately stops for minutes.
        """
        db = self._db()
        lister = getattr(db, "list_chat_tasks_by_status", None)
        if lister is None:
            return []
        now = time.time()
        retired: List[str] = []
        for rec in lister([RUNNING]):
            task_id = str(rec.get("id") or "")
            if not task_id or task_id in self._runtime:
                continue
            try:
                age = now - float(rec.get("heartbeat_at")
                                  or rec.get("updated_at") or 0)
            except (TypeError, ValueError):
                age = STALE_RUNNING_S + 1.0
            if age < STALE_RUNNING_S:
                continue
            ckpt = dict(rec.get("checkpoint") or {})
            ckpt["reason"] = "interrupted"
            parked = self._write(task_id, status=PAUSED, checkpoint=ckpt,
                                 heartbeat_at=now)
            if parked is None:  # a concurrent pause/resume/cancel won the CAS
                continue
            try:
                await self._emit(TOPIC_PAUSED, parked, status=PAUSED,
                                 content=self._pause_message(
                                     "interrupted", [],
                                     retry_slots_left(ckpt)),
                                 reason="interrupted",
                                 steps=len(ckpt.get("steps") or []))
            except Exception:  # noqa: BLE001 - the row is already safe
                logger.debug("stale-running pause event failed for %s",
                             task_id, exc_info=True)
            logger.warning("chat task %s had no live runtime; parked as "
                           "interrupted (heartbeat %.0fs old)", task_id, age)
            retired.append(task_id)
        return retired

    async def sweep_parked_retries(self) -> List[str]:
        """Retry parked tasks whose windowed budget has freed up again.

        Only transport-shaped parks qualify (``network`` / ``timeout``): those
        are the ones the checkpoint says can succeed later. Everything else
        (idle, user pause, cancelled) is a decision, not an accident. Returns
        the ids it handed off.
        """
        revived: List[str] = []
        if not auto_resume_enabled():
            return revived
        db = self._db()
        lister = getattr(db, "list_chat_tasks_by_status", None)
        if lister is None:
            return revived
        now = time.time()
        seen_projects: set = set()
        for rec in lister([PAUSED]):
            try:
                ckpt = dict(rec.get("checkpoint") or {})
                if str(ckpt.get("reason") or "") not in ("network", "timeout"):
                    continue
                if now - float(rec.get("created_at") or 0) > SWEEP_MAX_AGE_S:
                    continue
                if retry_slots_left(ckpt) <= 0:
                    continue
                project = str(rec.get("project_id") or "")
                if project in seen_projects or self._project_busy(project):
                    continue
                ckpt = _record_auto_attempt(ckpt)
                self._write(rec["id"], checkpoint=ckpt, error="",
                            heartbeat_at=now)
                child = await self.resume(rec["id"])
            except (KeyError, ValueError) as exc:
                # Another resumer won the CAS, or the row moved on: benign.
                logger.debug("sweep skipped task %s: %s", rec.get("id"), exc)
                continue
            except Exception:  # noqa: BLE001 - one bad row must not stop the scan
                logger.exception("sweep could not resume task %s",
                                 rec.get("id"))
                continue
            logger.info("sweep resumed parked chat task %s as %s",
                        rec["id"], child.get("id"))
            revived.append(rec["id"])
            seen_projects.add(project)
        return revived

    # ------------------------------------------------------------- internals
    async def _dispatch_bus_event(self, msg: Any) -> None:
        """Single service-level listener: route an event to its owner only.

        Async so the bus never runs task bookkeeping on the event-loop thread
        through a blocking sync call. Events without a task id are legacy
        global broadcasts — deliberately ignored here instead of being written
        into *every* task's step list (the D-1 contamination bug).
        """
        meta = getattr(msg, "metadata", None) or {}
        tid = meta.get("task_id")
        if isinstance(tid, str) and tid and tid in self._runtime:
            self._on_bus_event(tid, msg)

    def _ensure_dispatch_listener(self, bus: Any) -> None:
        """Attach the one dispatcher listener, rebinding if the bus changed."""
        if self._dispatch_token is not None and self._dispatch_bus is bus:
            return
        if self._dispatch_token is not None and self._dispatch_bus is not None:
            try:
                self._dispatch_bus.remove_listener(self._dispatch_token)
            except Exception:  # noqa: BLE001 - stale bus, nothing to clean up
                logger.debug("stale task-lane bus listener removal failed",
                             exc_info=True)
        self._dispatch_bus = bus
        self._dispatch_token = bus.add_listener(self._dispatch_bus_event)

    def _on_bus_event(self, task_id: str, msg: Any) -> None:
        """Record progress for exactly one task."""
        rt = self._runtime.get(task_id)
        if rt is None:
            return
        topic = getattr(msg, "topic", "") or ""
        if topic.startswith(TOPIC_PREFIX):
            return  # our own events are not progress
        meta = getattr(msg, "metadata", None) or {}
        # D-1: never let another task's event touch this task's clock or steps.
        if meta.get("task_id") != task_id:
            return
        rt.last_activity_at = time.monotonic()
        content = str(getattr(msg, "content", "") or "")
        if topic == "tool.call":
            tool = content.split("(", 1)[0].replace("Calling ", "").strip()
            rt.last_tool = tool or "tool"
            if len(rt.steps) < MAX_CHECKPOINT_STEPS * 3:
                rt.steps.append({"tool": rt.last_tool, "at": time.time(),
                                 "ok": None})
            rt.steps_dirty = True
        elif topic == "tool.result":
            if rt.steps:
                # ``success`` is the tool's own verdict; the old text sniff
                # ("does it start with 'error'?") marked a real failure as a
                # completed step -- "terminal: No command provided" is not an
                # error-prefixed line, so four empty calls read as "已完成 4
                # 步" and the resume prompt then told the model not to repeat
                # work it had never done.
                ok = meta.get("success")
                if ok is None:
                    ok = not content.lower().startswith("error")
                rt.steps[-1]["ok"] = bool(ok)
                rt.steps[-1]["result"] = content[:120]
            rt.steps_dirty = True
        if topic not in PROGRESS_TOPICS:
            return
        # A sync bus listener must not fire off untracked asyncio tasks —
        # the watchdog owns the (throttled) progress publish instead. This
        # also keeps a tool-heavy turn from writing one SQLite row per event.
        rt.progress_at = time.monotonic()

    async def _emit_progress(self, rec: Dict[str, Any],
                             progress: Dict[str, Any], last_tool: str) -> None:
        live = progress.get("live") or []
        note = ""
        if live:
            row = live[0]
            model = row.get("model") or row.get("provider") or "模型"
            note = f" · 等待 {model} 响应 {_short_duration(row.get('phase_s') or 0)}"
        usage = progress.get("usage") or {}
        await self._emit(
            TOPIC_PROGRESS, rec, status=RUNNING,
            content=f"已完成 {progress['steps']} 步"
                    + (f" · 最近：{last_tool}" if last_tool else "")
                    + note + _usage_suffix(usage),
            steps=progress["steps"], elapsed_s=progress["elapsed_s"],
            last_tool=last_tool,
            usage=dict(usage),
            # Empty list rather than None: the client distinguishes "no call
            # in flight" (clears the line) from "field missing" (older server).
            live=list(live),
        )

    async def _watchdog(self, task_id: str) -> None:
        """Retire a task only when it stops making *real* progress."""
        idle_s = idle_timeout_s()
        deadline_s = chain_deadline_s()
        try:
            while True:
                await asyncio.sleep(WATCHDOG_TICK_S)
                rt = self._runtime.get(task_id)
                if rt is None:
                    return
                # P0-1: fold this task's new ledger entries into the running
                # total, then enforce the per-task cap. This is the
                # provider-agnostic backstop; litellm's input callback is the
                # precise "before each call" guard for litellm providers.
                rt.collect_usage(task_id)
                spend_decision = _cost.check_task_budget(
                    task_id, since=rt.started_wall,
                    cap_usd=rt.cost_cap_usd)
                if spend_decision.exceeded:
                    logger.warning(
                        "chat task %s hit its cost cap ($%.4f / $%.4f)",
                        task_id, spend_decision.spend_usd,
                        spend_decision.cap_usd)
                    await self._fail_budget(task_id, rt, spend_decision)
                    return
                # Chain deadline, same tick as the cost check: the whole
                # resume chain (wall clock from its first row) has spent its
                # total budget. Wall time, not monotonic — the chain start
                # survives a restart in the checkpoint.
                if deadline_s > 0 and time.time() - rt.chain_started_wall \
                        > deadline_s:
                    logger.warning(
                        "chat task %s exceeded its chain deadline (%.0fs); "
                        "checkpointing without an automatic retry",
                        task_id, deadline_s)
                    try:
                        await self._fail_chain_deadline(task_id, rt)
                    except Exception:  # noqa: BLE001
                        logger.exception("chain-deadline pause failed for %s",
                                         task_id)
                    return
                # Publish the moment the task starts waiting on a model call —
                # not just when a tool finished. This is the difference between
                # "第 31 步" and "第 31 步 · 正在等 step-5-preview 的首个响应".
                # D-2: only this task's in-flight calls. The global list used
                # to be shared by every watchdog, so two concurrent tasks
                # displayed (and paused on) each other's calls.
                live_for_task = live_calls.task_lane_snapshot(task_id)
                live_now = live_for_task[:1]
                if live_now:
                    key = f"{live_now[0]['id']}:{live_now[0]['phase']}"
                else:
                    key = ""
                if key != rt.live_key:
                    rt.live_key = key
                    rt.steps_dirty = True
                # Throttled progress publish. The listener only flips a dirty
                # flag; doing the I/O here means no fire-and-forget task can
                # outlive the turn (and no unhandled-exception warning).
                if rt.steps_dirty:
                    rt.steps_dirty = False
                    rec = self.get(task_id)
                    if rec is not None and rec["status"] == RUNNING:
                        progress = {
                            "steps": completed_step_count(rt.steps),
                            "last_tool": rt.last_tool,
                            "elapsed_s": round(
                                time.monotonic() - rt.started, 1),
                            # The call the process is waiting on right now, if
                            # any. Trimmed to one row: the UI shows one line,
                            # and a list would just be a second thing to read.
                            "live": live_calls.task_lane_snapshot(task_id)[:1],
                            "usage": dict(rt.usage),
                        }
                        # The checkpoint goes to disk here too — not only on
                        # pause — so a restart can still hand the model its
                        # real step list. Throttled by this same tick, so it
                        # costs one row write per few seconds of tool work.
                        self._write(task_id, progress=progress,
                                    checkpoint=rt.live_checkpoint(
                                        rec.get("message") or ""),
                                    heartbeat_at=time.time())
                        await self._emit_progress(rec, progress, rt.last_tool)
                # A call that never returns emits no bus event at all, so the
                # idle clock is the only thing that would ever move — and it
                # runs for the whole budget (11 min at 600s). Say what is
                # actually happening instead: "the model went silent" is a
                # transport problem, it is retryable, and it is worth naming
                # two minutes in rather than eleven.
                # Finding #4: a call with no first token yet is *not* a silent
                # stream. Judging it by the 150s stream-stall threshold kills
                # long prefill / long reasoning while the model is working.
                # Those phases now get the whole per-call budget (600s); only
                # an already-started stream is timed by its silence.
                stalled = live_calls.abandoned_stale(
                    model_silence_guard_s(), task_id=task_id,
                    first_token_budget_s=_complete_budget_s())
                complete_stalled = live_calls.complete_stale(
                    _complete_budget_s(), task_id=task_id)
                row = stalled if stalled is not None else complete_stalled
                if row is not None:
                    waited_kind = {
                        "no_first_token": "首包前静默（总预算耗尽）",
                        "stream_silence": "流式输出中断",
                    }.get(str(row.get("stall_kind") or ""), "等待整段返回")
                    logger.warning(
                        "chat task %s: model call silent for %.0fs "
                        "(%s/%s, phase=%s, %s); pausing to retry",
                        task_id, row["silent_s"], row["provider"],
                        row["model"], row["phase"], waited_kind)
                    try:
                        await self.pause(task_id, reason="network")
                        self.schedule_retry(task_id)
                    except Exception:  # noqa: BLE001
                        logger.exception("stall pause failed for %s", task_id)
                    return
                if idle_s > 0 and time.monotonic() - rt.progress_at >= idle_s:
                    logger.warning("chat task %s idle for %.0fs; checkpointing "
                                   "and scheduling auto-resume", task_id, idle_s)
                    try:
                        await self.pause(task_id, reason="idle")
                        # An idle turn is usually healthy work that went quiet,
                        # not a decision the user has to make. Pick it back up
                        # on the same windowed retry budget as a dropped socket,
                        # so the task does not park mid-way waiting for a click.
                        self.schedule_retry(task_id, delay=IDLE_RESUME_DELAY_S)
                    except Exception:  # noqa: BLE001
                        logger.exception("idle pause failed for %s", task_id)
                    return
        except asyncio.CancelledError:
            # The turn ended (or the task was retired) — the watchdog is
            # cancelled with it. Log the retirement so the teardown path is
            # traceable instead of a silent swallow (see the except-guard).
            logger.debug("chat task %s watchdog cancelled", task_id)
            return

    async def _run(self, task_id: str) -> None:
        """Execute one turn, publish its terminal event, always clean up."""
        rec = self.get(task_id)
        if rec is None or rec["status"] != QUEUED:
            return
        rt = self._runtime.get(task_id)
        if rt is None:
            return
        bus = self._bus
        lane_token = TASK_LANE.set(task_id)
        # One trace id per durable task: LLM spans, cost entries and the
        # audit trail can all be joined on it afterwards.
        from kairos.request_context import trace_scope

        _trace_cm = trace_scope(f"task-{task_id}")
        _trace_cm.__enter__()
        try:
            # Setup lives INSIDE the try: a pause/cancel that lands between
            # submit() and the first await must still be caught (and must
            # still release the watchdog in the finally below).
            self._ensure_dispatch_listener(bus)
            rt.watchdog = asyncio.create_task(self._watchdog(task_id))
            rec = self._write(task_id, status=RUNNING,
                              heartbeat_at=time.time()) or rec
            await self._emit(TOPIC_STARTED, rec, status=RUNNING,
                             content="任务已开始。")
            from api.routes.projects import ChatRequest, _chat_turn_impl
            req = ChatRequest(
                message=rec["message"],
                attachments=list(rec.get("attachments") or []),
                voice_mode=rec.get("voice_mode") == "1",
            )
            result = await _chat_turn_impl(rec["project_id"], req)
            reply = str((result or {}).get("reply") or "")
            artifacts = (result or {}).get("artifacts") or []
            fresh = self.get(task_id)
            # A spent turn budget or an empty reply is NOT a delivery (see
            # kairos.turn_outcome). Writing those as succeeded is how a task
            # came to "finish by itself" with the work still open, so they get
            # their own stop state instead — unless a pause/cancel/resume
            # already decided the terminal status in the meantime.
            outcome = str((result or {}).get("outcome") or OUTCOME_OK)
            if outcome != OUTCOME_OK:
                if not (fresh and fresh["status"]
                        in (PAUSED, CANCELLED, RESUMED)):
                    await self._finish_undelivered(task_id, rec, rt,
                                                   outcome, reply)
                return
            # A pause/cancel already decided the terminal status; do not
            # overwrite it just because the coroutine finished in that window.
            # Finding #7: RESUMED belongs here too. A resume() that claimed the
            # handoff while this coroutine was finishing must not have its
            # terminal state overwritten by the dying parent turn.
            if fresh and fresh["status"] not in (PAUSED, CANCELLED, RESUMED):
                # D-7: pin the turn's deliverables into the checkpoint — the
                # explicit completion criterion a later resume() checks
                # before it dares to start another turn.
                ckpt = dict(fresh.get("checkpoint") or {})
                deliverables = harvest_deliverables(
                    result, self._project_root(rec["project_id"]))
                if deliverables:
                    ckpt["deliverables"] = deliverables
                rec = self._write(task_id, status=SUCCEEDED, result=reply,
                                  checkpoint=ckpt, heartbeat_at=time.time()) or rec
                await self._emit(TOPIC_SUCCEEDED, rec, status=SUCCEEDED,
                                 content="任务完成。", reply=reply,
                                 artifacts=artifacts,
                                 deliverables=list(deliverables))
        except asyncio.CancelledError:
            # pause()/cancel()/resume() persist their terminal state *before*
            # cancelling this task, so a row already in PAUSED/CANCELLED/
            # RESUMED means somebody decided and we must not overwrite it.
            # A cancellation from anywhere else (supervisor, shutdown, a
            # dying event loop) used to leave the row at RUNNING forever: no
            # coroutine, no watchdog, and no sweeper looked at RUNNING. Park
            # it here with its checkpoint intact so "继续" still works.
            fresh = self.get(task_id)
            if fresh is not None and fresh["status"] in (QUEUED, RUNNING):
                ckpt = rt.checkpoint("interrupted", fresh.get("message") or "")
                parked = self._write(task_id, status=PAUSED,
                                     checkpoint=ckpt, heartbeat_at=time.time())
                if parked is not None:
                    logger.warning(
                        "chat task %s was cancelled without a terminal "
                        "state; checkpointed as paused", task_id)
                    try:
                        # shield: the outer task is already cancelling, but
                        # the row is safe and the pill deserves the event.
                        await asyncio.shield(self._emit(
                            TOPIC_PAUSED, parked, status=PAUSED,
                            content=self._pause_message(
                                "interrupted", [], retry_slots_left(ckpt)),
                            reason="interrupted",
                            steps=len(ckpt.get("steps") or [])))
                    except asyncio.CancelledError:
                        logger.debug(
                            "chat task %s pause event lost to cancellation; "
                            "the paused row is already durable", task_id)
            else:
                logger.info("chat task %s cancelled/paused", task_id)
            raise
        except Exception as exc:  # noqa: BLE001 - a turn failure is a task state
            fresh = self.get(task_id)
            if fresh and fresh["status"] in (PAUSED, CANCELLED, RESUMED):
                return  # already decided by pause()/cancel()/resume()
            # Finding #8: keep the provider's *real* verdict. The old code
            # collapsed auth / bad_request / dead_endpoint / budget / unknown
            # into "unknown" and never persisted a kind on the failed path, so
            # neither the checkpoint nor the pill could say "you need to fix
            # your key" versus "the provider dropped the socket".
            kind = classify_failure(exc)
            retryable = kind in RETRYABLE_KINDS
            ckpt = rt.checkpoint("network" if retryable else "failed",
                                 rec["message"])
            ckpt["failure_kind"] = kind
            ckpt["failure_action"] = failure_action(kind)
            if retryable:
                # Transport broke (or the provider was briefly overloaded):
                # keep the work and its checkpoint, retry once shortly. Note
                # this stays `paused` even with auto-resume switched off — the
                # switch decides whether a timer fires, not whether an
                # interrupted task is still the user's to continue.
                logger.warning("chat task %s interrupted by %s; pausing for "
                               "a retry", task_id, kind)
                cause = {
                    "timeout": "模型长时间没有响应",
                    "rate_limit": "服务商限流",
                    "server": "服务商暂时不可用",
                }.get(kind, "网络中断")
                rec = self._write(task_id, status=PAUSED, error=str(exc)[:500],
                                  checkpoint=ckpt,
                                  heartbeat_at=time.time()) or rec
                retry_left = retry_slots_left(ckpt)
                tail = (f"稍后自动重试（还可重试 {retry_left} 次）。"
                        if retry_left > 0 else "可点击继续。")
                await self._emit(
                    TOPIC_PAUSED, rec, status=PAUSED,
                    content=f"任务因{cause}已暂停，{tail}",
                    reason="network", steps=len(ckpt.get("steps") or []),
                    error=str(exc)[:200], failure_kind=kind,
                    failure_action=failure_action(kind),
                    retry_left=retry_left)
                self.schedule_retry(task_id)
            else:
                logger.exception("chat task %s failed (%s)", task_id, kind)
                rec = self._write(task_id, status=FAILED, error=str(exc)[:500],
                                  checkpoint=ckpt,
                                  heartbeat_at=time.time()) or rec
                await self._emit(TOPIC_FAILED, rec, status=FAILED,
                                 content=f"任务失败：{str(exc)[:200]}",
                                 error=str(exc)[:500], failure_kind=kind,
                                 failure_action=failure_action(kind))
        finally:
            TASK_LANE.reset(lane_token)
            _trace_cm.__exit__(None, None, None)
            # The dispatcher listener is service-level and intentionally
            # outlives this task; it ignores ids no longer in _runtime.
            if rt.watchdog is not None and not rt.watchdog.done():
                rt.watchdog.cancel()
            self._runtime.pop(task_id, None)
            _cost.clear_task_baseline(task_id)  # P0-1: no unbounded registry

    async def _fail_budget(self, task_id: str, rt: Any,
                           decision: "_cost.BudgetDecision") -> None:
        """Terminal-fail a task that crossed its cost cap (P0-1).

        Writes a resumable checkpoint with ``reason=budget_exceeded`` and a
        readable explanation, cancels the in-flight turn, and publishes a
        FAILED event. A terminal row is never overwritten by the dying turn.
        """
        rec = self.get(task_id)
        if rec is None or rec["status"] in TERMINAL_STATUSES \
                or rec["status"] in (PAUSED, CANCELLED, RESUMED):
            return
        ckpt = rt.checkpoint("budget_exceeded", rec["message"])
        ckpt["failure_kind"] = "budget_exceeded"
        ckpt["failure_action"] = "manual"
        err = _cost.BudgetExceeded(
            task_id, decision.spend_usd, decision.cap_usd,
            estimated_next_usd=decision.estimated_next_usd).resume_message()
        rec = self._write(task_id, status=FAILED, error=err[:500],
                          checkpoint=ckpt, heartbeat_at=time.time()) or rec
        await self._emit(TOPIC_FAILED, rec, status=FAILED,
                         content=err, error=err[:500],
                         failure_kind="budget_exceeded",
                         failure_action="manual")
        if rt.task is not None and not rt.task.done():
            rt.task.cancel()

    async def _fail_chain_deadline(self, task_id: str, rt: Any) -> None:
        """Pause a task whose whole chain exceeded its total-time deadline.

        Same shape as the ``OUTCOME_TIMEOUT`` branch of
        ``_finish_undelivered`` — PAUSED with a resumable checkpoint, a
        failure kind/action for the pill, and a PAUSED event — except no
        automatic retry is scheduled: a retry would re-enter the same
        expired chain and pause again immediately, and ``resume()`` refuses
        an expired chain the same way. The work is not lost; the user starts
        a fresh task instead.
        """
        rec = self.get(task_id)
        if rec is None or rec["status"] in TERMINAL_STATUSES \
                or rec["status"] in (PAUSED, CANCELLED, RESUMED):
            return
        kind = _chain_deadline_failure_kind()
        ckpt = rt.checkpoint("chain_deadline", rec["message"])
        ckpt["failure_kind"] = kind
        ckpt["failure_action"] = failure_action(kind)
        steps = len(ckpt.get("steps") or [])
        err = _chain_deadline_message()
        rec = self._write(task_id, status=PAUSED, error=err[:500],
                          checkpoint=ckpt, heartbeat_at=time.time()) or rec
        await self._emit(TOPIC_PAUSED, rec, status=PAUSED,
                         content=err, error=err[:500],
                         reason="chain_deadline", steps=steps,
                         failure_kind=kind, failure_action=failure_action(kind),
                         retry_left=0)
        if rt.task is not None and not rt.task.done():
            rt.task.cancel()

    async def _finish_undelivered(self, task_id: str, rec: Dict[str, Any],
                                  rt: Any, outcome: str, reply: str) -> None:
        """Record a turn that ended without an answer as a stop, not a success.

        ``timeout`` parks the task for a slower, windowed retry — the work and
        its checkpoint survive, and the pause text says how many attempts are
        actually left. ``empty_reply`` fails it with a manual-action label:
        the model answered nothing, which is a configuration problem (a
        reasoning model that emitted only its reasoning channel, a truncated
        generation), and immediately re-running the same call would only
        repeat it.
        """
        kind = outcome
        ckpt = rt.checkpoint(kind, rec["message"])
        ckpt["failure_kind"] = kind
        ckpt["failure_action"] = failure_action(kind)
        steps = len(ckpt.get("steps") or [])
        if kind == OUTCOME_TIMEOUT:
            logger.warning("chat task %s spent its turn budget; pausing for "
                           "a retry", task_id)
            rec = self._write(task_id, status=PAUSED, error=reply[:500],
                              checkpoint=ckpt, heartbeat_at=time.time()) or rec
            retry_left = retry_slots_left(ckpt)
            tail = (f"稍后自动重试（还可重试 {retry_left} 次）。"
                    if retry_left > 0 else "可点击继续。")
            await self._emit(
                TOPIC_PAUSED, rec, status=PAUSED,
                content=(f"任务因模型响应超时已暂停（整轮预算已用尽），{tail}"),
                reason=kind, steps=steps, error=reply[:200],
                failure_kind=kind, failure_action=failure_action(kind),
                retry_left=retry_left)
            self.schedule_retry(task_id, delay=TIMEOUT_RESUME_DELAY_S)
        else:
            logger.warning("chat task %s ended with an empty model reply",
                           task_id)
            rec = self._write(task_id, status=FAILED, error=reply[:500],
                              checkpoint=ckpt, heartbeat_at=time.time()) or rec
            await self._emit(
                TOPIC_FAILED, rec, status=FAILED,
                content=("任务已停止：模型没有返回任何内容。请检查设置里的模型"
                         "配置（部分推理模型只输出思考过程、不输出正文），修正后"
                         "可点「继续」重试。"),
                error=reply[:500], failure_kind=kind,
                failure_action=failure_action(kind))

    def is_active(self, task_id: str) -> bool:
        return task_id in self._runtime

_SERVICE: Optional[ChatTaskService] = None


def get_service() -> ChatTaskService:
    global _SERVICE
    if _SERVICE is None:
        _SERVICE = ChatTaskService()
    return _SERVICE


def set_service(service: Optional[ChatTaskService]) -> None:
    """Install (or reset, in tests) the process-wide service."""
    global _SERVICE
    _SERVICE = service
