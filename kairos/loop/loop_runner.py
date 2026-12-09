"""Main Coder <-> Reviewer loop orchestrator.

Hosts run_loop + the inner Coder round + auto-checkpoint helper.
The heavy lifting (gates, cross-loop memory, prompts, reviewers)
lives in dedicated submodules; this module is just the orchestrator.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
import uuid
from pathlib import Path
from typing import Any, List, Optional, Tuple

# R38.6.4 packaging: was 'from kairos.agents.base import AgentTask' — replaced with __getattr__ lazy load
from kairos.core.message_bus import Message
from kairos.loop.cross_loop import (
    CODER_TEMPERATURE_START,
    coder_temperature_for_round,
    load_history_digest,
)
from kairos.config.gates import (
    APPROVAL_TIMEOUT_S,
    APPROVE_SCORE_THRESHOLD,
    COST_TOKEN_CAP,
    COST_TIME_CAP_S,
    INFRA_FAILURE_LIMIT,
    LOOP_SAFETY_CAP,
    NO_PROGRESS_LIMIT,
    PER_ROUND_TIMEOUT_S,
    STAGNATION_TOLERANCE,
    STAGNATION_WINDOW,
    dynamic_caps,
    issues_signature,
    PLAN_DISABLE_AUTO_APPROVE,
)
from kairos.loop.plan_mode import is_plan_dirty, sanitize_plan_text
from kairos.loop.prompts import build_next_prompt

logger = logging.getLogger(__name__)

#: ``session.history`` is an in-memory list that grows one entry per round.
#: The model only ever sees a bounded digest (``load_history_digest``,
#: ``MAX_HISTORY_ROUNDS``), so keeping thousands of full review dictionaries
#: buys nothing and costs memory on long/unbounded loops. Retain a bounded
#: tail; the oldest rounds are already persisted in ``loop_rounds`` / the
#: checkpoint tables, so this is not information loss.
MAX_SESSION_HISTORY_ROUNDS = 200


def _plan_snapshot(session) -> Optional[dict]:
    """Return a JSON-safe snapshot of the current plan, or None.

    Round 12: every history entry records the plan state at the
    end of that round so a future round (or a future session
    loading from disk) can reconstruct what the agent committed
    to. We deliberately only store the dict form (no Plan object
    instance) so the history is JSON-roundtrip-safe.
    """
    plan = getattr(session, "plan_todos", None)
    if plan is None:
        return None
    try:
        return plan.to_dict()
    except Exception:
        logger.debug("plan snapshot failed (non-fatal)", exc_info=True)
        return None

def _previous_round_review(session) -> Optional[dict]:
    """Return the last round's stored review dict, or ``None``.

    The review the loop hands to ``build_next_prompt`` is the one appended
    to ``session.history`` at the end of the preceding round (the same
    object that carries ``issues`` and the ``_precheck_hint`` attached just
    before the append). Reading it back from history is the only real
    in-memory source — there is no separate "last review" field on the
    session.
    """
    try:
        history = getattr(session, "history", None) or []
        if not history:
            return None
        last = history[-1]
        if not isinstance(last, dict):
            return None
        review = last.get("review")
        if isinstance(review, dict) and review:
            return review
    except Exception:
        logger.debug("prior-review lookup failed", exc_info=True)
    return None


def _effective_coder_description(session, requirement, round_no):
    """Pick the description handed to this round's Coder.

    Returns ``(description, source)`` where ``source`` is one of:

    * ``"requirement"``             — round 1 (or ``round_no <= 1``): raw requirement.
    * ``"review_feedback"``         — round > 1 with a usable prior review:
                                      the ``build_next_prompt`` product (issues +
                                      precheck hint + self-debug block).
    * ``"requirement_no_review"``   — round > 1 but no prior review on the session.
    * ``"requirement_empty_prompt"``/``"requirement_prompt_failed"`` — build failed.

    The loop used to build the next prompt but never call it, so every round
    re-sent the identical requirement and the Reviewer's findings could never
    change the Coder's input — the loop repeated itself instead of converging.
    This helper closes that gap. It never raises; on any problem it falls back
    to the raw requirement so a bad review dict can't break the loop.
    """
    req = str(requirement or "")
    if round_no <= 1:
        return req, "requirement"
    review = _previous_round_review(session)
    if not review:
        logger.info(
            "round %s: no prior review available; sending raw requirement",
            round_no,
        )
        return req, "requirement_no_review"
    try:
        prompt = build_next_prompt(session, review)
    except Exception:
        logger.debug("build_next_prompt failed; using raw requirement", exc_info=True)
        return req, "requirement_prompt_failed"
    if not (prompt or "").strip():
        return req, "requirement_empty_prompt"
    return prompt, "review_feedback"


async def _run_coder_round(session, requirement, round_no, plan_mode=False, coder=None):
    # R38.6.4 packaging: AgentTask is lazy-loaded at module level via
    # __getattr__, which does NOT fire for this bare-name lookup inside
    # the function body — import it locally so the name resolves.
    from kairos.agents.base import AgentTask
    bus = session.message_bus
    # ``coder`` is optional so best-of-N can inject a forked per-attempt
    # worker; default to the session's own Coder.
    coder = coder or session.coder
    target_temp = CODER_TEMPERATURE_START if plan_mode else coder_temperature_for_round(round_no)
    if hasattr(coder, "set_temperature"):
        try:
            coder.set_temperature(target_temp)
        except Exception:
            logger.debug("set_temperature failed", exc_info=True)
    task = AgentTask(
        id=uuid.uuid4().hex[:8],
        title=("Plan" if plan_mode else f"Coder round {round_no}"),
        description=requirement,
        context={"project_id": session.project.id, "round": round_no,
                  "total_rounds_so_far": len(session.history),
                  "plan_mode": plan_mode},
    )
    await bus.publish(Message(
        sender="orchestrator",
        topic="loop.plan_started" if plan_mode else "loop.coder_started",
        content=("Coder drafting plan..." if plan_mode else f"Coder round {round_no} starting..."),
        msg_type="text",
        metadata={"project_id": session.project.id,
                  "session_id": session.session_id, "round": round_no},
    ))

    async def _call_once(prompt_extra=""):
        if prompt_extra:
            local_task = AgentTask(
                id=task.id, title=task.title,
                description=task.description + "\n\n" + prompt_extra,
                context=task.context,
            )
            try:
                return await asyncio.wait_for(coder.run(local_task, plan_mode=plan_mode), timeout=PER_ROUND_TIMEOUT_S) or ""
            except asyncio.TimeoutError:
                return ""
        try:
            return await asyncio.wait_for(coder.run(task, plan_mode=plan_mode), timeout=PER_ROUND_TIMEOUT_S) or ""
        except asyncio.TimeoutError:
            return ""

    result = await _call_once()
    if plan_mode:
        if is_plan_dirty(result):
            await bus.publish(Message(
                sender="orchestrator", topic="loop.plan_retry",
                content="Plan output looked like tool-call residue; retrying with a stricter prompt.",
                msg_type="warning",
                metadata={"project_id": session.project.id,
                          "session_id": session.session_id, "round": round_no},
            ))
            retry = await _call_once(
                "STRICT REMINDER: Respond with plain text ONLY. Do NOT emit tool_call / function_call / JSON block / control tokens."
            )
            if retry and not is_plan_dirty(retry):
                result = retry
            elif retry:
                result = sanitize_plan_text(retry) + "\n\n" + sanitize_plan_text(result)
        else:
            result = sanitize_plan_text(result)
    return result

def _auto_checkpoint(session, round_no, score, approved, summary):
    try:
        from kairos.tools.checkpoint import checkpoint_round
        raw = (getattr(session.project, "work_dir", None)
               or getattr(session.project, "workspace", ""))
        # NOTE: test the raw value, not the Path. `Path("")` is `.` and a Path is
        # always truthy, so the old `if not workspace: return None` guard never
        # fired and a project with no workspace checkpointed the process CWD —
        # i.e. this repository when the server (or the test suite) runs from the
        # checkout.
        if not raw or not str(raw).strip():
            return None
        return checkpoint_round(Path(str(raw)), round_no, score, summary[:200], approved,
                                plan=_plan_snapshot(session))
    except Exception as exc:
        _record_loop_failure(session, "checkpoint.auto", exc)
        return None


def _account_round_tokens(session, agent, text):
    """Bill a round's tokens from the agent's real provider usage when present,
    otherwise fall back to a char/4 estimate and flag it (code-review #5).

    The agent accumulates ``last_usage`` across all LLM calls in its ``run()``,
    so this captures the full round, not just the final turn.
    """
    usage = getattr(agent, "last_usage", None) or {}
    total = int(usage.get("total_tokens") or 0)
    if total > 0:
        session.round_tokens = total
        session.token_estimated = False
    else:
        session.round_tokens = max(1, len(text or "") // 4)
        session.token_estimated = True
        logger.info(
            "session %s: provider reported no token usage this round; "
            "estimating round_tokens=%d from text length (token_estimated=True)",
            getattr(session, "session_id", "?"), session.round_tokens,
        )
    session.total_tokens_used += session.round_tokens


def _record_loop_failure(session, key, exc=None):
    """Record a best-effort subsystem failure (memory writes, checkpoint) as a
    structured, observable counter instead of swallowing it (code-review #7).

    These blocks used to do ``except Exception: logger.debug(...)``, so a
    silently failing persistence path looked identical to a healthy run. The
    count is queryable on ``session.loop_failures`` and each occurrence warns.
    """
    fails = getattr(session, "loop_failures", None)
    if fails is None:
        return
    fails[key] = fails.get(key, 0) + 1
    sid = getattr(session, "session_id", "?")
    logger.warning(
        "loop runtime failure [%s] total=%d (session %s)",
        key, fails[key], sid,
    )
    if exc is not None:
        logger.debug("loop runtime failure [%s] detail:", key, exc_info=exc)


async def _summarize_loop_telemetry(session, bus):
    """Emit a visible summary of any best-effort subsystem failures recorded
    during the run (code-review #7) so silent data loss is observable at loop
    end instead of invisible. No-op when nothing failed.
    """
    fails = getattr(session, "loop_failures", None) or {}
    if not fails:
        return
    total = sum(fails.values())
    sid = getattr(session, "session_id", "?")
    pid = getattr(getattr(session, "project", None), "id", "")
    logger.warning(
        "loop %s finished with %d best-effort failure(s): %s",
        sid, total, fails,
    )
    try:
        await bus.publish(Message(
            sender="orchestrator", topic="loop.failures",
            content=f"运行期有 {total} 次后台写入失败（不影响主流程）：{fails}",
            msg_type="warning",
            metadata={"project_id": pid, "session_id": sid, "failures": fails},
        ))
    except Exception:
        logger.debug("loop.failures publish failed", exc_info=True)


async def _run_loop_reflection(session, gate: str, round_no: int, bus) -> None:
    """Best-effort Coder self-reflection at the end of a loop.

    Looks for a Coder agent on the session (via ``session.agents`` or
    the orchestrator's registry) and feeds it the round history. The
    reflection is saved to the project's memory and emitted on the
    bus as ``reflection.recorded``. Any failure is logged and
    swallowed; the loop outcome is unaffected.
    """
    try:
        from kairos.reflection import run_reflection
    except ImportError:
        return

    coder = None
    # Heuristics to find the Coder agent on the session. Different
    # session implementations use different attribute names; we try
    # them all.
    for attr in ("coder", "agents", "_agents"):
        obj = getattr(session, attr, None)
        if obj is None:
            continue
        if hasattr(obj, "generate") or hasattr(obj, "agenerate"):
            coder = obj
            break
        if isinstance(obj, dict):
            for k, v in obj.items():
                if hasattr(v, "generate") or hasattr(v, "agenerate"):
                    coder = v
                    break
            if coder:
                break
    if coder is None:
        return

    history = list(getattr(session, "history", []) or [])
    digests: list = []
    for entry in history:
        rev = entry.get("review") if isinstance(entry, dict) else None
        if not isinstance(rev, dict):
            continue
        digests.append({
            "round": entry.get("round", 0),
            "score": rev.get("score", 0),
            "approve": rev.get("approve", False),
            "notes": (rev.get("summary") or "")[:200],
        })

    requirement = getattr(getattr(session, "project", None), "requirement", "") or ""
    last_review = history[-1].get("review") if history else {}
    last_score = float(last_review.get("score", 0)) if isinstance(last_review, dict) else 0.0

    refl = await run_reflection(
        project_id=session.project.id,
        coder_agent=coder,
        requirement=str(requirement),
        outcome=gate,
        rounds=round_no,
        round_digests=digests,
        final_score=last_score,
        # Without this the reflection lands in the shared default store, which
        # no project ever recalls from — i.e. it is written and then lost.
        project_dir=getattr(session.project, "work_dir", "") or "",
    )

    try:
        await bus.publish(Message(
            sender="orchestrator",
            topic="reflection.recorded",
            content=refl.to_json(),
            msg_type="result",
            metadata={
                "project_id": session.project.id,
                "session_id": session.session_id,
                "outcome": gate,
                "rounds": round_no,
            },
        ))
    except Exception:
        logger.debug("reflection: failed to publish (non-fatal)", exc_info=True)


async def _fire_session_lifecycle_hooks(
    session, when: str, requirement: str = "", outcome: str = "",
) -> None:
    """Run ``SessionStart`` (when="start") or ``SessionEnd``
    (when="end") hooks against the default registry. No-op when
    the hook system isn't installed or the registry is empty.

    Errors are logged and swallowed so a misbehaving hook can
    never break the loop.
    """
    try:
        from kairos.hooks import (
            HookContext, HookEvent, get_default_registry,
        )
    except ImportError:
        return
    if when == "start":
        event = HookEvent.SESSION_START
    elif when == "end":
        event = HookEvent.SESSION_END
    else:
        return
    reg = get_default_registry()
    if not reg.hooks_for(event):
        return
    ctx = HookContext(
        event=event,
        project_id=getattr(session.project, "id", ""),
        metadata={
            "session_id": getattr(session, "session_id", ""),
            "requirement": requirement[:1000],
            "outcome": outcome,
            "round": getattr(session, "round", 0),
        },
    )
    try:
        await reg.run(ctx)
    except Exception:
        logger.debug("session %s hook failed (non-fatal)", when, exc_info=True)

async def _wait_for_plan_decision(session, round_no, bus):
    if session.plan_decision == "reject":
        await bus.publish(Message(
            sender="orchestrator", topic="loop.rejected",
            content="Plan rejected by user.",
            msg_type="result",
            metadata={"project_id": session.project.id,
                      "session_id": session.session_id},
        ))
        return "reject"
    if session.plan_decision == "approve":
        session.plan_completed = True
        return "proceed"
    if not session.plan_pending or session.plan_event is None:
        return "proceed"
    try:
        # LOOP_APPROVAL_TIMEOUT (config.gates.APPROVAL_TIMEOUT_S) is the single
        # source of truth for how long a plan may wait for a human answer.
        # The old hard-coded 600s silently ignored the configured 90s.
        await asyncio.wait_for(session.plan_event.wait(),
                               timeout=APPROVAL_TIMEOUT_S)
    except asyncio.TimeoutError:
        await bus.publish(Message(
            sender="orchestrator", topic="loop.plan_timeout",
            content="Plan approval timed out",
            msg_type="warning",
            metadata={"project_id": session.project.id,
                      "session_id": session.session_id, "round": round_no},
        ))
        return "timeout"
    if session.plan_decision == "reject":
        await bus.publish(Message(
            sender="orchestrator", topic="loop.rejected",
            content="Plan rejected by user.",
            msg_type="result",
            metadata={"project_id": session.project.id,
                      "session_id": session.session_id},
        ))
        return "reject"
    await bus.publish(Message(
        sender="orchestrator", topic="loop.approved",
        content="Plan approved by user.",
        msg_type="result",
        metadata={"project_id": session.project.id,
                  "session_id": session.session_id},
    ))
    session.plan_completed = True
    return "proceed"

async def _run_precheck(session, workspace, round_no, bus):
    try:
        from kairos.loop.precheck import (
            pre_check_workspace, format_precheck_for_prompt,
            extract_known_fixes, format_self_debug_hint,
        )
    except Exception:
        logger.debug("precheck imports failed", exc_info=True)
        return "", []
    if not workspace or not workspace.exists():
        return "", []
    changed = []
    try:
        import subprocess
        from kairos.platform_flags import hidden_kwargs
        proc = await asyncio.to_thread(
            subprocess.run,
            ["git", "diff", "--name-only", "HEAD"],
            cwd=str(workspace), capture_output=True, text=True, timeout=10, check=False,
            **hidden_kwargs(),
        )
        if proc.returncode == 0:
            changed = [line.strip() for line in proc.stdout.splitlines() if line.strip()]
    except Exception:
        pass
    precheck_hint = ""
    precheck_fixable = []
    try:
        precheck_result = await pre_check_workspace(workspace, changed)
        precheck_hint = format_precheck_for_prompt(precheck_result)
        if precheck_result.get("has_failures"):
            test_stderr = ""
            if precheck_result.get("tests"):
                test_stderr = (precheck_result["tests"].get("stderr", "") + precheck_result["tests"].get("stdout", ""))
            precheck_fixable = extract_known_fixes(test_stderr)
            if precheck_fixable:
                precheck_hint = precheck_hint + "\n" + format_self_debug_hint(precheck_fixable)
                await bus.publish(Message(
                    sender="orchestrator", topic="loop.precheck_fixable",
                    content=json.dumps(precheck_fixable, ensure_ascii=False),
                    msg_type="warning",
                    metadata={"project_id": session.project.id,
                              "session_id": session.session_id, "round": round_no},
                ))
        if precheck_hint:
            await bus.publish(Message(
                sender="orchestrator", topic="loop.precheck_failed",
                content=precheck_result.get("summary", "") or precheck_hint[:500],
                msg_type="warning",
                metadata={"project_id": session.project.id,
                          "session_id": session.session_id, "round": round_no},
            ))
    except Exception:
        logger.debug("precheck failed (non-fatal)", exc_info=True)
    return precheck_hint, precheck_fixable

def _maybe_rollback_on_regression(session, coder_result: str) -> bool:
    """If the latest round's score regressed vs the previous, roll the
    workspace back to the previous checkpoint. Returns True when a
    rollback actually happened.

    Heuristic: drop >= 15 points from previous best triggers rollback,
    but only if we have a checkpoint to roll back to.
    """
    try:
        prev_best = int(getattr(session, "_best_score", 0) or 0)
        new_score = int(getattr(session, "last_score", 0) or 0)
        if not prev_best or new_score >= prev_best - 15:
            session._best_score = max(prev_best, new_score)
            return False
        from kairos.tools.checkpoint import revert_to_last
        workspace = Path(getattr(session.project, "work_dir", None)
                         or getattr(session.project, "workspace", "")
                         or "")
        if not workspace:
            return False
        ok = revert_to_last(Path(workspace), session.round - 1)
        if ok:
            session._rollback_count = int(
                getattr(session, "_rollback_count", 0) or 0
            ) + 1
            session.history.append({
                "round": session.round,
                "rollback": True,
                "reason": f"score regressed {prev_best}->{new_score}",
                "plan": _plan_snapshot(session),
            })
        session._best_score = max(prev_best, new_score)
        return bool(ok)
    except Exception:
        logger.debug("regression rollback failed (non-fatal)", exc_info=True)
        return False

def _update_progress(session, review):
    """Update session progress counters after a Reviewer round.

    Counter semantics:
      - no_progress_count increments when the issue signature repeats
        verbatim. A brand-new signature resets the counter to 1 so that
        after exactly NO_PROGRESS_LIMIT rounds of identical issues the
        counter equals NO_PROGRESS_LIMIT and the gate fires the same
        round — not one round later.
      - infra_failure_streak counts consecutive rounds where the Reviewer
        could not grade (timeout, parse fail, tool limit). Resets whenever
        a real verdict comes back, and also clears no_progress so a
        recovered Reviewer does not inherit a "stuck" counter from before.
    """
    session.last_score = review.get("score", 0)
    session.last_approve = review.get("approve", False)
    infra_failure = review.get("_failure_mode") in ("infra_fail", "tool_limit", "parse_fail")
    sig = issues_signature(review.get("issues") or [])
    if infra_failure:
        session.infra_failure_streak += 1
        # Signature is unreliable on infra failures; reset so a recovered
        # Reviewer does not inherit a "stuck" counter from before.
        session.no_progress_count = 0
        session.last_issues_signature = None
    else:
        session.infra_failure_streak = 0
        if sig:
            if sig == session.last_issues_signature:
                session.no_progress_count += 1
            else:
                session.no_progress_count = 1
                session.last_issues_signature = sig
        else:
            session.no_progress_count = 0
            session.last_issues_signature = None
    session.score_window.append(session.last_score)
    if len(session.score_window) > STAGNATION_WINDOW:
        session.score_window.pop(0)

async def _check_gates(session, round_no, bus):
    """Evaluate termination gates. Returns the gate name or None.

    Order matters:
      1. approved — round reached the score/approval threshold with no
         CRITICAL issue. Always checked first; once approved the loop is
         done.
      2. cost_cap — token budget exhausted. Cheaper to stop than to
         keep hitting the API.
      3. time_cap — wall-clock budget exceeded (``session.started_at``
         vs the adaptive ``time_cap_s``, default 30 min).
      4. infra_streak — Reviewer kept failing to grade (timeout / parse
         fail / tool limit). Different from no_progress because the
         Coder is innocent; we just could not read its output.
      5. no_progress — exact same issue signature repeating; the Coder
         is stuck on the same failure mode. Fires at NO_PROGRESS_LIMIT.
      6. stagnation — score is flat near (but below) the approve
         threshold AND no_progress is small (we are plateauing, not
         looping on the same error). Requires score >= 60 so that
         genuinely stuck low-score rounds are caught by no_progress.
      7. safety_cap — hard round ceiling; the absolute backstop.

    Every return path also bumps the ``kairos_loop_rounds_total``
    Prometheus counter so dashboards can see how loops end over time.
    """
    from kairos.metrics import record_loop_round

    history = list(getattr(session, "history", []) or [])
    last_review = history[-1].get("review") if history else {}
    critical = any(
        issue.get("severity") == "CRITICAL"
        for issue in (last_review.get("issues") or [])
    ) if last_review else False
    if session.last_approve and session.last_score >= APPROVE_SCORE_THRESHOLD and not critical:
        await bus.publish(Message(
            sender="orchestrator", topic="loop.completed",
            content=f"Loop approved after {round_no} round(s), score={session.last_score}",
            msg_type="result",
            metadata={"project_id": session.project.id,
                      "session_id": session.session_id,
                      "score": session.last_score, "rounds": round_no},
        ))
        record_loop_round("approved")
        return "approved"
    # Adaptive caps: heavy tasks get doubled headroom (see gates.dynamic_caps).
    # Falls back to the constants when no caps were stashed on the session.
    caps = getattr(session, "caps", None) or {}
    token_cap = int(caps.get("token_cap") or COST_TOKEN_CAP)
    safety_cap = int(caps.get("safety_cap") or LOOP_SAFETY_CAP)
    if session.total_tokens_used >= token_cap:
        await bus.publish(Message(
            sender="orchestrator", topic="loop.cost_cap",
            content=f"Token budget exhausted ({session.total_tokens_used} >= {token_cap})",
            msg_type="warning",
            metadata={"project_id": session.project.id,
                      "session_id": session.session_id},
        ))
        record_loop_round("cost_cap")
        return "cost_cap"
    # Wall-clock cost cap: the loop must not run literally forever on a
    # slow-but-cheap task. Uses the adaptive time_cap_s (default 30 min;
    # doubled for heavy tasks via gates.dynamic_caps).
    time_cap_s = int(caps.get("time_cap_s") or COST_TIME_CAP_S)
    elapsed_s = time.time() - float(getattr(session, "started_at", time.time()))
    if elapsed_s >= time_cap_s:
        await bus.publish(Message(
            sender="orchestrator", topic="loop.time_cap",
            content=(
                f"Wall-clock budget exhausted ({elapsed_s:.0f}s "
                f">= {time_cap_s}s)"
            ),
            msg_type="warning",
            metadata={"project_id": session.project.id,
                      "session_id": session.session_id},
        ))
        record_loop_round("time_cap")
        return "time_cap"
    if session.infra_failure_streak >= INFRA_FAILURE_LIMIT:
        await bus.publish(Message(
            sender="orchestrator", topic="loop.infra_streak",
            content=f"Infra failure streak {session.infra_failure_streak} >= {INFRA_FAILURE_LIMIT}",
            msg_type="warning",
            metadata={"project_id": session.project.id,
                      "session_id": session.session_id},
        ))
        record_loop_round("infra_streak")
        return "infra_streak"
    if session.no_progress_count >= NO_PROGRESS_LIMIT:
        await bus.publish(Message(
            sender="orchestrator", topic="loop.no_progress",
            content=f"No-progress counter {session.no_progress_count} >= {NO_PROGRESS_LIMIT}",
            msg_type="warning",
            metadata={"project_id": session.project.id,
                      "session_id": session.session_id},
        ))
        record_loop_round("no_progress")
        return "no_progress"
    score_window = list(getattr(session, "score_window", []) or [])
    if (len(score_window) >= STAGNATION_WINDOW
            and score_window
            and (max(score_window) - min(score_window)) <= STAGNATION_TOLERANCE
            and score_window[-1] >= APPROVE_SCORE_THRESHOLD - 15
            and score_window[-1] < APPROVE_SCORE_THRESHOLD):
        await bus.publish(Message(
            sender="orchestrator", topic="loop.stagnation",
            content=(
                f"Score plateau near {score_window[-1]} for {STAGNATION_WINDOW} rounds; needs a new approach"
            ),
            msg_type="warning",
            metadata={"project_id": session.project.id,
                      "session_id": session.session_id,
                      "round": round_no},
        ))
        record_loop_round("stagnation")
        return "stagnation"
    if session.round >= safety_cap and not getattr(session, "_unbounded", False):
        await bus.publish(Message(
            sender="orchestrator", topic="loop.safety_cap",
            content=f"Round {session.round} reached safety cap {safety_cap}",
            msg_type="warning",
            metadata={"project_id": session.project.id,
                      "session_id": session.session_id,
                      "round": round_no},
        ))
        record_loop_round("safety_cap")
        return "safety_cap"
    return None

# ============================================================================
# Best-of-N + smart plan mode + round summary
# ============================================================================

_PASSED_RE = re.compile(r"(\d+)\s+passed", re.IGNORECASE)
_FAILED_RE = re.compile(r"(\d+)\s+(?:failed|error(?:s)?\b)", re.IGNORECASE)
_ALL_GREEN_RE = re.compile(
    r"all\s+tests?\s+pass(?:ed)?|exit\s*code\s*:?\s*0\b|\bok\b\s*\(", re.IGNORECASE
)


def _objective_signal(coder_text: str) -> int:
    """Extract an objective execution signal from a Coder round's output.

    Self-reported CONFIDENCE is poorly calibrated, so best-of-N also
    looks for real evidence: test-suite output ("12 passed", "3 failed"),
    all-green phrases, or exit-code-0 mentions.

    Semantics: any reported test failure is a strong negative signal —
    a candidate that shows "2 failed, 10 passed" must not outrank a
    clean one just because it also passed some tests. Returns a signed
    int; 0 means no signal at all.
    """
    if not coder_text:
        return 0
    tail = coder_text[-4000:]
    m = _FAILED_RE.search(tail)
    if m:
        try:
            failed = min(int(m.group(1)), 50)
        except (TypeError, ValueError):
            failed = 1
        # "0 failed" / "0 errors" (common in jest "10 passed, 0 failed")
        # is NOT a failure — only penalise an actual non-zero count.
        if failed > 0:
            return -(failed * 5 + 25)
    signal = 0
    m = _PASSED_RE.search(tail)
    if m:
        try:
            signal += min(int(m.group(1)), 50) * 2
        except (TypeError, ValueError):
            pass
    if _ALL_GREEN_RE.search(tail):
        signal += 15
    return signal


async def _best_of_n_attempts(session, requirement, round_no, n, bus):
    """Run the Coder N times in parallel and pick the strongest attempt.

    Ranking signal (in order):
      1. Objective execution evidence parsed from each attempt's output
         (tests passed / failed, exit code 0) — real beats self-reported.
      2. Self-reported ``CONFIDENCE: 0-100`` as a tie-breaker.
      3. Attempt order (earlier wins ties) for determinism.

    No Reviewer calls — the real Reviewer runs after best-of-N picks a
    winner. Falls back to single-attempt mode if n<=1 or everything
    fails to spawn.
    """
    if n <= 1 or not hasattr(session, "coder"):
        coder_result = await _run_coder_round(session, requirement, round_no)
        return coder_result, 0
    try:
        tasks = []
        for _ in range(n):
            try:
                # Fork the Coder per attempt so each worker has an isolated
                # memory + its own lock — otherwise N runs share one agent
                # (fake "parallel" + cross-attempt context pollution).
                worker = session.coder.fork()
            except Exception:
                worker = session.coder  # fallback: old shared behavior
            tasks.append(asyncio.create_task(
                _run_coder_round(session, requirement, round_no, coder=worker)
            ))
        results = await asyncio.gather(*tasks, return_exceptions=True)
    except Exception:
        logger.debug("best-of-N spawn failed, using single attempt", exc_info=True)
        coder_result = await _run_coder_round(session, requirement, round_no)
        return coder_result, 0
    candidates: List[Tuple[int, int, str]] = []
    for idx, r in enumerate(results):
        if isinstance(r, Exception):
            logger.debug("best-of-N attempt %d raised: %s", idx, r)
            continue
        text = r if isinstance(r, str) else str(r or "")
        score = _parse_self_confidence(text)
        candidates.append((score, idx, text))
    if not candidates:
        first = results[0] if results else ""
        text = first if isinstance(first, str) else str(first or "")
        return text, 0
    candidates.sort(
        key=lambda item: (-_objective_signal(item[2]), -item[0], item[1])
    )
    best_score, _, best_text = candidates[0]
    try:
        await bus.publish(Message(
            sender="orchestrator", topic="loop.best_of_n_pick",
            content=(
                f"Picked attempt {candidates[0][1]+1}/{n} "
                f"(evidence={_objective_signal(best_text)}, self-confidence={best_score})"
            ),
            msg_type="text",
            metadata={"project_id": session.project.id,
                      "session_id": session.session_id,
                      "round": round_no,
                      "best_of_n": n,
                      "candidates": [
                          {"idx": idx, "self_score": s,
                           "evidence": _objective_signal(t)}
                          for s, idx, t in candidates
                      ]},
        ))
    except Exception:
        # Non-fatal: the pick and the returned text are already decided above;
        # only the UI notice is lost. Match the file's convention for a failed
        # best-effort publish and keep the full traceback. Access ids via
        # getattr so a malformed session cannot turn this swallow into a raise.
        logger.debug("best-of-N: failed to publish pick for project=%s "
                     "session=%s (non-fatal)",
                     getattr(getattr(session, "project", None), "id", None),
                     getattr(session, "session_id", None), exc_info=True)
    return best_text, best_score

def _parse_self_confidence(coder_text: str) -> int:
    """Pull a 0-100 confidence score from the Coder tail if present.

    Format the Coder prompt teaches:
        CONFIDENCE: 78
        RISK: low
    Anything missing or unparseable -> 0 (neutral). The Coder is not graded
    on this; it is a soft signal so best-of-N can break ties.
    """
    if not coder_text:
        return 0
    tail = coder_text[-1200:]
    m = re.search(r"CONFIDENCE\s*[:=]\s*(\d{1,3})", tail, re.IGNORECASE)
    if not m:
        return 0
    try:
        val = int(m.group(1))
    except (TypeError, ValueError):
        return 0
    return max(0, min(100, val))

def _is_trivial_requirement(requirement: str) -> bool:
    """Heuristic: a requirement is "trivial" when it is small, single-file,
    and has no architectural keywords. Plan mode adds latency for trivial
    tasks; we auto-approve those.
    
    Respects the PLAN_DISABLE_AUTO_APPROVE setting - when True, no plans
    are auto-approved regardless of size.
    """
    if PLAN_DISABLE_AUTO_APPROVE:
        return False
        
    if not requirement:
        return True
    text = requirement.strip()
    if len(text) <= 200 and "\n\n" not in text:
        return True
    lowered = text.lower()
    heavy_signals = (
        "architecture", "refactor", "migrate", "rewrite",
        "redesign", "multi-file",
    )
    if any(sig in lowered for sig in heavy_signals):
        return False
    file_path_count = sum(
        1 for line in text.splitlines() if "`" in line and "." in line
    )
    if file_path_count >= 3:
        return False
    return len(text) <= 600

def should_auto_approve_plan(requirement: str) -> bool:
    """Public predicate so the orchestrator can call this before launch."""
    return _is_trivial_requirement(requirement)


# ============================================================================
# Review calibration — bind correctness to real test evidence
# ============================================================================


def _calibrate_review(review: Any, require_evidence: bool) -> Any:
    """Enforce "no test evidence, no approval" on a Reviewer verdict.

    When ``require_evidence`` is on (loop_config.require_test_evidence)
    and the Reviewer did not report running any test command
    (``tests_evidence.ran`` falsy), the verdict is downgraded so it can
    never approve: approve is forced False, the score is clamped to 84
    (below the 85 approval bar), and a MAJOR issue with a concrete fix
    instruction is injected. Self-reported scores without execution
    evidence are exactly the failure mode this guards against.

    Only mutates the review when calibration actually fires, so
    existing verdict shapes and tests are untouched by default.
    """
    if not require_evidence or not isinstance(review, dict):
        return review
    # R38.7: the simplified bug-only Reviewer is not a test runner — it may
    # run tests to check a doubt, but it is never required to. Demanding
    # tests_evidence from it would clamp every "no bugs" verdict below the
    # approval bar, so the loop could never finish. Skip calibration for it.
    if review.get("_simple_bug_review"):
        return review
    # Parallel multi-reviewer merge has no single tests_evidence field
    # (each sub-verdict lives in _per_reviewer). Multiple independent
    # reviewers IS the stronger evidence, so skip calibration here
    # rather than wrongly downgrading a merged vote.
    if isinstance(review.get("_per_reviewer"), dict):
        return review
    evidence = review.get("tests_evidence")
    ran = bool(evidence.get("ran")) if isinstance(evidence, dict) else False
    if ran:
        return review
    score = review.get("score")
    if isinstance(score, (int, float)):
        review["score"] = min(int(score), 84)
    if review.get("approve"):
        review["approve"] = False
    calib = review.get("_calibration")
    if not isinstance(calib, dict):
        calib = {}
        review["_calibration"] = calib
    calib["missing_test_evidence"] = True
    issues = review.get("issues")
    if not isinstance(issues, list):
        issues = []
        review["issues"] = issues
    issues.append({
        "category": "correctness",
        "severity": "MAJOR",
        "file": "",
        "line": 0,
        "_injected": True,
        "description": (
            "No test evidence: the Reviewer verdict does not report "
            "running any test command this round."
        ),
        "fix_instruction": (
            "Run the project's test suite (pytest / npm test / etc.) and "
            "attach the real result before approval can be considered."
        ),
    })
    return review


def _record_plan_deviation(session) -> None:
    """Persist plan-vs-actual deviation at loop end into MemoryKB.

    Closes the planning feedback loop: when a future task plans
    similarly, the deviation note ("these todos never finished") is
    available to recall, so the agent calibrates how much it commits
    to. Best-effort — never raises.
    """
    try:
        plan = getattr(session, "plan_todos", None)
        if plan is None or plan.is_empty:
            return
        from kairos.loop.plan import plan_deviation_report
        rep = plan_deviation_report(plan)
        if rep["completion"] >= 0.999 and not rep["pending"]:
            return
        from kairos.memory_kb import MemoryKB, resolve_storage_path
        sid = str(getattr(session, "session_id", "") or "")
        project = getattr(session, "project", None)
        project_dir = (getattr(project, "work_dir", "")
                       or getattr(project, "workspace", ""))
        if project_dir:
            kb = MemoryKB(project_dir=project_dir)
        else:
            # No project directory on the session: this write cannot land where
            # the agent reads, so say so rather than silently writing elsewhere.
            kb = MemoryKB()
            logger.warning(
                "plan deviation memory: session %s has no project dir; "
                "writing to the default store %s — the project agent will "
                "NOT see this entry", sid, resolve_storage_path())
        key = (
            f"plan-deviation:{getattr(session.project, 'id', 'p')}"
            f":{sid[:8]}"
        )
        kb.remember(
            key,
            {
                "pending": rep["pending"],
                "completion": rep["completion"],
                "rounds": int(getattr(session, "round", 0) or 0),
            },
            scope="project",
            tags=("plan-deviation", "auto"),
        )
    except Exception:
        logger.debug("plan deviation write failed (non-fatal)", exc_info=True)

def _build_round_summary(session, coder_result: str, review: dict, round_no: int) -> str:
    """One-paragraph round digest for the UI / loop_history table.

    Captures: outcome, score, top issues, files-touched signal. Designed
    to be cheap to display and easy to grep in cross-loop memory.
    """
    parts = []
    if review.get("approve"):
        parts.append(f"APPROVED (score={review.get('score', 0)})")
    else:
        parts.append(f"rejected (score={review.get('score', 0)})")
    issues = review.get("issues") or []
    if issues:
        top = issues[:3]
        joined = "; ".join(
            f"{i.get('severity','?')}:{i.get('file','?')}:{i.get('description','')[:60]}"
            for i in top
        )
        parts.append(f"top issues: {joined}")
    if session.history and len(session.history) >= 2:
        prev = session.history[-2]["review"] if len(session.history) >= 2 else {}
        prev_score = prev.get("score", 0) or 0
        delta = (review.get("score", 0) or 0) - prev_score
        if delta:
            parts.append(f"score delta={delta:+d}")
    summary = (review.get("summary") or "").strip()
    if summary:
        parts.append(f"summary: {summary[:200]}")
    return " | ".join(parts)

async def _maybe_auto_approve_plan(session, round_no, bus, requirement: str):
    """If the user has not engaged plan mode AND the requirement is
    trivial, mark the plan as auto-approved so the loop skips the
    user-blocking plan wait. Emits a message so the UI can show
    "auto-approved" instead of pending.
    """
    if session.plan_completed or session.plan_decision:
        return False
    if not _is_trivial_requirement(requirement):
        return False
    session.plan_decision = "approve"
    session.plan_pending = False
    session.plan_completed = True
    try:
        await bus.publish(Message(
            sender="orchestrator", topic="loop.plan_auto_approved",
            content="Plan auto-approved (trivial requirement detected).",
            msg_type="result",
            metadata={"project_id": session.project.id,
                      "session_id": session.session_id,
                      "round": round_no},
        ))
    except Exception:
        # Non-fatal: session.plan_* was already committed above; only the UI
        # notice is lost. Match the file's convention for a failed best-effort
        # publish and keep the full traceback. Access ids via getattr so a
        # malformed session cannot turn this swallow into a raise.
        logger.debug("auto-approve: failed to publish notice for project=%s "
                     "session=%s (non-fatal)",
                     getattr(getattr(session, "project", None), "id", None),
                     getattr(session, "session_id", None), exc_info=True)
    return True

async def run_loop(session, requirement, *, unbounded: bool = False):
    """Run the Coder <-> Reviewer loop until approval, stagnation, or stop.

    Parameters
    ----------
    session : LoopSession
        The session to drive. The loop mutates ``session.round``,
        ``session.history``, etc. in place.
    requirement : str
        The user's request (already prepended with any reference
        / preferences / memory blocks by the orchestrator).
    unbounded : bool, default False
        When True, the ``LOOP_SAFETY_CAP`` hard ceiling is removed
        and the loop runs until the user stops it, the Coder
        reports completion, or the Reviewer approves. Use for
        new-project bootstraps where the cap is unhelpful — the
        developer explicitly wants the loop to keep going until
        they hit Stop.

        Defaults to False so the existing safety guarantee
        (a stuck loop can never run forever) is preserved.
    """
    bus = session.message_bus
    # Round 37: stash the unbounded flag on the session so the
    # per-round safety check sees it.
    session._unbounded = bool(unbounded)
    # Age out auto-promoted never-rules before the first round reads them.
    # Without this a rule learned once lives forever: the project's
    # "Never:" block only ever grew, and a rule that stopped being true
    # kept suppressing the obvious fix. A rule that IS still true comes
    # back by itself — the streak counter re-promotes it after 3 rounds.
    try:
        expired = session.persistence.expire_stale_preferences(
            session.project.id, max_age_days=30, kinds=["never"])
        if expired:
            logger.info("loop: expired %d stale never-rule(s) for %s",
                        expired, session.project.id)
        session.persistence.prune_issue_streaks(session.project.id,
                                                older_than_days=60)
    except Exception:
        logger.debug("loop: preference expiry failed (non-fatal)", exc_info=True)
    # Adaptive caps: size the loop's safety/token ceilings from the
    # requirement itself so heavy tasks get headroom while trivial
    # ones keep the conservative defaults.
    try:
        session.caps = dynamic_caps(requirement)
    except Exception:
        logger.debug("dynamic caps failed (non-fatal)", exc_info=True)
    # Round 11: attach a Plan tracker to the Coder so its
    # `write_todos` tool calls are intercepted and the structured
    # plan rides along into the next round's system prompt.
    try:
        from kairos.loop.plan import Plan
        if getattr(session, "plan_todos", None) is None:
            session.plan_todos = Plan()
        if getattr(session, "coder", None) is not None:
            session.coder.plan_tracker = session.plan_todos
    except Exception:
        logger.debug("plan_tracker attach failed (non-fatal)", exc_info=True)
    history_digest = load_history_digest(session.persistence, session.project.id)
    if history_digest:
        requirement = history_digest + "\n\nCurrent requirement:\n" + requirement
        await bus.publish(Message(
            sender="orchestrator", topic="loop.history_loaded",
            content=f"Loaded {len(history_digest)} chars of cross-loop history",
            msg_type="text",
            metadata={"project_id": session.project.id,
                      "session_id": session.session_id,
                      "history_chars": len(history_digest)},
        ))
    await bus.publish(Message(
        sender="orchestrator", topic="loop.started",
        content=f"Loop started for project {session.project.id}",
        msg_type="result",
        metadata={"project_id": session.project.id, "session_id": session.session_id},
    ))

    # Round 5: fire SessionStart hooks. Best-effort — failures
    # never block the loop from running.
    try:
        await _fire_session_lifecycle_hooks(
            session, "start", requirement=requirement,
        )
    except Exception:
        logger.debug("SessionStart hooks failed (non-fatal)", exc_info=True)

    try:
        # Round 37: the safety cap is skipped in unbounded mode.
        # Adaptive: the cap itself comes from dynamic_caps (stashed
        # on session.caps) instead of the raw constant.
        loop_caps = getattr(session, "caps", None) or {}
        effective_safety_cap = int(loop_caps.get("safety_cap") or LOOP_SAFETY_CAP)
        cap_check = (
            lambda: session.round < effective_safety_cap
            if not getattr(session, "_unbounded", False)
            else True
        )
        while not session.user_stopped and cap_check():
            session.round += 1
            round_no = session.round
            # Context governance between rounds.
            #
            # This block used to call kairos.compaction.maybe_compact() with a
            # signature that does not exist ("rounds=", unpacked into two
            # values) and then discard the result — so it raised TypeError on
            # every call, got swallowed by the except below, and never
            # compacted anything. The agent owns context governance now; its
            # return value says whether anything actually changed.
            try:
                if (session.coder and
                        round_no % 10 == 0 and
                        hasattr(session.coder, "compact_now") and
                        len(getattr(session.coder, "_memory", None) or []) > 30):
                    if await session.coder.compact_now(f"round {round_no}"):
                        logger.info("context compacted at round %d", round_no)
            except Exception as exc:
                logger.debug("compaction skipped: %s", exc)
            try:
                from kairos.tools.cache import clear_round
                clear_round()
            except Exception:
                pass
            # Auto-approve trivial plans so trivial tasks do not block on the user.
            try:
                await _maybe_auto_approve_plan(session, round_no, bus, requirement)
            except Exception:
                logger.debug("plan auto-approve failed (non-fatal)", exc_info=True)
            needs_plan = (
                not session.plan_completed
                and (
                    (getattr(session, "plan_pending", False)
                     and getattr(session, "plan_event", None) is not None)
                    or getattr(session, "plan_decision", None) == "reject"
                )
            )
            if needs_plan:
                _ = await _run_coder_round(session, requirement, round_no, plan_mode=True)
                if session.user_stopped:
                    break
            decision = await _wait_for_plan_decision(session, round_no, bus)
            if decision in ("timeout", "reject"):
                return
            if not session.original_requirement:
                session.original_requirement = requirement
            # Loop convergence: round 1 keeps the raw requirement; every
            # later round folds the PREVIOUS round's Reviewer verdict
            # (issues + precheck hint + self-debug block) into the Coder's
            # description via build_next_prompt. Before this the prompt was
            # built but never used, so the Coder saw the identical
            # requirement every round and the loop could not converge.
            coder_description, feedback_source = _effective_coder_description(
                session, requirement, round_no,
            )
            try:
                session.last_coder_prompt_source = feedback_source
            except Exception:
                pass
            if feedback_source != "review_feedback":
                logger.info(
                    "round %s: Coder prompt source=%s (review feedback not applied)",
                    round_no, feedback_source,
                )
            # Best-of-N: spawn multiple Coders in parallel, pick highest-confidence winner.
            best_of_n = max(1, min(int(getattr(session, "best_of_n", 1) or 1), 5))
            if best_of_n > 1:
                coder_result, _self_score = await _best_of_n_attempts(
                    session, coder_description, round_no, best_of_n, bus,
                )
            else:
                coder_result = await _run_coder_round(session, coder_description, round_no)
            if session.user_stopped:
                break
            try:
                coder_text = coder_result if isinstance(coder_result, str) else str(coder_result or "")
                _account_round_tokens(session, session.coder, coder_text)
            except Exception:
                logger.debug("coder token accounting failed", exc_info=True)
            # Guard: a Coder that returns *no output* (e.g. it timed out)
            # must not be graded as if it produced a diff. Count it as an
            # infra failure (so the infra_streak gate can react) and give the
            # Reviewer an explicit "nothing to review" marker instead of "".
            if not (coder_text or "").strip():
                session.infra_failure_streak = getattr(session, "infra_failure_streak", 0) + 1
                coder_result = (
                    "```\n[Coder returned no output this round (likely a timeout).\n"
                    "Nothing was produced to review.]\n```"
                )
            workspace = Path(getattr(session.project, "work_dir", None)
                             or getattr(session.project, "workspace", "") or "")
            precheck_hint, precheck_fixable = await _run_precheck(session, workspace, round_no, bus)
            if getattr(session, "specialist_reviewers", None):
                from kairos.loop import review_loop as _rl_mod
                review = await _rl_mod._run_reviewers_parallel(session, coder_result, round_no)
            else:
                from kairos.loop import review_loop as _rl_mod
                review = await _rl_mod._run_reviewer_round(session, coder_result, round_no, precheck_hint=precheck_hint)
            try:
                reviewer_text = json.dumps(review, ensure_ascii=False) if isinstance(review, dict) else str(review or "")
                _account_round_tokens(session, session.reviewer, reviewer_text)
            except Exception:
                logger.debug("reviewer token accounting failed", exc_info=True)
            if session.user_stopped:
                break
            # Calibration: when test evidence is required, a verdict
            # without real test runs can never approve.
            _calibrate_review(review, bool(getattr(session, "require_test_evidence", False)))
            review["_precheck_hint"] = precheck_hint
            review["_precheck_fixable"] = precheck_fixable
            try:
                review["_round_summary"] = _build_round_summary(
                    session, coder_result, review, round_no
                )
            except Exception:
                logger.debug("round summary build failed (non-fatal)", exc_info=True)
            _update_progress(session, review)
            session.history.append({
                "round": round_no,
                "review": review,
                "coder": coder_result[:2000],
                "plan": _plan_snapshot(session),
            })
            if len(session.history) > MAX_SESSION_HISTORY_ROUNDS:
                # Bounded tail; keep the newest entries the digest and the
                # stagnation window actually read.
                dropped = len(session.history) - MAX_SESSION_HISTORY_ROUNDS
                del session.history[:dropped]
                logger.debug(
                    "trimmed %d old history entries (project=%s)",
                    dropped, getattr(session.project, "id", ""),
                )

            # ---- Memory writes: persist this round's digest + record
            # working-fix patterns so the next round can short-circuit
            # similar failures. All best-effort; never break the loop.
            try:
                pid = session.project.id
                sid = session.session_id
                persistence = getattr(session, "persistence", None)
                if persistence is not None:
                    # Save review comments so the next Coder prompt sees them.
                    try:
                        from kairos.review.comments import verdict_to_comments
                        comments = verdict_to_comments(review, project_id=pid, round_no=round_no)
                        if comments:
                            persistence.save_review_comments(pid, round_no, comments)
                    except Exception as exc:
                        _record_loop_failure(session, "memory.save_review_comments", exc)
                    # Mirror the round into the FTS index so the next
                    # memory block can find it by keyword.
                    try:
                        issues_text = "; ".join(
                            (i.get("description") or "")
                            for i in (review.get("issues") or [])
                        )[:1500]
                        persistence.index_loop_round(
                            pid, sid, round_no,
                            coder_summary=(coder_result or "")[:400],
                            review_summary=(review.get("summary") or "")[:400],
                            issues_text=issues_text,
                        )
                    except Exception as exc:
                        _record_loop_failure(session, "memory.index_loop_round", exc)
                    # Persist the round digest itself. The table, its loaders,
                    # the UI endpoints and the FTS mirror all existed, but no
                    # production code path wrote the row — so round history was
                    # lost on restart and the Gate Report had no source. Written
                    # inside the same best-effort block as its neighbours.
                    try:
                        persistence.save_loop_round(
                            pid, sid, round_no, coder_result or "", review,
                        )
                    except Exception as exc:
                        _record_loop_failure(session, "memory.save_loop_round", exc)
                    # Working-fix: only on a fail -> pass transition.
                    try:
                        from kairos.memory.growth import maybe_record_working_fix
                        prior_review = (session.history[-2]["review"]
                                        if len(session.history) >= 2 else None)
                        maybe_record_working_fix(
                            persistence, pid, prior_review, review, coder_result,
                        )
                    except Exception as exc:
                        _record_loop_failure(session, "memory.maybe_record_working_fix", exc)
                    # Promote repeated-issue categories to a never-rule.
                    #
                    # "Repeated" used to be a lie: the promoter was handed a
                    # hardcoded `consecutive_count=3` against a threshold of 3,
                    # so every issue in the first review that mentioned it
                    # cleared the bar and became a permanent project
                    # prohibition. The agent then got more conservative with
                    # every round it ran. The count now comes from
                    # `issue_streaks`, which is bumped here and reset for every
                    # signature that did NOT appear in this round — so only
                    # genuinely consecutive recurrences promote.
                    try:
                        from kairos.memory.growth import auto_promote_failure_to_preference
                        from kairos.memory.retrieval import failure_signature
                        try:
                            review_conf = float(review.get("_confidence") or 0.5)
                        except (TypeError, ValueError):
                            review_conf = 0.5
                        seen: list[str] = []
                        for issue in (review.get("issues") or [])[:5]:
                            if not isinstance(issue, dict):
                                continue
                            signature = failure_signature(issue)
                            if not signature:
                                continue
                            seen.append(signature)
                            streak = persistence.bump_issue_streak(
                                pid, signature, round_no)
                            auto_promote_failure_to_preference(
                                persistence, pid, issue,
                                consecutive_count=streak, threshold=3,
                                confidence=review_conf,
                            )
                        # An issue that skipped a round is no longer
                        # "consecutive" — start it over.
                        persistence.reset_issue_streaks(pid, keep=seen)
                    except Exception as exc:
                        _record_loop_failure(session, "memory.auto_promote", exc)
                    # Promote CRITICAL/MAJOR issues into the global KB.
                    try:
                        from kairos.memory.growth import record_global_insights_from_review
                        record_global_insights_from_review(persistence, pid, review)
                    except Exception as exc:
                        _record_loop_failure(session, "memory.global_insights", exc)
            except Exception as exc:
                _record_loop_failure(session, "memory.round_end", exc)

            try:
                # git reset --hard + log run blocking subprocess; do it off
                # the event loop.
                if await asyncio.to_thread(_maybe_rollback_on_regression, session, coder_result):
                    await bus.publish(Message(
                        sender="orchestrator", topic="loop.regression_rollback",
                        content="Score regressed; workspace rolled back to last known-good checkpoint",
                        msg_type="warning",
                        metadata={"project_id": session.project.id,
                                  "session_id": session.session_id,
                                  "round": round_no},
                    ))
            except Exception:
                logger.debug("regression check failed (non-fatal)", exc_info=True)
            try:
                # Run the checkpoint's git commands off the event loop
                # (they use blocking subprocess.run up to 30s per call).
                await asyncio.to_thread(
                    _auto_checkpoint, session, round_no,
                    session.last_score, session.last_approve,
                    review.get("summary", ""),
                )
            except Exception as exc:
                _record_loop_failure(session, "checkpoint.auto", exc)
            gate = await _check_gates(session, round_no, bus)
            if gate:
                # Planning feedback loop: record what the plan
                # promised vs what actually finished.
                _record_plan_deviation(session)
                # Best-effort Coder self-reflection. The loop is already
                # over; failure here must not crash the orchestrator.
                try:
                    await _run_loop_reflection(session, gate, round_no, bus)
                except Exception:
                    logger.debug("post-loop reflection failed (non-fatal)", exc_info=True)
                # Round 5: fire SessionEnd hooks (mirrors SessionStart).
                try:
                    await _fire_session_lifecycle_hooks(
                        session, "end", outcome=gate,
                    )
                except Exception:
                    logger.debug("SessionEnd hooks failed (non-fatal)", exc_info=True)
                await _summarize_loop_telemetry(session, bus)
                return
        _record_plan_deviation(session)
        await _summarize_loop_telemetry(session, bus)
        await bus.publish(Message(
            sender="orchestrator", topic="loop.finished",
            content=f"Loop finished after {session.round} round(s)",
            msg_type="result",
            metadata={"project_id": session.project.id, "session_id": session.session_id},
        ))
    except Exception as e:
        logger.exception("run_loop crashed")
        await bus.publish(Message(
            sender="orchestrator", topic="loop.error",
            content=f"Loop crashed: {e}",
            msg_type="error",
            metadata={"project_id": session.project.id, "session_id": session.session_id},
        ))


# R38.6.4 packaging: lazy import so PyInstaller onefile
# can resolve this module (eager top-level imports trip
# the bootloader when --collect-submodules misses the
# symbol).
def __getattr__(name):
    if name in ['AgentTask']:
        import kairos.agents.base as _m
        return getattr(_m, name)
    raise AttributeError(f'module {__name__!r} has no attribute {name!r}')
