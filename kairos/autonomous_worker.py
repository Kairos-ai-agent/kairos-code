"""Autonomous worker - R38.6.4.

Consumes jobs from the LongRunningRegistry and runs them
with the configured budget. The worker is a background asyncio.Task
started during lifespan, polling the registry for queued jobs and
executing them. Each job runs in a fresh Coder run against
the project, with a turn/token/time budget and an optional quality
gate (shell command to run for "done" verification).

long-running-harness equivalent: ``long-running-harness --autonomous --autonomous-gate
"npm test" --autonomous-max-turns 20``.

Why process-local (not daemon): the long-running registry is
in-memory so the worker has to be in the same process. Scaling
to multi-worker needs the daemon (out of scope here). For
single-process dev this gives us the autonomous loop in 200 lines.
"""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, Dict, Optional

from kairos.platform_flags import hidden_kwargs

logger = logging.getLogger(__name__)

# Per-Coder lock so two concurrent jobs on the same project cannot race on
# the temporary MAX_TOOL_TURNS override (P0-4.2).
_CODER_CAP_LOCKS: Dict[int, asyncio.Lock] = {}


def _coder_cap_lock(coder: Any) -> asyncio.Lock:
    key = id(coder)
    lock = _CODER_CAP_LOCKS.get(key)
    if lock is None:
        lock = asyncio.Lock()
        _CODER_CAP_LOCKS[key] = lock
    return lock


class AutonomousWorker:
    """Background worker that runs ``/autonomous`` jobs end-to-end."""

    def __init__(self, orchestrator=None, long_running_registry=None):
        self._orch = orchestrator
        self._registry = long_running_registry
        self._task: Optional[asyncio.Task] = None
        self._stop = asyncio.Event()
        self._running_jobs: Dict[str, asyncio.Task] = {}

    def attach(self, orchestrator, registry):
        self._orch = orchestrator
        self._registry = registry

    async def start(self) -> None:
        if self._task is not None:
            return
        self._stop.clear()
        self._task = asyncio.create_task(self._loop(),
                                          name="autonomous-worker")
        logger.info("Autonomous worker started (R38.6 \u00a734)")

    async def stop(self) -> None:
        self._stop.set()
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):
                pass
            self._task = None
        for t in self._running_jobs.values():
            t.cancel()
        self._running_jobs.clear()
        logger.info("Autonomous worker stopped")

    async def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                if self._registry is not None:
                    for jid, rec in list(self._registry._autonomous.items()):
                        if rec.get("status") != "running":
                            continue
                        if jid in self._running_jobs:
                            continue
                        task = asyncio.create_task(
                            self._run_one(jid, rec),
                            name=f"autonomous-{jid}",
                        )
                        self._running_jobs[jid] = task
            except Exception as exc:
                logger.debug("autonomous worker loop error: %s", exc)
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=2.0)
            except asyncio.TimeoutError:
                pass

    async def _run_one(self, job_id: str, rec: Dict[str, Any]) -> None:
        project_id = rec.get("project_id", "")
        requirement = None
        try:
            requirement = await self._fetch_requirement(job_id)
        except Exception as exc:
            logger.warning("autonomous worker: requirement fetch failed for "
                           "job %s: %s", job_id, exc)
            requirement = None
        if not requirement:
            self._registry.update_autonomous(
                job_id, status="failed",
                error="could not fetch requirement from bus")
            return
        max_turns = rec.get("max_turns", 20)
        time_budget_s = rec.get("time_budget_s", 1800)
        gate = rec.get("gate", "")
        started = time.time()
        try:
            result = await asyncio.wait_for(
                self._run_agent(project_id, requirement, max_turns,
                                  job_id, time_budget_s),
                timeout=time_budget_s,
            )
        except asyncio.TimeoutError:
            result = "timed out"
            status = "timeout"
        except Exception as exc:
            result = f"{type(exc).__name__}: {exc}"
            status = "failed"
        else:
            status = "completed"
        gate_passed = True
        if gate and status == "completed":
            gate_passed = await self._run_gate(project_id, gate)
        self._registry.update_autonomous(
            job_id, status=status, gate_passed=gate_passed,
            result_summary=str(result)[:500],
            finished_at=time.time(),
            wall_seconds=time.time() - started,
        )
        self._running_jobs.pop(job_id, None)

    async def _fetch_requirement(self, job_id: str) -> Optional[str]:
        if self._orch is None or self._orch.message_bus is None:
            return None
        try:
            history = await self._orch.message_bus.recent(limit=200)
        except Exception as exc:
            logger.warning("autonomous worker: message_bus.recent() failed: %s",
                           exc)
            return None
        for msg in history:
            # ``recent()`` yields ``Message`` dataclass instances, NOT dicts:
            # ``msg.get(...)`` / ``msg[...]`` used to raise AttributeError here,
            # which the caller swallowed, so every autonomous job died with
            # "could not fetch requirement from bus". Read attributes; also
            # accept a plain dict so an alternate/legacy bus can't reintroduce
            # the same silent failure.
            if isinstance(msg, dict):
                topic = msg.get("topic")
                meta = msg.get("metadata") or {}
                content = msg.get("content")
            else:
                topic = getattr(msg, "topic", None)
                meta = getattr(msg, "metadata", None) or {}
                content = getattr(msg, "content", None)
            if topic == "autonomous.submitted" and meta.get("job_id") == job_id:
                return content or ""
        logger.debug("autonomous worker: no autonomous.submitted message for "
                     "job %s in last 200 bus messages", job_id)
        return None

    async def _run_agent(self, project_id, requirement, max_turns,
                          job_id, time_budget_s):
        """Run one job with a REAL max_turns cap (P0-4.2).

        ``max_turns`` used to be accounting-only: it was written to the
        registry after ``coder.run`` while the Coder used ``MAX_TOOL_TURNS``
        (200). We now (a) bound the Coder's tool loop by temporarily lowering
        its instance-level ``MAX_TOOL_TURNS``, and (b) supervise with a watcher
        that stops a Coder which ignores that attribute. Both are restored /
        cancelled in ``finally`` so no later task inherits the smaller cap.
        ``instruction=`` was silently dropped by ``AgentTask`` (P2-5) — removed.
        """
        if self._orch is None:
            return "orchestrator not attached"
        project = self._orch.get_project(project_id)
        if project is None or project.coder is None:
            return "project / coder not available"
        coder = project.coder
        try:
            cap = max(1, int(max_turns or 20))
        except (TypeError, ValueError):
            cap = 20
        from kairos.agents.base import AgentTask
        task = AgentTask(
            id="auto-" + job_id,
            title="Autonomous task",
            description=requirement,
            context={"project_id": project_id, "autonomous": True,
                     "job_id": job_id, "max_turns": cap},
        )

        lock = _coder_cap_lock(coder)
        async with lock:
            had_own = "MAX_TOOL_TURNS" in getattr(coder, "__dict__", {})
            original = getattr(coder, "MAX_TOOL_TURNS", None)
            effective = int(original or 8) if original is not None else 8
            coder.MAX_TOOL_TURNS = min(effective, cap)
            run_task = asyncio.create_task(coder.run(task))
            supervisor = asyncio.create_task(
                self._watch_turn_cap(coder, run_task, cap, job_id))
            try:
                result = await run_task
            except asyncio.CancelledError:
                # The supervisor stopped a Coder that ignored MAX_TOOL_TURNS.
                return (f"autonomous job {job_id} stopped at "
                        f"max_turns={cap} (turn cap reached); "
                        "work completed so far is preserved.")
            except Exception as exc:
                return f"coder.run failed: {exc}"
            finally:
                supervisor.cancel()
                try:
                    await supervisor
                except (asyncio.CancelledError, Exception) as exc:
                    logger.debug("turn-cap supervisor ended for job %s: %s",
                                 job_id, exc)
                if not run_task.done():
                    run_task.cancel()
                if had_own:
                    coder.MAX_TOOL_TURNS = original
                else:
                    try:
                        del coder.MAX_TOOL_TURNS
                    except AttributeError as exc:
                        logger.debug("coder cap attribute already gone: %s", exc)
        turns = getattr(coder, "current_turn", 0)
        self._registry.update_autonomous(job_id, turns_used=int(turns))
        summary = getattr(result, "text", str(result))
        if int(turns or 0) >= cap:
            summary = f"{summary} [max_turns={cap} reached]"
        return summary

    async def _watch_turn_cap(self, coder, run_task, cap: int,
                              job_id: str) -> None:
        """Stop a Coder that started a turn BEYOND its advertised cap.

        ``MAX_TOOL_TURNS`` bounds well-behaved agents; this is the independent
        backstop for a custom/overridden Coder. We wait until turn ``cap + 1``
        begins so the capped Coder can still emit its terminal summary on the
        last allowed turn.
        """
        while not run_task.done():
            await asyncio.sleep(0.05)
            try:
                turns = int(getattr(coder, "current_turn", 0) or 0)
            except (TypeError, ValueError):
                continue
            if turns > cap:
                logger.warning(
                    "autonomous job %s exceeded max_turns=%d (turn=%d); "
                    "stopping the run", job_id, cap, turns)
                run_task.cancel()
                return

    async def _run_gate(self, project_id: str, gate: str) -> bool:
        if self._orch is None:
            return False
        project = self._orch.get_project(project_id)
        if project is None:
            return False
        work_dir = getattr(project, "work_dir", None) or "."
        try:
            proc = await asyncio.create_subprocess_shell(
                gate, cwd=work_dir,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                **hidden_kwargs(),
            )
            try:
                await asyncio.wait_for(proc.wait(), timeout=300)
            except asyncio.TimeoutError:
                proc.kill()
                return False
            return proc.returncode == 0
        except Exception as exc:
            logger.warning("gate %r failed: %s", gate, exc)
            return False


_WORKER: Optional[AutonomousWorker] = None


def get_worker() -> AutonomousWorker:
    global _WORKER
    if _WORKER is None:
        _WORKER = AutonomousWorker()
    return _WORKER


def set_worker(w: AutonomousWorker) -> None:
    global _WORKER
    _WORKER = w
