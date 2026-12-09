"""Single-turn chat lane (``api.routes.projects`` split).

Source lines 385-992 of the former single ``projects.py``:
clarify helpers, the per-project running-turn registry
``_CHAT_TURN_TASKS``, ``_chat_turn_impl`` and the ``/chat``,
``/chat/abort`` and ``/stop`` routes. ``kairos/chat_tasks.py``
imports ``ChatRequest`` and ``_chat_turn_impl`` from the shim
``api.routes.projects``; they are re-exported there.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from typing import Optional

from fastapi import APIRouter, HTTPException, Request

from kairos.turn_outcome import EMPTY_REPLY_MARKER, classify_reply
from .projects_common import (ChatRequest, _orch, _project_root,
                              attachment_prompt_block)

logger = logging.getLogger(__name__)

router = APIRouter()


# ---------------------------------------------------------------------------
# Round 37: single-turn chat (no loop)
# ---------------------------------------------------------------------------


#: Prefix of the one question the intent layer asks when a request cannot be
#: executed without guessing (``kairos.intent.clarify_question``). The next user
#: message is an *answer* to it, so the same frame must not be re-asked forever.
CLARIFY_PREFIX = "「这个」是哪一份？"


def last_reply_was_clarify(project_id: str) -> bool:
    """Public alias for the IM entrances (im / wecom / weixin).

    They route through their own helpers but share the same DB and the same
    need: "行" is only an instruction when our last answer asked a question.
    """
    return _last_reply_was_a_clarify(project_id)


def _last_reply_was_a_clarify(project_id: str) -> bool:
    """True when the newest assistant bubble in this chat is a clarify question."""
    try:
        db = _orch()._db
        rows = db.load_messages(limit=8, project_id=project_id, chat_only=True) or []
    except Exception:  # noqa: BLE001 - history is context, never a hard dep
        logger.debug("clarify check: no history", exc_info=True)
        return False
    from kairos.intent import is_clarify_question

    for row in rows:
        sender = str(row.get("sender") or "").lower()
        topic = str(row.get("topic") or "")
        if sender.startswith("user") or topic == "user.chat":
            continue
        return is_clarify_question(row.get("content") or "")
    return False


def _has_recent_deliverable(project_id: str, project) -> bool:
    """Whether 「重新做一版」 / 「把这个发我」 has something to point at.

    Two cheap signals, in order: the last thing we said was a clarifying
    question (so this message is the answer, and acting beats asking again); or
    the workspace actually holds a document produced in the last two days. Both
    bounded and best-effort -- a miss only means we ask one question.
    """
    if _last_reply_was_a_clarify(project_id):
        return True
    try:
        root = _project_root(project)
        doc_exts = {".md", ".xlsx", ".csv", ".docx", ".pdf", ".pptx"}
        now = time.time()
        seen = 0
        for pattern in ("*", "outputs/*"):
            for path in root.glob(pattern):
                seen += 1
                if seen > 400:
                    return False
                if not path.is_file() or path.suffix.lower() not in doc_exts:
                    continue
                try:
                    if now - path.stat().st_mtime < 48 * 3600:
                        return True
                except OSError:
                    continue
    except Exception:  # noqa: BLE001 - a scan failure only costs one question
        logger.debug("recent-deliverable scan failed", exc_info=True)
    return False


async def _stop_from_chat(project_id: str, project, text: str) -> dict:
    """Answer 「停下」 by actually stopping, with no model call.

    A stop command used to be routed like any other message: the Coder lane
    spent a turn reading it and answering about stopping, while whatever was
    running kept running. Now the loops are cancelled first and the reply says
    so.
    """
    from kairos.core.message_bus import Message as _BusMessage
    from kairos.skeleton.runner import stop_skeleton_run

    stopped = []
    try:
        if _orch().stop_loop(project_id):
            stopped.append("loop")
    except Exception:  # noqa: BLE001 - stopping is best-effort, reporting is not
        logger.exception("chat stop: loop stop failed")
    try:
        if stop_skeleton_run(project):
            stopped.append("skeleton")
    except Exception:  # noqa: BLE001
        logger.exception("chat stop: skeleton stop failed")

    text = (text or "").strip()
    reply = ("已停下。" + ("（已取消：" + "、".join(stopped) + "）" if stopped
                          else "（当前没有在跑的任务）"))
    try:
        _orch()._db.save_message(_BusMessage(
            sender="user", receiver=f"{project_id}.coder", topic="user.chat",
            content=text, msg_type="text", metadata={"project_id": project_id},
        ))
        await _orch().message_bus.publish(_BusMessage(
            sender=f"{project_id}.coder", topic="agent.chat", content=reply,
            msg_type="text",
            metadata={"project_id": project_id, "stopped": stopped,
                      "intent": "stop"},
        ))
    except Exception:  # noqa: BLE001
        logger.exception("chat stop: persisting the reply failed")
    return {"project_id": project_id, "reply": reply, "mode": "chat",
            "message": text, "stopped": stopped, "intent": "stop"}


#: The chat turn currently running per project. The composer's stop button
#: aborts the browser-side POST, but that alone never reached the server:
#: uvicorn does not cancel a handler when its client goes away, so the LLM
#: call kept walking its timeout ladder and kept publishing thinking events —
#: the exact "stopped but still thinking" lock this fixes. Registering the
#: handler task lets POST /{id}/chat/abort cancel it for real. One project can
#: have several turns in flight at once (two tabs / a retried POST), so the
#: value is a set of tasks and abort cancels every one of them.
_CHAT_TURN_TASKS: dict[str, set] = {}


def _chat_turn_deadline_s() -> Optional[float]:
    """Wall-clock ceiling for one whole ``/chat`` turn, or ``None`` for none.

    R42: before this, only a *single* LLM call had a timeout. A chat turn can
    spend 10 tool rounds x 60s terminal commands x retry/backoff, so a turn
    that silently stalls left the browser's status row on "thinking" forever
    with no terminal event. 300s matches the composer's POST timeout; set
    ``KAIROS_CHAT_TURN_DEADLINE_S=0`` to disable (not recommended).
    """
    raw = os.environ.get("KAIROS_CHAT_TURN_DEADLINE_S")
    try:
        seconds = float(raw) if raw not in (None, "") else 300.0
    except (TypeError, ValueError):
        return 300.0
    return None if seconds <= 0 else seconds


async def _publish_chat_turn_timeout(project_id: str, seconds: float) -> None:
    """Give the thread a terminal event when the whole turn hits its ceiling.

    Without a terminal ``task.error`` the UI's status row is purely
    event-driven: it would keep saying "thinking" after the server gave up.
    Telemetry only — a bus failure must never mask the 504.
    """
    try:
        from kairos.core.message_bus import Message as _BusMessage

        bus = getattr(_orch(), "message_bus", None)
        if bus is None:
            return
        await bus.publish(_BusMessage(
            sender=f"{project_id}.coder",
            receiver="user",
            topic="task.error",
            content=(f"[本轮已运行 {seconds:.0f}s，达到单轮时间上限，"
                     "已自动停止。]"),
            msg_type="error",
            metadata={"project_id": project_id,
                      "reason": "chat_turn_timeout"},
        ))
    except Exception:  # noqa: BLE001 - telemetry only
        logger.exception("failed to publish chat turn timeout (project %s)",
                         project_id)


async def _cancel_on_disconnect(handler_task: "asyncio.Task",
                                 http_request: Request) -> None:
    """Cancel the turn when its HTTP client really goes away.

    Uvicorn keeps running a handler after the socket closes, which is how a
    timed-out POST left an orphaned model call publishing thinking events.
    Two consecutive disconnect readings are required: a single positive read
    can be a false positive once the request body has been consumed.
    """
    consecutive = 0
    while True:
        await asyncio.sleep(2.0)
        if handler_task.done():
            return
        try:
            disconnected = bool(await http_request.is_disconnected())
        except Exception:  # noqa: BLE001 - best-effort watcher
            logger.debug("disconnect probe failed; watcher exits", exc_info=True)
            return
        consecutive = consecutive + 1 if disconnected else 0
        if consecutive >= 2:
            logger.info("chat client disconnected; cancelling turn")
            handler_task.cancel()
            return


async def _run_chat_turn(project_id: str, coro, *,
                         http_request: Optional[Request] = None):
    """Run a chat turn as the registered task for ``project_id``.

    R42: the whole turn is bounded (``_chat_turn_deadline_s``) and watched for
    a client disconnect. Cancellation of that task (the abort endpoint, a
    disconnect, or the deadline) surfaces as a clean 499/504 instead of an
    unhandled CancelledError; the registry slot and watcher are always
    released, and a deadline publishes a terminal event so the UI clears its
    status row.
    """
    task = asyncio.current_task()
    assert task is not None
    # A project can legitimately have more than one turn in flight (a second
    # browser tab, a retried POST while the first is still running). They all
    # share the registry entry, so ``/chat/abort`` cancels every one of them —
    # the old single-slot registry let a newer turn overwrite the older one,
    # and Stop then cancelled only the newest while the older turn kept
    # writing files.
    _CHAT_TURN_TASKS.setdefault(project_id, set()).add(task)
    watcher = None
    deadline = _chat_turn_deadline_s()
    timed_out = False
    try:
        if http_request is not None:
            watcher = asyncio.create_task(
                _cancel_on_disconnect(task, http_request))
        try:
            return await asyncio.wait_for(coro, timeout=deadline)
        except asyncio.TimeoutError:
            timed_out = True
            logger.warning("chat turn timed out after %.0fs (project %s)",
                           deadline or 0, project_id)
            await _publish_chat_turn_timeout(project_id, deadline or 0)
            raise HTTPException(
                status_code=504,
                detail=(f"chat turn timed out after {deadline or 0:.0f}s; "
                        "the turn was stopped automatically"),
            )
    except asyncio.CancelledError:
        if not timed_out:
            logger.info("chat turn cancelled: user abort/disconnect (project %s)",
                        project_id)
            raise HTTPException(status_code=499, detail="chat turn cancelled")
        raise
    finally:
        if watcher is not None:
            watcher.cancel()
        # Remove only OUR task: concurrent turns for the same project must not
        # unregister each other (the key is dropped once the last turn leaves,
        # so ``.get(project_id) is None`` still means "nothing running").
        live = _CHAT_TURN_TASKS.get(project_id)
        if live is not None:
            live.discard(task)
            if not live:
                _CHAT_TURN_TASKS.pop(project_id, None)


async def _chat_on_general_lane(project_id: str, project, request,
                                decision, intent=None) -> dict:
    """Answer a routed chat turn on the general (skeleton) lane -- no Coder.

    The reply travels the *same* chat channel the Coder lane uses, so the
    thread renders it identically: the user's message is persisted to the DB
    (``user.chat``) and the reply is published on the bus as an ``agent.chat``
    message (the topic the chat thread turns into a reply bubble), with the
    route decision stamped on its metadata. The return body carries today's
    chat fields (``project_id`` / ``reply`` / ``mode`` / ``message``) plus
    ``route`` / ``route_source`` / ``route_reason`` so the decision is never
    silent -- and a ``verdict`` that is ``passed=None`` (the general lane runs
    no verifier: a chat answer has no pass/fail, so it is *undecided* by
    design).

    The model is resolved inside ``run_chat_reply`` (a cheap config read); when
    there is none the request fails honestly with a 503 rather than returning
    an empty bubble.
    """
    from kairos.core.message_bus import Message as _BusMessage
    from kairos.skeleton.service import run_chat_reply, undecided_chat_verdict

    text = (request.message or "").strip()
    if not text and not request.attachments:
        raise HTTPException(status_code=400, detail="message is required")
    # Fold attachments the same way the Coder lane does, so the general lane
    # sees what the user attached and the persisted message keeps the list.
    block = attachment_prompt_block(_project_root(project), request.attachments)
    if block:
        text = f"{text}\n\n{block}" if text else block

    root = str(_project_root(project))
    # Persist the user's own message, mirroring the Coder lane, so a refresh
    # keeps the question. Straight to the DB (not the bus) so the live stream
    # doesn't double-render a bubble the UI already showed optimistically.
    try:
        _orch()._db.save_message(_BusMessage(
            sender="user", receiver=f"{project_id}.coder",
            topic="user.chat", content=text, msg_type="text",
            metadata={"project_id": project_id},
        ))
    except Exception:
        logger.exception("failed to persist user chat message (general lane)")

    artifacts: list = []
    # The bus is resolved *before* the lane runs: the general lane announces
    # each tool call / result on it (``tool.call`` / ``tool.result``), so a
    # routed chat turn that actually reads or writes files shows its work in
    # the thread instead of looking like a model that only talks.
    bus = getattr(_orch(), "message_bus", None)
    # Race the reply against the client hanging up: without this, the stop
    # button only unlocked the *browser* -- the model call kept walking its
    # timeout ladder server-side, still publishing thinking events, which is
    # how the status row said "thinking" long after the turn was stopped.
    reply = await run_chat_reply(
        kind=decision.workspace_kind, root=root, message=text,
        project_id=project_id, artifacts_out=artifacts,
        bus=bus, source="web", intent=intent,
        voice_mode=bool(getattr(request, "voice_mode", False)),
        last_reply_was_clarify=_last_reply_was_a_clarify(project_id),
    )
    if reply is None:
        logger.error(
            "general-lane chat failed for project %s: no model provider",
            project_id)
        raise HTTPException(
            status_code=503,
            detail=("general lane failed: no model provider is configured for "
                    "the conversational route"),
        )
    reply = reply.strip()
    if not reply:
        # The chat invariant: never return an empty bubble (the UI would show
        # nothing and look like a hang). The marker is a shared constant
        # (kairos.turn_outcome) so the durable-task lane can classify this
        # turn as EMPTY_REPLY and stop recording it as a success.
        reply = (f"{EMPTY_REPLY_MARKER}当前配置的模型没有产出回答，请重试一次；"
                 "若持续出现，请在设置里检查模型与 API Key。")

    outcome = classify_reply(reply)
    if bus is not None:
        try:
            await bus.publish(_BusMessage(
                sender=f"{project_id}.skeleton", topic="agent.chat",
                content=reply, msg_type="text",
                metadata={
                    "project_id": project_id,
                    "route": "skeleton",
                    "route_source": decision.source,
                    "route_reason": decision.reason,
                    "workspace_kind": decision.workspace_kind,
                    # The files this turn produced, on the reply message itself
                    # -- so a refresh that re-hydrates the thread from the DB
                    # still shows the deliverables, not just the prose.
                    "artifacts": list(artifacts),
                    "outcome": outcome,
                },
            ))
        except Exception:
            logger.exception("failed to publish general-lane chat reply")

    logger.info(
        "chat route: project=%s route=skeleton source=%s reason=%s",
        project_id, decision.source, decision.reason)
    return {
        "project_id": project_id,
        "reply": reply,
        "mode": "chat",
        "message": text,
        "route": "skeleton",
        "route_source": decision.source,
        "route_reason": decision.reason,
        "workspace_kind": decision.workspace_kind,
        "verdict": undecided_chat_verdict().to_dict(),
        # Always present: the files this turn created/changed, each
        # {path, name, size, mime}. Empty list when the turn produced nothing.
        "artifacts": list(artifacts),
        # ok / timeout / empty_reply (kairos.turn_outcome) — callers that
        # persist a turn (the durable task lane) must not record a spent
        # budget or an empty reply as a delivery.
        "outcome": outcome,
    }


@router.post("/{project_id}/chat")
async def chat(project_id: str, request: "ChatRequest",
              # FastAPI injects Request even with a None default; Optional[]
              # makes the route fail to register, so keep the plain annotation
              # and silence mypy instead.
              http_request: Request = None):  # type: ignore[assignment]
    """Send a single user message and return the reply -- routed.

    Thin shell: runs the turn as the project's registered task (see
    ``_CHAT_TURN_TASKS``) so ``POST /{project_id}/chat/abort`` can cancel a
    stuck model call server-side; the composer's stop button calls it. R42
    also bounds the whole turn and watches for a client disconnect, so a
    browser timeout can no longer leave an orphaned handler running.
    """
    return await _run_chat_turn(project_id,
                                _chat_turn_impl(project_id, request),
                                http_request=http_request)


async def _chat_turn_impl(project_id: str, request: "ChatRequest"):
    """Send a single user message and return the reply -- routed.

    Runs as the project's registered turn task (see ``_CHAT_TURN_TASKS``) so
    ``POST /{project_id}/chat/abort`` can cancel a stuck model call.

    Unlike ``/start`` this does NOT kick off the Coder <-> Reviewer loop. The
    message is first run through the router (:mod:`kairos.task_router`), which
    picks one of two lanes:

    * **Coder lane (loop).** A coding-intent message, a long / plan-mode turn
      (``require_plan`` / ``plan_id``), or a code-looking workspace keeps
      today's behaviour exactly: the Coder answers once via ``coder.chat()``,
      publishes ``agent.chat``, and the response is
      ``{"project_id", "reply", "mode": "chat", "message"}`` -- byte for byte.
    * **General lane (skeleton).** An ordinary question with no code signal
      on an undecided workspace is answered conversationally on the
      domain-neutral general lane (no Coder, no verifier). It travels the
      *same* chat channel (persisted ``user.chat`` + an ``agent.chat`` reply)
      and returns the same fields plus ``route`` / ``route_source`` /
      ``route_reason`` so the decision is never silent.

    ``KAIROS_ROUTE_DEFAULT=loop`` restores the old "everything to the Coder"
    default. Use cases (Round 37) -- "What does this function do?", "Explain X
    vs Y", "Suggest a name" -- are now answered on whichever lane fits.
    """
    try:
        project = _orch().get_project(project_id)
        if not project:
            raise HTTPException(status_code=404,
                                detail=f"Project not found: {project_id}")

        # Route first. This is a pure, side-effect-free read, so the Coder
        # branch below stays byte-for-byte today's code: same order, same
        # bodies, same events.
        from kairos.intent import parse_intent
        from kairos.task_router import route_task

        # Parse the request BEFORE deciding the lane (kairos/intent.py): the
        # parse is what tells the router a message is a greeting / a data
        # question / a stop, instead of "everything in a repo is the Coder's".
        # It also decides whether the request can be executed at all -- an
        # ambiguity is answered with one question, not a guessed execution.
        # A bare "行" / "继续" / "改" only carries an object when the previous
        # assistant bubble was OUR clarifying question. Pass that as an
        # explicit flag instead of letting the model guess; an idle "ok" keeps
        # its old unknown meaning and can never authorise an action.
        clarify_pending = _last_reply_was_a_clarify(project_id)
        intent = parse_intent(
            request.message or "",
            has_attachment=bool(request.attachments),
            has_recent_deliverable=_has_recent_deliverable(project_id, project),
            last_reply_was_clarify=clarify_pending,
        )
        if intent.is_stop:
            # 停下 must stop things, not discuss stopping.
            return await _stop_from_chat(project_id, project,
                                         request.message or "")

        decision = route_task(
            requirement=(request.message or ""),
            workspace=_project_root(project),
            long_task=bool(request.require_plan or request.plan_id),
            intent=intent,
        )
        if decision.uses_skeleton:
            return await _chat_on_general_lane(project_id, project, request,
                                               decision, intent=intent)

        # ---- Coder lane: today's code, unchanged ----
        if not project.coder:
            # R38.6.4: surface the underlying attach errors so the
            # user can see WHY the Coder wasn't wired (MCP failure,
            # worktree error, provider init issue, etc). Without
            # this the user just sees "no coder" and doesn't know
            # whether to fix settings, restart the backend, or
            # delete the project.
            #
            # Don't append a generic "open Settings" hint here —
            # the frontend (Chat.tsx) already adds that based on
            # status/msg regex. Adding it server-side produces
            # double "open Settings" in the toast.
            errs = list(getattr(project.runtime, "attach_errors", []) or [])
            detail = "No Coder agent wired for this project"
            if errs:
                detail += f" — agent attach errors: {'; '.join(errs)}"
            raise HTTPException(status_code=503, detail=detail)

        text = (request.message or "").strip()
        if not text and not request.attachments:
            raise HTTPException(status_code=400, detail="message is required")
        # R38.7: fold the attachments into the message. The model then knows
        # which files the user attached and where they live (relative to the
        # project root, which is exactly what the Coder's file tools are
        # sandboxed to), and the persisted user message keeps the list too so
        # the thread still shows it after a refresh.
        block = attachment_prompt_block(_project_root(project), request.attachments)
        if block:
            text = f"{text}\n\n{block}" if text else block

        # R38.6.5: persist the user's own message. Until now only the
        # Coder's replies reached the bus (and therefore the DB), so
        # after a refresh the chat thread showed the agent's answers but
        # none of the user's questions — the frontend's localStorage
        # thread was the only copy, and it gets replaced when history is
        # re-hydrated from the DB. Saved straight to the DB (not
        # published on the bus) so the live WebSocket stream doesn't
        # render a second bubble for a message the UI already showed
        # optimistically.
        try:
            from kairos.core.message_bus import Message as _BusMessage
            _orch()._db.save_message(_BusMessage(
                sender="user", receiver=f"{project_id}.coder",
                topic="user.chat", content=text, msg_type="text",
                metadata={"project_id": project_id},
            ))
        except Exception:
            logger.exception("failed to persist user chat message")

        # R38.6.3: /chat calls the Coder's ``chat()`` method
        # (not ``run()``), so a plain "你好" does not trip the full
        # loop with a Reviewer. It is still a real tool-calling
        # loop, not a single LLM call: ``chat()`` runs up to
        # MAX_CHAT_TURNS (the Coder overrides it to 10) and the
        # Coder's own role prompt applies — it reads before it
        # writes, verifies by running the tests, and can send tool
        # calls (file_read, terminal, ...) before it answers.
        # The previous code used ``run()``, which has the loop's
        # MAX_TOOL_TURNS (=200 for the Coder) and spins up the full
        # Reviewer round; the user reported "Turn 1/25 + Reviewer
        # triggered" for a simple "你好", which is what this fix
        # routes away from.
        try:
            reply = await project.coder.chat(text, voice_mode=request.voice_mode,
                                            intent=intent)
        except HTTPException:
            # A 499 from an aborted turn must not be rewritten into a
            # misleading "Coder chat failed".
            raise
        except Exception as exc:
            # Summarise rather than interpolate: a provider that answers with an HTML
            # page (Cloudflare block, wrong base_url) puts that whole page in the
            # exception text, and the chat used to render all of it.
            from kairos.llm.errors import describe_provider_error

            raise HTTPException(status_code=500,
                                detail=f"Coder chat failed: {describe_provider_error(exc)}")
    except HTTPException:
        # Already a clean 4xx/5xx — let it through.
        raise
    except Exception as exc:
        # R38.6 §22: an unhandled exception in the pre-Coder logic
        # (e.g. _orch().get_project raises, project.coder is None
        # but accessed as attribute, message_bus is None, AgentTask
        # constructor fails) used to return FastAPI's default
        # plain-text "Internal Server Error" with NO detail. The
        # frontend then showed the bare "[500] Request failed with
        # status code 500" toast. Now we convert to a proper
        # 500 with detail so the user sees the real cause.
        logger.exception("chat pre-coder logic failed")
        raise HTTPException(status_code=500,
                            detail=f"chat pre-coder: {type(exc).__name__}: {exc}")
    # The Coder already published the reply as `agent.chat` on the bus
    # (from ``coder.chat()``), which the chat thread renders as the
    # reply bubble. Publishing a second `agent.chat_reply` event here
    # only doubles the WS traffic — nothing consumes it. The REST
    # response carries the reply for callers that don't watch the WS.
    return {"project_id": project_id, "reply": reply, "mode": "chat",
            "message": text,
            # ok / timeout / empty_reply (kairos.turn_outcome): a spent turn
            # budget or a model that answered nothing is not a delivery.
            "outcome": classify_reply(reply)}



@router.post("/{project_id}/chat/abort")
async def abort_chat_turn(project_id: str):
    """Cancel the in-flight chat turn(s) for this project (the stop button).

    Unlike ``/{project_id}/stop`` (which ends a background loop), this cancels
    the *in-flight single turn(s)*: a model call that is stuck in its timeout
    ladder. Cancelling the handler task kills the awaited provider call, so
    no more thinking events are published after it. Idempotent: with no turn
    running it simply reports that. With several turns in flight (second tab,
    a retried POST) every one of them is cancelled — "I pressed stop" means
    stop what this project is doing, not only its newest turn.
    """
    live = _CHAT_TURN_TASKS.get(project_id)
    targets = [t for t in (live or ()) if not t.done()]
    for task in targets:
        task.cancel()
    return {"aborted": bool(targets), "project_id": project_id}


@router.post("/{project_id}/stop")
async def stop_loop(project_id: str):
    """User-initiated stop of whatever is running for this project.

    One Stop button must stop *everything* alive on the project, so this route
    dispatches to whichever path is live instead of only the loop:

    * only the loop -> calls ``stop_loop`` exactly as before and returns the
      same body (``{"status": "stopping", "project_id": ...}``) and the same
      terminal ``loop.ended`` event -- byte-for-byte today's behaviour;
    * only the skeleton -> the skeleton stop path (terminal ``skeleton.ended``);
    * both -> both, and the body lists what was stopped under ``stopped``;
    * neither -> the same body as today (``{"status": "no_loop_running", ...}``).

    The alias ``POST /{project_id}/skeleton/stop`` is kept, so a caller that
    still targets the skeleton directly keeps working.
    """
    project = _orch().get_project(project_id)
    if not project:
        raise HTTPException(status_code=404, detail=f"Project not found: {project_id}")
    # Loop side first, unchanged: this is the exact call today made, and its
    # return value still decides the "no_loop_running" fallback below.
    loop_stopped = _orch().stop_loop(project_id)
    # Skeleton side: a no-op when the project never ran the skeleton (or it
    # already finished), so a loop-only stop is byte-for-byte the old route.
    from kairos.skeleton.runner import stop_skeleton_run
    skeleton_stopped = stop_skeleton_run(project)

    stopped = [name for name, hit in
               (("loop", loop_stopped), ("skeleton", skeleton_stopped)) if hit]
    if not stopped:
        # Nothing was running. Keep today's exact response -- do not invent a
        # new error shape.
        return {"status": "no_loop_running", "project_id": project_id}
    if stopped == ["loop"]:
        # Loop-only: keep today's exact response body.
        return {"status": "stopping", "project_id": project_id}
    # At least the skeleton was stopped: say so (and name the loop too when
    # both were live).
    return {"status": "stopping", "project_id": project_id, "stopped": stopped}
