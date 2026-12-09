"""Pure helpers and constants for durable chat-turn tasks.

Split (item 7, step 2): the former single-file ``kairos/chat_tasks.py`` is
now three modules. This one holds everything that is a pure function or a
module constant: topic names, budgets, retry accounting, resume-message
building, deliverable checks, and the chain-deadline helpers (item 5).
Nothing in here imports the service, the runtime, or the API layer, so
there is no import cycle in either direction.

Cost-callback side effect
-------------------------
``_COST_CALLBACKS_INSTALLED = _cost.install_cost_callbacks()`` lives here
rather than in ``kairos/chat_tasks.py``. ``kairos/chat_tasks.py`` imports
this module first, before anything else, so the install still runs exactly
once at the first import of the lane — before any service code exists —
exactly as it did when the line sat at module scope of the single file.
``ensure_cost_callbacks()`` (re-install, for startup/tests) sits next to it.
"""

from __future__ import annotations

import logging
import os
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from kairos import cost as _cost
from kairos.core.chat_task_states import (
    FAILED, PAUSED, QUEUED, RUNNING,
)

logger = logging.getLogger(__name__)

# P0-1: explicit production call site for the cost callbacks. Kept at module
# scope (idempotent, returns 0 when litellm is absent) so BOTH the litellm
# success callback (record cost) and the input callback (enforce the per-task
# cap BEFORE each call) are live in the durable-task lane. Calling here rather
# than at import of a provider keeps the wiring visible to this lane's owner.
_COST_CALLBACKS_INSTALLED = _cost.install_cost_callbacks()


def ensure_cost_callbacks() -> int:
    """Idempotently (re)install cost callbacks; exposed for startup/tests."""
    global _COST_CALLBACKS_INSTALLED
    _COST_CALLBACKS_INSTALLED = _cost.install_cost_callbacks()
    return _COST_CALLBACKS_INSTALLED

# Status constants live in kairos.core.chat_task_states so the persistence
# layer can validate a write without importing this module (which imports the
# message bus). They are re-exported here: callers have always done
# ``from kairos.chat_tasks import PAUSED`` and must keep working.

#: Pill order: live work first, then what waits for the user, then what died.
#: Reading the list top-down should match "what do I still need to deal with".
_STATUS_RANK = {RUNNING: 0, QUEUED: 0, PAUSED: 1, FAILED: 2}

TOPIC_PREFIX = "chat.task."
TOPIC_STARTED = TOPIC_PREFIX + "started"
TOPIC_PROGRESS = TOPIC_PREFIX + "progress"
TOPIC_PAUSED = TOPIC_PREFIX + "paused"
TOPIC_RESUMED = TOPIC_PREFIX + "resumed"
TOPIC_SUCCEEDED = TOPIC_PREFIX + "succeeded"
TOPIC_FAILED = TOPIC_PREFIX + "failed"
TOPIC_CANCELLED = TOPIC_PREFIX + "cancelled"
TASK_TOPICS = (
    TOPIC_STARTED, TOPIC_PROGRESS, TOPIC_PAUSED, TOPIC_RESUMED,
    TOPIC_SUCCEEDED, TOPIC_FAILED, TOPIC_CANCELLED,
)

# Only these events mean the turn actually moved forward. ``agent.thinking``
# and ``agent.progress`` are deliberately excluded: a model looping on hidden
# reasoning must still be caught by the idle watchdog.
PROGRESS_TOPICS = frozenset({
    "tool.call", "tool.result", "agent.chat", "agent.chat_reply",
    "agent.response", "task.result", "task.error", "stream.complete",
})

# The Coder's own wall-clock budget (see kairos.agents.base) is a *legacy
# guard for the synchronous /chat lane. A durable task has no socket to time
# out, so that ceiling would cut a perfectly healthy long job in half. The
# context var is set only around the task's own coroutine: legacy /chat, IM
# lanes and their tests keep the exact old behaviour.
# D-1: ``TASK_LANE`` (imported above) now carries the *task id*, not a bool.
# Every bus event published while a durable turn runs is attributed to that
# one task, so two concurrent tasks can no longer contaminate each other.

DEFAULT_IDLE_S = 300.0
#: Slack after the per-call LLM budget before "no progress" means stalled. The
#: watchdog measures *tool* activity only (a model looping on hidden reasoning
#: must still be caught), so the window has to be wider than one model call —
#: otherwise a single slow long-context call, which produces no tool events at
#: all, would be paused as idle exactly when it is working hardest.
IDLE_AFTER_LLM_BUDGET_S = 60.0
#: Default total wall-clock budget for one task *chain* (12h). A chain that
#: keeps resuming must still stop; see ``chain_deadline_s()``.
DEFAULT_CHAIN_DEADLINE_S = 12 * 3600.0
#: Failure kind recorded when a chain hits its total-time deadline. Registered
#: in ``HUMAN_ACTION_KINDS`` so ``failure_action()`` reports ``"manual"`` (see
#: ``_chain_deadline_failure_kind()``).
CHAIN_DEADLINE_KIND = "chain_deadline"
WATCHDOG_TICK_S = 5.0
#: A RUNNING row with no entry in ``_runtime`` has no owner in this process —
#: its watchdog died with the coroutine, so its heartbeat can never advance.
#: The age gate only covers the tiny submit()/dispatch race; a real orphan is
#: minutes or hours old and is retired on the next sweep.
STALE_RUNNING_S = 120.0
# D-4: a non-streaming complete() is silent by nature. It gets its own
# ceiling (budget + margin), never the streaming stall guard.
COMPLETE_STALL_BUDGET_S = 600.0


def _complete_budget_s() -> float:
    try:
        return float(os.environ.get("KAIROS_LLM_COMPLETE_BUDGET_S",
                                    COMPLETE_STALL_BUDGET_S))
    except (TypeError, ValueError):
        return COMPLETE_STALL_BUDGET_S


MAX_CHECKPOINT_STEPS = 40
PROGRESS_EMIT_INTERVAL_S = 2.0

# A restart is the one interruption the user never asked for: closing the app,
# relaunching it after an update, or a crash all kill the in-flight turn. The
# row survives, so the lane can pick the work back up by itself instead of
# leaving a paused task behind every time. Bounded (attempts + age) and
# opt-out, because an app that starts spending tokens on its own after every
# launch would be worse than the pause it replaces.
AUTO_RESUME_ENV = "KAIROS_CHAT_TASK_AUTO_RESUME"
AUTO_RESUME_DELAY_S = 20.0        # let startup finish before a turn starts
AUTO_RESUME_MAX_ATTEMPTS = 2      # per task chain, counted across resumes
AUTO_RESUME_MAX_AGE_S = 6 * 3600  # do not resurrect yesterday's work
#: The attempts above are counted inside a *window*, not for the chain's whole
#: life. A lifetime cap is what made a task "stop by itself": the chain burned
#: its two attempts during one bad afternoon, and every later drop — days
#: later, after the provider recovered — found zero slots and parked the task
#: with nothing left to try. Inside a window an unhealthy provider still gets
#: bounded retries (no unattended token furnace), while a healthy gap in
#: between genuinely frees the budget again.
AUTO_RESUME_WINDOW_S = 30 * 60
#: A spent turn budget is not a dropped socket: retrying in 30s would just
#: spend the same slow budget again. Wait longer for the provider to breathe.
TIMEOUT_RESUME_DELAY_S = 180.0
#: The sweeper is the backstop for tasks already parked (budget spent, nobody
#: clicked 继续). Gentle on purpose: one scan every few minutes, at most the
#: windowed budget's worth of attempts, never while the project is busy.
RETRY_SWEEP_INTERVAL_S = 300.0
#: A chain whose leaf row is older than this is yesterday's work: leave it to
#: the user's explicit 继续 instead of reviving it unattended.
SWEEP_MAX_AGE_S = 24 * 3600

# A dropped connection is not a verdict on the work. The turn died in
# transport while the checkpoint knew exactly how far it had got, so the honest
# state is "paused, will try again" — calling it `failed` threw away 26 steps of
# context and offered no way back. A short wait then one retry is what a person
# would do; the attempt cap above stops a genuinely-down provider from turning
# into an unattended token furnace.
NETWORK_RESUME_DELAY_S = 30.0
#: Pauses that are a transport / model hiccup, not a verdict on the work: the
#: checkpoint knows exactly how far the turn got, so these resume by themselves
#: under the same windowed retry budget. ``idle`` (no substantive tool progress)
#: and ``timeout`` (the whole per-call budget was spent) join ``network`` here.
#: ``budget_exceeded`` / ``tool_failure_limit`` are deliberately NOT in this
#: set — those need a human decision (raise the cap / fix the tool) and keep
#: the explicit "click 继续" affordance.
AUTO_RETRY_REASONS: frozenset = frozenset({"network", "idle", "timeout"})
#: An idle checkpoint is healthy work that simply went quiet; give it a short
#: beat before resuming, the same order of magnitude as a dropped socket.
IDLE_RESUME_DELAY_S = 20.0

# Failed rows belong in the pill too — a task that died at step 26 is 26 steps
# of work, and before this it was reachable from nowhere. Bounded by age and
# count so the pill stays a work queue instead of a graveyard.
FAILED_IN_PILL_MAX_AGE_S = 6 * 3600
FAILED_IN_PILL_LIMIT = 5

def auto_resume_enabled() -> bool:
    """Whether a restart should continue interrupted tasks (default: yes)."""
    raw = os.environ.get(AUTO_RESUME_ENV)
    if raw is None or raw == "":
        return True
    return raw.strip().lower() not in ("0", "false", "no", "off")


def idle_timeout_s() -> float:
    """Seconds of no *substantive* progress before a task is paused.

    Override with ``KAIROS_CHAT_TASK_IDLE_S``; ``0`` disables the watchdog
    (useful for a deliberately unattended multi-hour run).

    The unset default is derived from the per-call LLM budget instead of being
    a constant: a task can legitimately spend one whole call inside the model
    without emitting a single tool event, so a fixed 300s would pause healthy
    work the moment the budget grew past it.
    """
    raw = os.environ.get("KAIROS_CHAT_TASK_IDLE_S")
    if raw not in (None, ""):
        try:
            return float(raw)
        except (TypeError, ValueError):
            # An unreadable override must not silently become the 300s floor
            # and contradict a raised per-call budget.
            logger.warning("KAIROS_CHAT_TASK_IDLE_S=%r is not a number; "
                           "using the default", raw)
    return max(DEFAULT_IDLE_S, _llm_budget_s() + IDLE_AFTER_LLM_BUDGET_S)


def chain_deadline_s() -> float:
    """Total wall-clock seconds one task *chain* may run (default: 12h).

    Override with ``KAIROS_CHAT_TASK_CHAIN_DEADLINE_S``; ``0`` disables the
    cap, matching ``idle_timeout_s()``'s 0-means-off convention. The clock is
    wall time (``time.time()``), not monotonic: the chain start is persisted
    in the checkpoint, so it must survive a process restart.
    """
    raw = os.environ.get("KAIROS_CHAT_TASK_CHAIN_DEADLINE_S")
    if raw not in (None, ""):
        try:
            return float(raw)
        except (TypeError, ValueError):
            logger.warning("KAIROS_CHAT_TASK_CHAIN_DEADLINE_S=%r is not a "
                           "number; using the default", raw)
    return DEFAULT_CHAIN_DEADLINE_S


def chain_expired(chain_started_wall: float, *,
                  now: Optional[float] = None) -> bool:
    """Whether a chain that started at ``chain_started_wall`` is over its cap.

    A bad start value never counts as expired — the caller, not this guard,
    decides what an undatable chain means.
    """
    deadline = chain_deadline_s()
    if deadline <= 0:
        return False
    try:
        start = float(chain_started_wall)
    except (TypeError, ValueError):
        return False
    return (time.time() if now is None else now) - start > deadline


def _chain_started_wall(ckpt: Dict[str, Any], rec: Dict[str, Any]) -> float:
    """Chain start for a resume: the checkpoint's value, else the row's birth.

    Rows written before the chain clock existed carry no
    ``chain_started_wall``; their ``created_at`` is the honest fallback — a
    fresh chain starts when its first row was created. A row with neither is
    treated as starting now rather than as expired since the epoch.
    """
    raw = (ckpt or {}).get("chain_started_wall")
    try:
        if raw is not None:
            return float(raw)
    except (TypeError, ValueError):
        logger.debug("chain_started_wall not numeric (%r); falling back to created_at", raw)
    try:
        created = float(rec.get("created_at") or 0)
    except (TypeError, ValueError):
        created = 0.0
    return created if created > 0 else time.time()


def _chain_deadline_failure_kind() -> str:
    """Failure kind recorded when a chain hits its total-time deadline.

    ``chain_deadline`` is registered in ``HUMAN_ACTION_KINDS`` (kairos/core/
    chat_task_states.py), so ``failure_action()`` answers ``"manual"``: the
    remaining work has to be reviewed and continued by hand. This used to
    fall back to ``OUTCOME_TIMEOUT`` because the kind was unlisted — and
    ``timeout`` is *retryable*, so the pause carried a retry action while
    the pause message said no retry was offered. A retry here would re-enter
    the same expired chain and pause again immediately.
    """
    return CHAIN_DEADLINE_KIND


def _chain_deadline_message() -> str:
    """Pause text for an expired chain. No retry is offered: a retry would
    re-enter the same expired chain and pause again immediately."""
    deadline = chain_deadline_s()
    if deadline >= 3600:
        budget = f"{deadline / 3600:g} 小时"
    else:
        budget = f"{deadline:g} 秒"
    return (f"任务已暂停：整个任务链已超过总时长上限（{budget}），"
            "请新建任务继续。")


def llm_budget_s() -> float:
    """The configured per-call LLM budget in seconds (0 = unlimited)."""
    try:
        from kairos.llm.retry_policy import resolve_total_budget

        return float(resolve_total_budget(None) or 0.0)
    except Exception:  # noqa: BLE001 - the watchdog must never fail to start
        logger.debug("llm budget probe failed; using the idle default",
                     exc_info=True)
        return 0.0


#: Kept as an alias: several call sites and the watchdog docstring use the
#: private spelling.
_llm_budget_s = llm_budget_s


def model_silence_guard_s() -> float:
    """How long one model call may produce nothing before the task gives up.

    The provider layer has its own stall guard (``LLMStreamStalled``, 120s by
    default) and it is supposed to fire first. This is the *independent*
    backstop for the case that guard never runs: a request stuck before the
    iterator is even created produces no stream, no exception and no bus event,
    so nothing inside ``resilient.py`` can time it out. The watchdog owns a
    clock regardless of which code path is under suspicion.

    Deliberately a few seconds longer than the provider guard so the two never
    race: the specific error (and its retry classification) should win whenever
    it can, and this only speaks when it cannot.
    """
    try:
        from kairos.llm.retry_policy import resolve_stream_stall

        base = resolve_stream_stall(None)
    except Exception:  # noqa: BLE001 - a probe must never stall the watchdog
        logger.debug("stream stall probe failed; using 120s", exc_info=True)
        base = 120.0
    return float(base or 120.0) + 30.0


def _format_tokens(count: int) -> str:
    """``12400`` -> ``12.4k`` — a status readout, not a billing statement."""
    n = max(0, int(count or 0))
    return f"{n / 1000:.1f}k" if n >= 1000 else str(n)


def _usage_suffix(usage: Optional[Dict[str, Any]]) -> str:
    """Compact, language-neutral spend hint appended to the progress line."""
    usage = usage or {}
    try:
        usd = float(usage.get("cost_usd") or 0)
        tokens = int(usage.get("tokens") or 0)
    except (TypeError, ValueError):
        return ""
    if usd <= 0 and tokens <= 0:
        return ""
    return f" · ${usd:.2f} / {_format_tokens(tokens)} tokens"


def _short_duration(seconds: float) -> str:
    """``42s`` / ``3m35s`` / ``11m00s`` — a status readout, not a ledger."""
    total = max(0, int(seconds or 0))
    if total < 60:
        return f"{total}s"
    minutes, secs = divmod(total, 60)
    if minutes < 60:
        return f"{minutes}m{secs:02d}s"
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h{minutes:02d}m"


#: What a pause reason means to the person reading it. The raw tokens leaked
#: into the bubble for months ("任务已暂停（idle）"), which reads as an error
#: code rather than an explanation.
_REASON_LABELS = {
    "idle": "长时间没有进展",
    "network": "网络中断",
    "timeout": "模型响应超时",
    "restart": "应用重启",
    "interrupted": "任务意外中断",
    "user": "手动",
    "cancelled": "已取消",
    "budget_exceeded": "成本超出预算",
    "tool_failure_limit": "工具连续失败",
}

def _window_attempts(ckpt: Dict[str, Any]) -> int:
    """Auto-resume attempts that still count against the windowed budget."""
    log = ckpt.get("auto_resume_log")
    if isinstance(log, list):
        now = time.time()
        recent = [
            t for t in log
            if isinstance(t, (int, float)) and 0 <= now - t < AUTO_RESUME_WINDOW_S
        ]
        return len(recent)
    # Legacy checkpoint: no timestamps were recorded, so the lifetime counter
    # is all the evidence there is.
    try:
        return int(ckpt.get("auto_resumed") or 0)
    except (TypeError, ValueError):
        return 0


def _record_auto_attempt(ckpt: Dict[str, Any]) -> Dict[str, Any]:
    """Count one automatic resume against the windowed budget.

    Written to the checkpoint *before* the handoff, so a flapping provider
    cannot outrun the cap (every resumer must land this write first), and the
    lifetime ``auto_resumed`` counter is kept for logs and old readers.
    """
    out = dict(ckpt or {})
    now = time.time()
    log = [t for t in (out.get("auto_resume_log") or [])
           if isinstance(t, (int, float))]
    log.append(now)
    out["auto_resume_log"] = log
    try:
        out["auto_resumed"] = int(out.get("auto_resumed") or 0) + 1
    except (TypeError, ValueError):
        out["auto_resumed"] = 1
    return out


def classify_failure(exc: BaseException) -> str:
    """Return the *full* failure kind of a dead turn.

    Reuses the provider retry classifier instead of pattern-matching the
    message here: ``Connection error.`` is the OpenAI SDK's wording for a
    transport drop. The old version collapsed every non-retryable kind
    (auth / bad_request / dead_endpoint / budget / …) into ``"unknown"``, so
    neither the checkpoint nor the UI could tell "your key is wrong" from
    "the provider vanished". Callers now decide retryability with
    ``kind in RETRYABLE_KINDS``; the kind itself is persisted verbatim.
    """
    # Our own governance stops are verdicts, not provider transport errors.
    # They must never land in RETRYABLE_KINDS.
    if isinstance(exc, _cost.BudgetExceeded):
        return "budget_exceeded"
    if isinstance(exc, _cost.DailyBudgetExceeded):
        return "budget_exceeded"
    if type(exc).__name__ == "ToolFailureLimitExceeded":
        return "tool_failure_limit"
    try:
        from kairos.llm.retry_policy import classify

        return str(classify(exc).kind)
    except Exception:  # noqa: BLE001 - classification must never mask a failure
        logger.debug("failure classification failed", exc_info=True)
        return "unknown"



_RESUME_PREFIX = "继续上一轮未完成的任务："


def unwrap_resume_intent(original: str) -> str:
    """Peel continuation wrappers off a message until the user's own words.

    ``resume()`` feeds the parent task's *message* back in, and a resumed task's
    message is itself a continuation prompt. Without this the wrapper nested on
    every hop: ``继续上一轮未完成的任务：继续上一轮未完成的任务：继续任务…`` --
    each resume grew the prompt and pushed the actual goal further from the
    front, where the model reads it. The wrapper is a single first line, so
    unwrapping is a prefix strip, not a parse.
    """
    text = (original or "").strip()
    for _ in range(8):  # bounded: a malformed chain must not spin
        if not text.startswith(_RESUME_PREFIX):
            break
        text = text[len(_RESUME_PREFIX):].split("\n", 1)[0].strip()
    return text


def completed_step_count(steps: Any) -> int:
    """How many checkpoint steps did not fail.

    A step is appended when the model *proposes* a call and settled when the
    result arrives, so ``ok`` is ``None`` while the call is in flight (or was
    cut there) and ``True``/``False`` once the tool answered. Only ``ok is
    True`` is a finished step: counting the raw list (or anything "not
    False") made four refused blank terminal calls, and a call the process
    died inside, read as "已完成 N 步" — which the resume prompt then turned
    into an instruction never to redo work that had never happened.
    """
    if not isinstance(steps, list):
        return 0
    return sum(1 for s in steps
               if isinstance(s, dict) and s.get("ok") is True)


def build_resume_message(checkpoint: Dict[str, Any], original: str) -> str:
    """Turn a checkpoint into an actionable, user-readable continuation.

    Kept as a pure function so the handoff wording is regression-testable
    without spinning up an orchestrator.
    """
    ckpt = checkpoint or {}
    original = unwrap_resume_intent(original)
    steps = [s for s in (ckpt.get("steps") or []) if isinstance(s, dict)]
    # Only steps the tool actually completed. A blank terminal call counts as
    # a step in the checkpoint (it was attempted), but telling the model "已
    # 实际完成 N 步" about it is how it ends up forbidden from re-running the
    # command it never ran -- the loop then repeats the same empty call.
    done = [s for s in steps if s.get("ok") is True]
    # Proposed but never answered: the process stopped mid-call. Reporting
    # these as done is the mirror-image bug -- the model is told not to redo
    # something whose result nobody has seen.
    dangling = [s for s in steps if s.get("ok") is None]
    recent = [str(s.get("tool", "?")) for s in done[-6:]]
    reason = str(ckpt.get("reason") or "unknown")
    last_tool = str(ckpt.get("last_tool") or "").strip()
    lines = [
        f"继续上一轮未完成的任务：{original[:160]}",
        "",
        f"上一轮已实际完成 {len(done)} 步，请勿重复调研或重复执行这些操作"
        + ("（最近：" + "、".join(recent) + "）" if recent else "") + "。",
    ]
    failed = [s for s in steps if s.get("ok") is False]
    if failed:
        last = failed[-1]
        detail = str(last.get("result") or "").strip()
        lines.append(
            f"上一次 {last.get('tool', '工具')} 调用失败，"
            + (f"原因：{detail[:120]}；" if detail else "")
            + "这不是已完成的步骤，请先修正参数或换一种做法再继续。")
    if dangling:
        # A call that was issued and never came back: the turn was cut inside
        # it. Silence about it lets the model assume the result is in hand.
        last = dangling[-1]
        lines.append(
            f"上一次 {last.get('tool', '工具')} 调用没有返回结果（进程在调用中途停止），"
            "这一步没有完成，请重新执行它。")
    if last_tool:
        lines.append(f"中断位置：{last_tool}。")
    lines.append(f"中断原因：{reason}。")
    if reason == "budget_exceeded":
        usage = ckpt.get("usage") or {}
        try:
            spent = "${:.4f}".format(float(usage.get("cost_usd") or 0))
        except (TypeError, ValueError):
            spent = "已记录金额"
        lines.append(
            f"本任务累计花费 {spent} 已超过单任务预算，因此被自动暂停。"
            "继续之前请确认已提高预算（KAIROS_TASK_COST_CAP_USD）"
            "或改用更便宜的模型；否则继续后会再次熔断。"
        )
    elif reason == "tool_failure_limit":
        lines.append(
            "工具连续失败次数已达硬闸上限，任务已被停止。"
            "继续之前请先修正工具参数/权限或换一种做法，"
            "否则会再次在同样的失败上停下。"
        )
    lines.append("请直接从剩余的下一步继续执行，完成后用一两句话总结结果；"
                 "若判断目标已经达成，直接说明即可。")
    return "\n".join(lines)


def harvest_deliverables(result: Optional[Dict[str, Any]],
                         root: Optional[Path]) -> List[str]:
    """D-7: the deliverable list one finished turn actually produced.

    Union of the model's declaration file (what it *says* it delivered — the
    ``.kairos-deliverables.txt`` contract) and the turn's artifact list (what
    the pipeline *measured*), deduplicated, declaration order first: the
    model's claim is what separates "the report the user asked for" from "the
    script I wrote to make the report", and the artifact scan is the net that
    catches a declaration the model forgot to write. Never raises: a turn
    that cannot be inspected simply reports no deliverables.
    """
    out: List[str] = []
    if root is not None:
        try:
            from kairos.skeleton.general_tools import read_declared_deliverables
            for rel in read_declared_deliverables(root):
                rel = str(rel or "").strip()
                if rel and rel not in out:
                    out.append(rel)
        except Exception:  # noqa: BLE001 - a declaration is optional metadata
            logger.debug("deliverable declaration unreadable (root=%s)",
                         root, exc_info=True)
    for a in (result or {}).get("artifacts") or []:
        rel = str((a or {}).get("path") or "").strip()
        if rel and rel not in out:
            out.append(rel)
    return out


def missing_deliverables(deliverables: List[str],
                         root: Optional[Path]) -> List[str]:
    """Which declared deliverables are not yet real, non-empty files.

    The completion criterion for ``resume()``: a path counts as delivered
    only when it resolves *inside* the workspace (no ``..`` / absolute-path
    escape), exists and is non-empty. An unresolvable root means nothing can
    be verified — every path reported missing, so the caller falls back to
    starting a new turn instead of falsely declaring success.
    """
    if root is not None:
        try:
            root = root.resolve()
        except OSError:
            root = None
    if root is None:
        return [str(d) for d in deliverables if d]
    out: List[str] = []
    for rel in deliverables:
        rel = str(rel or "").strip()
        if not rel:
            continue
        try:
            f = (root / rel)
            f.resolve().relative_to(root)
        except Exception:  # noqa: BLE001 - escapes the workspace → not done
            out.append(rel)
            continue
        try:
            if not f.is_file() or f.stat().st_size == 0:
                out.append(rel)
        except OSError:
            out.append(rel)
    return out
