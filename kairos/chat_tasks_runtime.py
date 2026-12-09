"""In-process runtime bookkeeping for one running chat task.

Split (item 7, step 2): ``_Runtime`` moved here verbatim from
``kairos/chat_tasks.py``. It depends only on the helpers module (for
``MAX_CHECKPOINT_STEPS``) and on ``kairos.cost``; it never imports the
service, so the service can own the ``_runtime`` dict without a cycle.
The ``chain_started_wall`` field (item 5) is part of the dataclass and is
persisted by both checkpoint builders below.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from kairos import cost as _cost

from kairos.chat_tasks_helpers import MAX_CHECKPOINT_STEPS

logger = logging.getLogger(__name__)

@dataclass
class _Runtime:
    """In-process bookkeeping for one running task (never persisted raw)."""
    started: float = field(default_factory=time.monotonic)
    progress_at: float = field(default_factory=time.monotonic)
    last_activity_at: float = field(default_factory=time.monotonic)
    last_emit_at: float = 0.0
    steps_dirty: bool = False
    steps: List[Dict[str, Any]] = field(default_factory=list)
    last_tool: str = ""
    paused_by: str = ""
    #: Signature of the last in-flight model call published in a progress
    #: event. A task waiting on a silent provider emits no tool events, so
    #: without this the UI would show "第 31 步" for eleven minutes with no
    #: hint that the wait is upstream. Publishing once per (call, phase) is
    #: enough — the client counts seconds from there.
    live_key: str = ""
    # Carried across `resume()` so a restart chain cannot auto-resume forever.
    auto_resumed: int = 0
    #: The same accounting as timestamps inside the retry window, so an
    #: outage one afternoon does not spend the chain's budget for ever (see
    #: AUTO_RESUME_WINDOW_S). Carried across resume() so a long chain shares
    #: one window; re-emitted by the checkpoint builders below because they
    #: rebuild the dict wholesale and would otherwise drop it.
    auto_resume_log: List[float] = field(default_factory=list)
    #: Cumulative LLM usage for this task chain. P0-1 REPLACES the 2026-11-12
    #: "accounting only" decision: these numbers now drive a real per-task cap
    #: (checked before each call via the litellm input callback and each
    #: watchdog tick), and are carried across resumes as the chain's baseline.
    #: ``token_estimated`` is True whenever the token figure came from the
    #: weighted estimator (P1-10) rather than real provider usage.
    usage: Dict[str, Any] = field(default_factory=lambda: {
        "cost_usd": 0.0, "tokens": 0, "calls": 0,
        "token_estimated": False})
    usage_seen: set = field(default_factory=set)
    #: Per-task cost cap carried in checkpoint metadata (None = env default).
    cost_cap_usd: Optional[float] = None
    started_wall: float = field(default_factory=time.time)
    #: Wall-clock start of the whole task *chain* (see ``chain_deadline_s``).
    #: Set at submit() and inherited across resume() so a hop cannot reset
    #: the clock; persisted in the checkpoint because ``time.monotonic()``
    #: restarts at zero after a process restart and cannot be carried over.
    chain_started_wall: float = field(default_factory=time.time)
    task: Optional[asyncio.Task] = None
    watchdog: Optional[asyncio.Task] = None
    listener_token: Optional[int] = None

    def collect_usage(self, task_id: str) -> None:
        """Fold this task's new cost-ledger entries into the running total.

        ``kairos.cost`` stamps each entry with the ``TASK_LANE`` id, so two
        concurrent tasks never see each other's spend. The ledger is a bounded
        ring buffer, hence the in-memory de-dup set rather than a sum over the
        whole buffer every tick. Best-effort: telemetry must never break a turn.
        """
        try:
            entries = _cost.entries_for_task(task_id, since=self.started_wall)
        except Exception:  # noqa: BLE001 - telemetry must never break a turn
            logger.debug("usage ledger read failed for %s", task_id,
                         exc_info=True)
            return
        for entry in entries:
            key = (entry.timestamp, entry.model, entry.call_id,
                   entry.prompt_tokens, entry.completion_tokens)
            if key in self.usage_seen:
                continue
            self.usage_seen.add(key)
            try:
                self.usage["cost_usd"] = round(
                    float(self.usage["cost_usd"]) + float(entry.cost_usd), 6)
                self.usage["tokens"] = int(self.usage["tokens"]) + \
                    int(entry.prompt_tokens or 0) + int(entry.completion_tokens or 0)
                self.usage["calls"] = int(self.usage["calls"]) + 1
            except (TypeError, ValueError):  # noqa: BLE001 - bad ledger row
                logger.debug("unreadable cost entry for %s", task_id)

    def live_checkpoint(self, original: str) -> Dict[str, Any]:
        """The checkpoint as it stands *now*, for a still-running task.

        Written on the throttled progress tick. Without this the durable row
        only knew how to describe a pause that happened while the process was
        alive: a restart lost the step list, so the resume prompt said "0 steps
        done" and the model re-investigated everything from scratch.
        """
        out: Dict[str, Any] = {
            "original_message": original,
            "steps": list(self.steps[-MAX_CHECKPOINT_STEPS:]),
            "last_tool": self.last_tool,
            "reason": "",
            "at": time.time(),
            "chain_started_wall": self.chain_started_wall,
            "auto_resumed": self.auto_resumed,
            "usage": dict(self.usage),
        }
        if self.auto_resume_log:
            out["auto_resume_log"] = list(self.auto_resume_log)
        return out

    def checkpoint(self, reason: str, original: str) -> Dict[str, Any]:
        out: Dict[str, Any] = {
            "original_message": original,
            "steps": list(self.steps[-MAX_CHECKPOINT_STEPS:]),
            "last_tool": self.last_tool,
            "reason": reason,
            "at": time.time(),
            "chain_started_wall": self.chain_started_wall,
            "auto_resumed": self.auto_resumed,
            "usage": dict(self.usage),
        }
        if self.auto_resume_log:
            out["auto_resume_log"] = list(self.auto_resume_log)
        return out
