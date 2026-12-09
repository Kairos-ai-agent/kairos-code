"""Loop start / skeleton, plan, stats, skills, ask, loop, messages,
settings, data policy, read scope, cost, health and loop-parameter
routes (``api.routes.projects`` split).

Source lines 214-384 (``/start`` + skeleton routes; the skeleton
helper itself lives in ``projects_common``) and 993-1935 of the
former single ``projects.py``.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path

from fastapi import APIRouter, HTTPException, Query

from kairos.loop.review_loop import _loop_health_score
from .projects_common import (AskAnswerRequest, BestOfNRequest,
                              StartLoopRequest, _orch, _project_root,
                              _start_skeleton_task,
                              attachment_prompt_block)

logger = logging.getLogger(__name__)

router = APIRouter()


@router.post("/{project_id}/start")
async def start_loop(project_id: str, request: "StartLoopRequest"):
    """Start the Coder <-> Reviewer loop. Returns immediately; the loop
    runs in the background and emits progress over the WebSocket.

    General-skeleton routing: a caller may declare the task non-code via
    ``kind`` / ``workspace_kind`` (or the workspace may positively look like a
    document set). Such a request runs on the domain-neutral skeleton
    (``kairos.skeleton``) and its structured ``Verdict`` is returned *and*
    persisted to the run record. Absent that signal the request goes to the
    loop exactly as before -- the router's default is the loop.
    """
    project = _orch().get_project(project_id)
    if not project:
        raise HTTPException(status_code=404, detail=f"Project not found: {project_id}")
    if project.loop_task and not project.loop_task.done():
        raise HTTPException(status_code=409, detail="A loop is already running for this project")
    # R38.7: attachments ride along with the requirement the same way they do
    # for /chat — the Coder reads them through its normal file tools.
    requirement = request.requirement or ""
    block = attachment_prompt_block(_project_root(project), request.attachments)
    if block:
        requirement = f"{requirement}\n\n{block}" if requirement.strip() else block
    # Decide the path. Pure read (a workspace scan); it never mutates the
    # request. A code task (an explicit kind, a coding-intent requirement, or a
    # code-looking workspace) resolves to the loop, and an undecided task now
    # resolves to the general lane -- KAIROS_ROUTE_DEFAULT=loop restores the
    # old loop default.
    #
    # Note the attachment block above is folded in *before* the route decision,
    # so an attachment-bearing /start is routed on the block text as well. That
    # is deliberate: /start is the explicit "do this task" button, and its
    # folded block ("用户上传了以下文件 ...") reads as coding intent, which is
    # the right lane for a user who just pressed start. /chat does the opposite
    # on purpose -- it routes on the user's own words and folds the block only
    # inside the lane (see _chat_on_general_lane), because a chat turn that
    # merely carries a file is still a chat turn.
    from kairos.task_router import route_task
    decision = route_task(
        explicit_kind=(request.kind or request.workspace_kind or ""),
        workspace=_project_root(project),
        requirement=requirement,
    )
    if decision.uses_skeleton:
        return _start_skeleton_task(project_id, project, requirement, decision)
    try:
        session_id = await _orch().start_loop(project_id, requirement)
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
    return {"status": "started", "project_id": project_id,
            "session_id": session_id, "message": requirement}


@router.get("/{project_id}/skeleton")
async def get_skeleton_state(project_id: str):
    """Read the routed skeleton run's live state / result (cf. ``GET /loop``).

    ``running`` is true until the background task finishes; once the terminal
    ``skeleton.ended`` event has fired the status is ``done`` / ``failed`` /
    ``stopped`` and the response carries the structured ``Verdict`` (its
    per-criterion ``evidence``) the verifier produced.
    """
    project = _orch().get_project(project_id)
    if not project:
        raise HTTPException(status_code=404, detail=f"Project not found: {project_id}")
    from kairos.skeleton.runner import read_skeleton_state
    # Prefer live state; fall back to the newest persisted run so a *finished*
    # run survives a backend restart (the read is read-only).
    state = read_skeleton_state(project, root=_project_root(project))
    if state is None:
        return {"running": False, "status": "none", "project_id": project_id}
    state["project_id"] = project_id
    return state


@router.post("/{project_id}/skeleton/stop")
async def stop_skeleton(project_id: str):
    """User-initiated stop of a running skeleton run.

    Mirrors ``POST /{project_id}/stop`` for the loop: cancels the background
    task so Stop takes effect immediately, and the done-callback stamps the
    terminal ``stopped`` status and publishes ``skeleton.ended`` (so the UI
    never stays on 运行中).
    """
    project = _orch().get_project(project_id)
    if not project:
        raise HTTPException(status_code=404, detail=f"Project not found: {project_id}")
    from kairos.skeleton.runner import stop_skeleton_run
    stopped = stop_skeleton_run(project)
    return {"status": "stopping" if stopped else "no_skeleton_running",
            "project_id": project_id}


@router.get("/{project_id}/plan")
async def get_plan(project_id: str):
    """Get the Coder'"'"'s draft plan waiting for user approval (if any)."""
    project = _orch().get_project(project_id)
    if not project:
        raise HTTPException(status_code=404, detail=f"Project not found: {project_id}")
    plan = _orch().get_plan(project_id)
    if plan is None:
        return {"pending": False, "text": "", "decision": None, "round": 0}
    return plan


# ---------------------------------------------------------------------------
# Loop stats card  (web/src/pages/Loop.tsx `interface Stats`)
# ---------------------------------------------------------------------------


@router.get("/{project_id}/stats")
async def get_project_stats(project_id: str):
    """Score / token / counter stats for the Loop page's Stats card.

    Contract: ``web/src/pages/Loop.tsx`` ``interface Stats`` — every field is
    present, because the card is gated by ``{stats && ...}`` and renders
    nothing when the whole object is missing.

    Every value comes from the live in-memory ``LoopSession``
    (``kairos/loop/review_loop.py``):

      * ``running``              ← ``project.loop_task``
      * ``rounds``               ← ``session.history`` mapped (see below)
      * ``score_window``         ← ``session.score_window``
      * ``total_tokens_used``    ← ``session.total_tokens_used``
      * ``approximate_cost_usd`` ← **always 0.0**. The cost ledger
        (``kairos/cost.py``) records one entry per LLM call but does not tag
        the entry with a project id, so a truthful *per-project* cost cannot
        be derived. We return the documented sentinel ``0.0`` rather than
        invent a number; the card renders ``0.0000``.
      * ``infra_failure_streak`` ← ``session.infra_failure_streak``
      * ``no_progress_count``    ← ``session.no_progress_count``

    ``history`` → ``rounds`` mapping: a normal round row is
    ``{round, review, coder, plan}`` (kairos/loop/loop_runner.py) and we
    surface ``review``'s ``score`` / ``approve`` / ``issues`` (count) /
    ``summary``. A row may instead be a regression-rollback note
    ``{round, rollback, reason, plan}`` — a rollback is **not** a review, so
    it is skipped and never emitted as ``approve=False`` (which would paint a
    red bar the Reviewer never gave). ``ts`` has no in-memory source (history
    rows carry no timestamp), so it is ``0.0`` — the frontend never reads it
    (the card uses round/score/approve/issues only).

    No loop session → **404**: the frontend's ``.catch(() => null)`` then
    leaves the card hidden, exactly as today. An all-zero card would be a
    misleading "0 issues, 0 rounds" render.
    """
    project = _orch().get_project(project_id)
    if not project:
        raise HTTPException(status_code=404,
                            detail=f"Project not found: {project_id}")
    session = getattr(project, "loop_session", None)
    if not session:
        raise HTTPException(
            status_code=404,
            detail=f"No loop session for project: {project_id}")

    rounds = []
    for row in getattr(session, "history", None) or []:
        if not isinstance(row, dict):
            continue
        if row.get("rollback"):
            # Regression rollback note, not a review round: skip it so it is
            # never mistaken for an approve=False verdict.
            continue
        review = row.get("review")
        if not isinstance(review, dict):
            continue  # nothing the Reviewer produced — nothing to chart
        issues = review.get("issues") or []
        rounds.append({
            "round": int(row.get("round", 0) or 0),
            "score": int(review.get("score", 0) or 0),
            "approve": bool(review.get("approve", False)),
            "issues": len(issues) if isinstance(issues, list) else 0,
            "summary": str(review.get("summary") or ""),
            "ts": 0.0,  # not tracked on the in-memory history row
        })

    return {
        "running": bool(getattr(project, "loop_task", None)
                        and not project.loop_task.done()),
        "rounds": rounds,
        "score_window": list(getattr(session, "score_window", None) or []),
        "total_tokens_used": int(getattr(session, "total_tokens_used", 0) or 0),
        "approximate_cost_usd": 0.0,
        "infra_failure_streak": int(
            getattr(session, "infra_failure_streak", 0) or 0),
        "no_progress_count": int(getattr(session, "no_progress_count", 0) or 0),
    }


# ---------------------------------------------------------------------------
# Plan visualization  (web/src/pages/Loop.tsx `interface PlanViz`)
# ---------------------------------------------------------------------------

# Bounds for the embedded file tree: a large repo must never yield an
# unbounded response body.
_PLAN_VIZ_MAX_TREE_DEPTH = 3
_PLAN_VIZ_MAX_TREE_ENTRIES = 200


@router.get("/{project_id}/plan/visualization")
async def get_plan_visualization(project_id: str):
    """Plan diagram (Mermaid) + file tree for the Loop plan-viz card.

    Contract: ``web/src/pages/Loop.tsx`` ``interface PlanViz`` —
    ``{mermaid, file_tree, round}``.

    ``mermaid`` source, in order of preference:

      1. the **structured** plan on the live session (``session.plan_todos``,
         a ``kairos.loop.plan.Plan``) → one status-coloured node per todo
         (``completed`` / ``in_progress`` / ``pending``), sequential edges;
      2. otherwise the Coder's free-form ``plan.text`` → one node per
         top-level numbered / bulleted line. This is explicitly **a rendering
         of the plan text the Coder wrote, not a model-generated graph**
         (see ``kairos/review/plan_viz.py``).

    Every label goes through ``escape_mermaid_label`` first, so plan text
    containing quotes, newlines, ``<``/``>``, ``#`` or ``-->`` cannot break
    the diagram — or the frontend renderer.

    ``file_tree`` reuses the workbench walk (``api.routes.workbench._walk``)
    rooted at the project work_dir, depth-bounded (``_PLAN_VIZ_MAX_TREE_DEPTH``)
    and entry-capped (``_PLAN_VIZ_MAX_TREE_ENTRIES``).

    **404** when there is neither a structured plan nor plan text — the
    frontend only requests this route once ``plan.pending || plan.text``, so a
    404 is the honest "nothing to draw".
    """
    project = _orch().get_project(project_id)
    if not project:
        raise HTTPException(status_code=404,
                            detail=f"Project not found: {project_id}")

    session = getattr(project, "loop_session", None)
    plan = _orch().get_plan(project_id)  # {pending, decision, text, round}|None

    from kairos.review.plan_viz import (
        entries_to_tree_text,
        plan_text_to_mermaid,
        todos_to_mermaid,
    )

    plan_obj = getattr(session, "plan_todos", None) if session else None
    todos = getattr(plan_obj, "todos", None) if plan_obj is not None else None

    mermaid = todos_to_mermaid(todos) if todos else ""
    if not mermaid and plan and plan.get("text"):
        mermaid = plan_text_to_mermaid(plan["text"])
    if not mermaid:
        raise HTTPException(
            status_code=404,
            detail=f"No plan to visualize for project: {project_id}")

    round_no = int(plan.get("round", 0) or 0) if plan else 0
    if not round_no:
        round_no = int(getattr(session, "round", 0) or 0)

    # Reuse the workbench tree walk. Imported lazily: workbench imports
    # api.deps at module load, so a top-level import here would be a cycle.
    from api.routes.workbench import _load_manifest, _resolve_project_root, _walk

    root = _resolve_project_root(project_id)
    manifest = _load_manifest(root)
    entries = _walk(root, root, "", _PLAN_VIZ_MAX_TREE_DEPTH, manifest)
    file_tree = entries_to_tree_text(
        entries, max_entries=_PLAN_VIZ_MAX_TREE_ENTRIES)

    return {"mermaid": mermaid, "file_tree": file_tree, "round": round_no}


# ---------------------------------------------------------------------------
# Requirements autosave  (web/src/pages/Project.tsx)
# ---------------------------------------------------------------------------

# The Project page autosaves the requirements textarea (debounced 1s). Cap it
# so a hostile / runaway client cannot persist an unbounded blob.
MAX_REQUIREMENTS_LEN = 100_000


@router.post("/{project_id}/requirements")
async def update_requirements(project_id: str, body: dict):
    """Persist the Project page's requirements draft.

    Body: ``{"requirements": str}``. Written to ``project.requirements`` and
    saved, so the value comes back on the project list
    (``Project.to_dict()`` → ``requirements``) and re-fills the textarea.

    ``404`` for an unknown project; ``400`` for a non-string or oversized
    (> ``MAX_REQUIREMENTS_LEN``) value — bad input is never a 500.
    """
    project = _orch().get_project(project_id)
    if not project:
        raise HTTPException(status_code=404,
                            detail=f"Project not found: {project_id}")
    value = body.get("requirements") if isinstance(body, dict) else None
    if not isinstance(value, str):
        raise HTTPException(status_code=400,
                            detail="'requirements' must be a string")
    if len(value) > MAX_REQUIREMENTS_LEN:
        raise HTTPException(
            status_code=400,
            detail=f"requirements too long ({len(value)} chars; "
                   f"max {MAX_REQUIREMENTS_LEN})")
    project.requirements = value
    _orch()._db.save_project(project)
    return {"status": "saved", "project_id": project_id, "requirements": value}


@router.post("/{project_id}/plan/approve")
async def approve_plan(project_id: str):
    """User approves the Coder'"'"'s plan 鈥?loop continues with tool execution."""
    project = _orch().get_project(project_id)
    if not project:
        raise HTTPException(status_code=404, detail=f"Project not found: {project_id}")
    ok = _orch().approve_plan(project_id)
    return {"status": "approved" if ok else "no_plan_pending",
            "project_id": project_id}


@router.post("/{project_id}/plan/reject")
async def reject_plan(project_id: str):
    """User rejects the plan 鈥?loop stops."""
    project = _orch().get_project(project_id)
    if not project:
        raise HTTPException(status_code=404, detail=f"Project not found: {project_id}")
    ok = _orch().reject_plan(project_id)
    return {"status": "rejected" if ok else "no_plan_pending",
            "project_id": project_id}


# ---------------------------------------------------------------------------
# Skills hot-reload (round 8)
# ---------------------------------------------------------------------------


@router.post("/{project_id}/skills/reload")
async def reload_skills(project_id: str):
    """Force a re-scan of the project's skills directory.

    The SkillsWatcher already polls mtimes once a second, but the
    Settings drawer has a "Reload now" button for users who want
    immediate feedback after editing a skill file.
    """
    project = _orch().get_project(project_id)
    if not project:
        raise HTTPException(status_code=404, detail=f"Project not found: {project_id}")
    result = _orch().reload_skills(project_id)
    return {"project_id": project_id, **result}


@router.get("/{project_id}/skills")
async def list_skills(project_id: str):
    """Return the names of all skills currently discovered for the project."""
    project = _orch().get_project(project_id)
    if not project:
        raise HTTPException(status_code=404, detail=f"Project not found: {project_id}")
    result = _orch().reload_skills(project_id)
    return {"project_id": project_id, **result}






@router.get("/{project_id}/ask")
async def get_ask_state(project_id: str):
    """Get the Reviewer's pending question waiting for user answer (if any).

    Mirrors the `/plan` endpoint but for the Coder 鈫?user ask flow.
    The Loop emits an `ask_state` message on the WebSocket when this
    changes; the chat UI polls it as a fallback.
    """
    project = _orch().get_project(project_id)
    if not project:
        raise HTTPException(status_code=404,
                            detail=f"Project not found: {project_id}")
    # R38.6.3: the Orchestrator doesn't currently track
    # pending user-input "ask" requests in a structured way
    # (this is a future feature). For now, return a stub
    # pending=False so the frontend's "is there a question
    # waiting?" check doesn't 500.
    return {"pending": False, "question": "", "context": "", "round": 0}


@router.post("/{project_id}/ask/answer")
async def answer_ask(project_id: str, request: AskAnswerRequest):
    """Submit the user's answer to a pending ask; the loop resumes."""
    project = _orch().get_project(project_id)
    if not project:
        raise HTTPException(status_code=404,
                            detail=f"Project not found: {project_id}")
    if not (request.answer or "").strip():
        raise HTTPException(status_code=400, detail="answer is required")
    ok = _orch().answer_ask(project_id, request.answer)
    return {"status": "answered" if ok else "no_ask_pending",
            "project_id": project_id}


@router.get("/{project_id}/loop")
async def get_loop_state(project_id: str):
    """Inspect current loop state: round, last score, last issues, etc."""
    project = _orch().get_project(project_id)
    if not project:
        raise HTTPException(status_code=404, detail=f"Project not found: {project_id}")
    session = project.loop_session
    if not session:
        return {"running": False, "round": 0}
    return {
        "running": bool(project.loop_task and not project.loop_task.done()),
        "session_id": session.session_id,
        "round": session.round,
        "last_score": session.last_score,
        "last_approve": session.last_approve,
        "no_progress_count": session.no_progress_count,
        "history": session.history[-5:],
        "user_stopped": session.user_stopped,
    }


@router.get("/{project_id}/sessions")
async def list_loop_sessions(project_id: str):
    """List all loop sessions for a project, newest first.

    Each session is a single `kairos exec`-style run: from the moment
    the user clicks "start" until the loop converges, stops, or is
    killed. The new chat-style UI renders one row per session in the
    left sidebar so the user can browse past runs.

    The currently-running in-memory session is appended at the top if
    it isn't already in the persisted list (it won't have any rounds
    saved yet but we still want it visible in the sidebar).
    """
    from api.deps import orchestrator as _orch
    project = _orch.get_project(project_id)
    if not project:
        raise HTTPException(status_code=404, detail=f"Project not found: {project_id}")
    persisted = _orch._db.list_loop_sessions(project_id)  # type: ignore[attr-defined]
    # Promote the live in-memory session (if any) to the top of the
    # list 鈥?it might not have any rounds yet, but the user expects
    # to see "the current run" highlighted in the sidebar.
    in_mem = None
    sess = project.loop_session
    if sess and sess.session_id:
        in_mem = {
            "session_id": sess.session_id,
            "round_count": int(getattr(sess, "round", 0) or 0),
            "last_round": int(getattr(sess, "round", 0) or 0),
            "last_score": int(getattr(sess, "last_score", 0) or 0),
            "last_approve": bool(getattr(sess, "last_approve", False)),
            "started_at": float(getattr(sess, "started_at", 0) or 0),
            "last_activity": float(getattr(sess, "started_at", 0) or 0),
            "running": bool(project.loop_task and not project.loop_task.done()),
        }
    if in_mem and in_mem["session_id"] not in {p["session_id"] for p in persisted}:
        persisted.insert(0, in_mem)
    else:
        # Mark whichever one is currently running.
        if in_mem:
            for p in persisted:
                if p["session_id"] == in_mem["session_id"]:
                    p["running"] = bool(project.loop_task
                                         and not project.loop_task.done())
    return {"project_id": project_id, "sessions": persisted}


@router.get("/{project_id}/chat-messages")
async def list_chat_messages(
    project_id: str,
    limit: int = Query(200, ge=1, le=5000),
    since: float = Query(0.0, description="Unix timestamp; only return newer than this"),
    chat_only: bool = Query(
        True,
        description="Only conversation bubbles (user/agent chat). "
                    "Drops stream.chunk + tool.* noise that otherwise "
                    "fills the newest N rows of a busy project."),
    before_ts: float = Query(
        0.0, ge=0.0,
        description="Keyset cursor: return messages older than this timestamp"),
    before_id: str = Query(
        "", description="Keyset cursor tie-breaker for identical timestamps"),
) -> dict:
    """R38.6.4 #3: return chat-thread messages for a project.

    The ``messages`` table accumulates every user/agent message routed
    through the bus. The chat page previously only knew about
    ``loop_rounds`` (summaries) — single-turn chat history looked
    "lost" on refresh. This route returns the per-message stream so the
    chat page can re-hydrate the whole thread from DB.

    R38.6.5: the route was calling the orchestrator singleton as if it
    were a factory (``_orch()``), which raised
    ``TypeError: 'Orchestrator' object is not callable`` and made the
    endpoint return HTTP 500. The frontend swallows that error, so the
    chat thread never rehydrated — "刷新后聊天记录没有了".
    """
    # R38.6.5: use the module-level ``_orch()`` helper. The previous
    # code imported ``api.deps.orchestrator`` under the SAME name,
    # shadowing the helper with the instance and then calling it —
    # ``TypeError: 'Orchestrator' object is not callable`` on every
    # request.
    if _orch().get_project(project_id) is None:
        raise HTTPException(
            status_code=404, detail=f"project not found: {project_id}")
    rows = _orch()._db.load_messages(  # type: ignore[attr-defined]
        limit=limit, project_id=project_id, chat_only=chat_only,
        before_ts=before_ts, before_id=before_id)
    if since:
        rows = [r for r in rows if r.get("timestamp", 0) > since]
    out = []
    for r in rows:
        meta = r.get("metadata")
        if isinstance(meta, str):
            import json as _json
            try:
                meta = _json.loads(meta) if meta else {}
            except Exception:
                meta = {}
        # Historical rows written by an older build can still carry the 20
        # ``data/projects/_trash/…/*.json|svg`` cards the old whole-tree diff
        # produced. Filter those on the way out so a refresh does not resurrect
        # them; live rounds never write them in the first place now.
        if isinstance(meta, dict) and isinstance(meta.get("artifacts"),
                                                (list, tuple)):
            from kairos.delivery import sanitize_stored_artifacts

            meta = {**meta,
                    "artifacts": sanitize_stored_artifacts(meta["artifacts"])}
        out.append({
            "id": r.get("id"),
            "sender": r.get("sender"),
            "receiver": r.get("receiver", ""),
            "topic": r.get("topic", ""),
            "content": r.get("content", ""),
            "msg_type": r.get("msg_type", "text"),
            "timestamp": r.get("timestamp", 0.0),
            "metadata": meta or {},
        })
    # ``out`` is newest-first (SQL ORDER BY timestamp DESC). The cursor
    # for the next page is the oldest row of this page.
    next_before_ts = out[-1]["timestamp"] if out else 0.0
    next_before_id = out[-1]["id"] if out else ""
    return {
        "messages": out,
        "count": len(out),
        "has_more": len(out) >= limit,
        "next_before_ts": next_before_ts,
        "next_before_id": next_before_id,
    }


@router.get("/{project_id}/sessions/{session_id}/rounds")
async def get_session_rounds(project_id: str, session_id: str):
    """All rounds of one session, oldest first.

    Used by the chat thread to rebuild a session's full conversation
    history (Coder summary, Reviewer verdict, per-round issues)."""
    from api.deps import orchestrator as _orch
    project = _orch.get_project(project_id)
    if not project:
        raise HTTPException(status_code=404, detail=f"Project not found: {project_id}")
    rows = _orch._db.load_session_rounds(project_id, session_id)  # type: ignore[attr-defined]
    # Pull the in-memory session if it matches (it has the freshest
    # state 鈥?last round, plan/ask markers, etc. 鈥?even if it isn't
    # yet persisted to disk).
    sess = project.loop_session
    if sess and sess.session_id == session_id and getattr(sess, "history", None):
        # Append any history rows whose round isn't already on disk.
        seen_rounds = {int(r.get("round", -1)) for r in rows}
        for h in sess.history:
            r = int(h.get("round", -1))
            if r in seen_rounds:
                continue
            review = h.get("review") or {}
            rows.append({
                "project_id": project_id,
                "session_id": session_id,
                "round": r,
                "coder_summary": h.get("coder_summary", ""),
                "review_summary": (review.get("summary") or ""),
                "review_json": json.dumps(review) if review else None,
                "score": int(review.get("score", 0) or 0),
                "approve": 1 if review.get("approve") else 0,
                "created_at": float(h.get("created_at", 0) or 0),
            })
        rows.sort(key=lambda r: (r.get("created_at", 0), r.get("round", 0)))
    return {"project_id": project_id, "session_id": session_id, "rounds": rows}


@router.get("/{project_id}/rounds")
async def get_project_rounds(
    project_id: str,
    limit: int = Query(500, ge=1, le=5000),
):
    """Every loop round of a project, oldest first — no session needed.

    The chat thread could only rebuild the *loop* half of a conversation
    when a session happened to be selected (``/sessions/{id}/rounds``).
    The page no longer jumps into the newest session on load — doing so
    yanked the user out of whatever they were reading, and the loop view
    has its own bar — so with nothing selected the thread silently lost
    every round: one real project's 6268 stored rows came back as the 2
    bubbles that happened to sit under a chat topic.

    Rounds are keyed by ``session_id`` inside ``loop_rounds``, but the
    project is the right scope for a thread, and
    ``load_loop_rounds(project_id)`` already loads them that way.
    """
    from api.deps import orchestrator as _orch
    project = _orch.get_project(project_id)
    if project is None:
        raise HTTPException(
            status_code=404, detail=f"Project not found: {project_id}")
    rows = _orch._db.load_loop_rounds(project_id, limit=limit)  # type: ignore[attr-defined]
    # The in-memory session can be ahead of disk (a round still in
    # flight); append whatever it has that the table does not.
    sess = getattr(project, "loop_session", None)
    session_id = getattr(sess, "session_id", "") if sess else ""
    if sess and getattr(sess, "history", None):
        seen = {(r.get("session_id"), int(r.get("round", -1))) for r in rows}
        for h in sess.history:
            rnd = int(h.get("round", -1))
            if (session_id, rnd) in seen:
                continue
            review = h.get("review") or {}
            rows.append({
                "project_id": project_id,
                "session_id": session_id,
                "round": rnd,
                "coder_summary": h.get("coder_summary", ""),
                "review_summary": (review.get("summary") or ""),
                "review_json": json.dumps(review) if review else None,
                "score": int(review.get("score", 0) or 0),
                "approve": 1 if review.get("approve") else 0,
                "created_at": float(h.get("created_at", 0) or 0),
            })
    rows.sort(key=lambda r: (r.get("created_at", 0), r.get("round", 0)))
    return {"project_id": project_id, "rounds": rows}


@router.get("/{project_id}/settings")
async def get_project_settings(project_id: str):
    """Per-project settings (the Coder sub-mode, env overrides, data policy)."""
    project = _orch().get_project(project_id)
    if not project:
        raise HTTPException(status_code=404, detail=f"Project not found: {project_id}")
    md = dict(project.metadata or {})
    from kairos import data_guard, read_scope

    return {
        "project_id": project_id,
        "coder_mode": md.get("coder_mode", "default"),
        "metadata": md,
        "read_only_data": data_guard.is_data_read_only(project_id),
        # How far outside its workspace this project's *readers* may look
        # (writes are always confined to the workspace).
        "read_scope": read_scope.scope_view(project_id),
    }


@router.patch("/{project_id}")
async def rename_project(project_id: str, patch: dict):
    """Rename a project (and optionally its description).

    The sidebar edits this in place — double-click the name, type, Enter. The
    stored name is what every surface shows (list, chat header, gate report),
    so the change is written straight through. An empty name is refused: a
    project with no label is indistinguishable from every other one.
    """
    project = _orch().get_project(project_id)
    if not project:
        raise HTTPException(status_code=404, detail=f"Project not found: {project_id}")
    body = patch or {}
    if "name" in body:
        name = str(body.get("name") or "").strip()
        if not name:
            raise HTTPException(status_code=400, detail="Project name must not be empty")
        if len(name) > 120:
            raise HTTPException(status_code=400,
                                detail="Project name is too long (120 characters max)")
        project.name = name
    if "description" in body:
        project.description = str(body.get("description") or "")
    if "work_dir" in body:
        # The agent's terminal tool is bound to this directory at
        # construction time (``TerminalTool(allowed_cwd=...)``), so a
        # project created without one runs pinned inside its auto-generated
        # workspace and every path argument that resolves elsewhere is
        # refused. Being able to repoint it is the difference between
        # "the agent can help with this folder" and "the agent can only
        # see an empty scratch dir"; it takes effect on the next rebuild.
        raw_dir = str(body.get("work_dir") or "").strip()
        if raw_dir:
            wd = Path(raw_dir).expanduser()
            if not wd.is_dir():
                raise HTTPException(status_code=400,
                                    detail=f"工作目录不可访问: {raw_dir}")
            project.work_dir = str(wd)
        else:
            project.work_dir = ""
    if ("name" not in body and "description" not in body
            and "work_dir" not in body):
        raise HTTPException(status_code=400, detail="Nothing to update")
    _orch()._db.save_project(project)
    return {
        "id": project_id,
        "name": project.name,
        "description": getattr(project, "description", "") or "",
        "work_dir": getattr(project, "work_dir", "") or "",
    }


@router.post("/{project_id}/settings")
async def update_project_settings(project_id: str, patch: dict):
    """Update per-project settings (Coder sub-mode, data policy).

    ``coder_mode`` and ``read_only_data`` are both meaningful here. The
    endpoint is structured so additional per-project knobs can be added
    without changing the URL.
    """
    project = _orch().get_project(project_id)
    if not project:
        raise HTTPException(status_code=404, detail=f"Project not found: {project_id}")
    md = dict(project.metadata or {})
    if "coder_mode" in (patch or {}):
        from kairos.coder_modes import CoderMode
        mode = CoderMode.parse(patch["coder_mode"])
        md["coder_mode"] = mode.value
        project.metadata = md
        if hasattr(project.runtime, "coder_mode"):
            project.runtime.coder_mode = mode.value
    policy = None
    if "read_only_data" in (patch or {}):
        policy = _set_read_only_data(project_id, patch["read_only_data"])
    scope = None
    if "read_external" in (patch or {}) or "roots" in (patch or {}):
        scope = _set_read_scope(project_id, patch or {})
    out = {
        "project_id": project_id,
        "coder_mode": md.get("coder_mode", "default"),
        "metadata": md,
    }
    if policy is not None:
        out.update(policy)
    if scope is not None:
        out["read_scope"] = scope
    return out


def _set_read_only_data(project_id: str, value: object) -> dict:
    """Coerce + persist the data policy, returning the API's view of it."""
    from kairos import data_guard

    if isinstance(value, str):
        truthy = value.strip().lower() in ("1", "true", "yes", "on")
        value = truthy
    return data_guard.set_read_only_data(project_id, bool(value), source="api")


@router.get("/{project_id}/data_policy")
async def get_data_policy(project_id: str):
    """Query the project's data policy (the ``read_only_data``档).

    ``read_only_data: true`` means every external-database write this project
    attempts is refused outright (not asked about), while reads and building
    md / xlsx / pdf documents from what was read stay allowed.
    """
    project = _orch().get_project(project_id)
    if not project:
        raise HTTPException(status_code=404, detail=f"Project not found: {project_id}")
    from kairos import data_guard

    return data_guard.policy_for(project_id)


@router.put("/{project_id}/data_policy")
async def put_data_policy(project_id: str, patch: dict):
    """Set the project's data policy.

    Body: ``{"read_only_data": true|false}``. An IM / WeChat project is
    created with it on; this is how an operator turns it off (or on) for one
    project. Persisted in the sidecar policy file, so it survives a restart.
    """
    project = _orch().get_project(project_id)
    if not project:
        raise HTTPException(status_code=404, detail=f"Project not found: {project_id}")
    body = patch or {}
    if "read_only_data" not in body:
        raise HTTPException(status_code=400,
                            detail="read_only_data is required")
    return _set_read_only_data(project_id, body["read_only_data"])


def _set_read_scope(project_id: str, body: dict) -> dict:
    """Coerce + persist the read scope, returning the API's view of it.

    Body: ``{"read_external": true|false, "roots": "*" | ["D:\\\\sg_erp", ...]}``.
    ``roots`` is only meaningful with ``read_external: true``; ``"*"`` (or
    ``["*"]``) means every path outside the workspace. A string ``"1"/"true"``
    is accepted for ``read_external`` like ``read_only_data`` is.

    Omitted keys keep the *current effective* value rather than defaulting to
    "off": the settings endpoint accepts either key alone, and a request that
    names only ``roots`` must not silently disable the scope (nor wipe the
    roots when it names only ``read_external``).
    """
    from kairos import read_scope

    current = read_scope.scope_view(project_id)
    value = body.get("read_external")
    if value is None:
        value = current["read_external"]
    if isinstance(value, str):
        value = value.strip().lower() in ("1", "true", "yes", "on")
    if "roots" in body:
        roots = body["roots"]
    elif not value:
        roots = []                      # disabling a scope clears its roots
    else:
        roots = list(current["roots"])   # keep the list that is in force
    try:
        return read_scope.set_read_scope(project_id, read_external=bool(value),
                                         roots=roots, source="api")
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/{project_id}/read_scope")
async def get_read_scope(project_id: str):
    """Query how far outside its workspace this project's readers may look.

    ``read_external: true`` means the project's read tools (file_read / grep /
    find / doc_read / xlsx_read / data_analyze, and a read-only terminal head)
    may reach a path outside the workspace; ``roots`` is the allowed list, or
    ``["*"]`` for every external path. Writes are unaffected: every write tool
    stays confined to the workspace whatever this says.
    """
    project = _orch().get_project(project_id)
    if not project:
        raise HTTPException(status_code=404, detail=f"Project not found: {project_id}")
    from kairos import read_scope

    return read_scope.scope_view(project_id)


@router.put("/{project_id}/read_scope")
async def put_read_scope(project_id: str, patch: dict):
    """Set how far outside its workspace this project's readers may look.

    Body: ``{"read_external": true|false, "roots": "*"|[...]}``. An IM / WeChat
    project is created with ``read_external: true, roots: ["*"]``; this is how
    an operator narrows it to named data directories (or turns it off) for one
    project. Persisted in a sidecar file, so it survives a restart.
    """
    project = _orch().get_project(project_id)
    if not project:
        raise HTTPException(status_code=404, detail=f"Project not found: {project_id}")
    body = patch or {}
    if "read_external" not in body:
        raise HTTPException(status_code=400,
                            detail="read_external is required")
    return _set_read_scope(project_id, body)


@router.get("/{project_id}/cost")
async def get_project_cost(project_id: str):
    """Token usage + USD cost summary for a project.

    Returns the project's aggregate plus the global cost
    summary so the UI can show a per-project card and a
    site-wide total in one request.
    """
    from kairos.cost import cost_summary

    project = _orch().get_project(project_id)
    if not project:
        raise HTTPException(status_code=404, detail=f"Project not found: {project_id}")
    # The cost ledger has no project attribution (a CostEntry carries model /
    # tokens / USD but not the project that spent it), so the per-project block
    # is a zeroed placeholder. It is returned rather than 500'd — and the
    # ``attributed`` flag says so instead of implying "this project spent $0".
    return {
        "project": {
            "project_id": project_id,
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "total_tokens": 0,
            "cost_usd": 0.0,
            "calls": 0,
            "by_agent": {},
            "by_model": {},
            "by_day": {},
            "attributed": False,
        },
        "global": cost_summary(),
    }


@router.get("/{project_id}/health")
async def get_loop_health(project_id: str):
    """Real-time loop health score (0-100). 100 = green, <=20 = critical.

    Combines score trend, infra-failure streak, and no-progress counter
    into one number so the UI can show a color-coded badge without
    re-deriving the formula on the frontend.
    """
    project = _orch().get_project(project_id)
    if not project:
        raise HTTPException(status_code=404, detail=f"Project not found: {project_id}")
    session = project.loop_session
    if not session:
        body = {"health": 100, "running": False, "round": 0,
                "factors": {"score_trend": [], "infra_streak": 0, "no_progress": 0}}
    else:
        health = _loop_health_score(session)
        factors = {
            "score_trend": list(getattr(session, "score_window", []) or []),
            "infra_streak": session.infra_failure_streak,
            "no_progress": session.no_progress_count,
        }
        body = {
            "health": health,
            "running": bool(project.loop_task and not project.loop_task.done()),
            "round": session.round,
            "factors": factors,
        }
    # Surface memory stats so the UI can render a "what the agent has
    # learned" panel alongside the health badge. Best-effort: failure
    # to read memory tables never breaks the health response.
    try:
        db = getattr(_orch(), "_db", None)
        if db is not None:
            notes = db.list_project_notes(project_id, limit=50) or []
            skills = db.list_skills(project_id) or []
            body["memory"] = {
                "notes_count": len(notes),
                "skills_count": len(skills),
                "top_notes": [
                    {"id": n.get("id"), "title": n.get("title"),
                     "kind": n.get("kind"), "use_count": n.get("use_count")}
                    for n in notes[:5]
                ],
                "top_skills": [
                    {"id": s.get("id"), "name": s.get("name"),
                     "confidence": s.get("confidence"),
                     "use_count": s.get("use_count")}
                    for s in skills[:5]
                ],
            }
    except Exception:
        body["memory"] = {"notes_count": 0, "skills_count": 0,
                          "top_notes": [], "top_skills": []}
    return body






@router.post("/{project_id}/loop/best_of_n")
async def set_best_of_n(project_id: str, request: "BestOfNRequest"):
    """Configure best-of-N for the current / next loop on this project.

    best_of_n=1 is the default (single Coder attempt per round). Setting
    this BEFORE start_loop will pass best_of_n to the LoopSession. Setting
    it AFTER start_loop updates session.best_of_n in place so the next
    round uses the new value.
    """
    project = _orch().get_project(project_id)
    if not project:
        raise HTTPException(status_code=404, detail=f"Project not found: {project_id}")
    if request.best_of_n < 1 or request.best_of_n > 5:
        raise HTTPException(status_code=400, detail="best_of_n must be in [1, 5]")
    project.best_of_n = request.best_of_n
    if project.loop_session is not None:
        project.loop_session.best_of_n = request.best_of_n
    return {"status": "ok", "project_id": project_id, "best_of_n": request.best_of_n}


@router.get("/{project_id}/loop/best_of_n")
async def get_best_of_n(project_id: str):
    project = _orch().get_project(project_id)
    if not project:
        raise HTTPException(status_code=404, detail=f"Project not found: {project_id}")
    return {"project_id": project_id, "best_of_n": project.best_of_n}


@router.post("/{project_id}/coder_mode")
async def set_coder_mode(project_id: str, request: dict):
    """Set the Coder sub-mode for a project.

    Body: ``{"mode": "default" | "read_only" | "sandbox"}``.

    The change takes effect on the next agent rebuild. For a running
    project, we also push the new mode into the existing Coder agent's
    metadata so the prompt hint updates immediately (the tool list
    itself is rebuilt only at agent construction time, which is when
    the policy actually filters tools).
    """
    from kairos.coder_modes import CoderMode
    project = _orch().get_project(project_id)
    if not project:
        raise HTTPException(status_code=404, detail=f"Project not found: {project_id}")
    raw = (request or {}).get("mode", "default")
    mode = CoderMode.parse(raw)
    project.metadata = dict(project.metadata or {})
    project.metadata["coder_mode"] = mode.value
    project.runtime.coder_mode = mode.value
    return {
        "project_id": project_id,
        "mode": mode.value,
        "effective_next_rebuild": True,
    }


@router.get("/{project_id}/coder_mode")
async def get_coder_mode(project_id: str):
    from kairos.coder_modes import CoderMode
    project = _orch().get_project(project_id)
    if not project:
        raise HTTPException(status_code=404, detail=f"Project not found: {project_id}")
    return {
        "project_id": project_id,
        "mode": getattr(project.runtime, "coder_mode", "default"),
        "policy": getattr(project.runtime, "coder_policy", None),
        "hint": __import__("kairos.coder_modes", fromlist=["hint_for_mode"]).hint_for_mode(
            CoderMode.parse(getattr(project.runtime, "coder_mode", "default"))
        ),
    }
    return {"best_of_n": getattr(project, "best_of_n", 1) or 1}
