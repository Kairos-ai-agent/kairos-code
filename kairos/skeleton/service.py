"""Product entry for the general skeleton: run one non-code task end to end.

The router (:mod:`kairos.task_router`) decides that a task belongs on the
skeleton instead of the Coder <-> Reviewer loop; *this* module is what the
product then calls. It owns the plumbing so the HTTP route stays a thin
dispatcher:

* pick the workspace by kind -- ``DocSetWorkspace`` for ``docs``,
  ``RepoWorkspace`` for ``repo`` (the same choice the CLI makes);
* pick a worker -- a real model in production (``default_generator``), an
  injected fake in tests;
* pick a deterministic verifier -- ``citations`` for a document set,
  ``tests`` for a repo;
* run the existing :func:`kairos.skeleton.driver.run_task` (unchanged), which
  persists the run as JSON and publishes it to the message bus when one is
  given. The structured :class:`~kairos.skeleton.contracts.Verdict` is the
  return value's ``run.verdict`` -- the thing the API hands back to the caller
  and the record keeps.

Nothing here touches the code loop, the Coder/Reviewer, or the orchestrator's
behaviour; it is a new leaf that the loop never enters unless a request is
routed here.
"""
from __future__ import annotations

import inspect
import json
import logging
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from kairos.skeleton.contracts import Task, Verdict
from kairos.skeleton.driver import SkeletonRun, run_task
from kairos.skeleton.verifiers import (
    CitationConsistencyVerifier,
    ProjectTestsVerifier,
)
from kairos.skeleton.workspaces import DocSetWorkspace, RepoWorkspace

logger = logging.getLogger(__name__)


def _voice_reply_directive() -> str:
    """The voice-mode prompt directive, lazily imported (kept out of the
    module import graph: ``kairos.voice_text`` is a leaf, but the seam stays
    lazy like the rest of the provider wiring here)."""
    from kairos.voice_text import VOICE_REPLY_DIRECTIVE
    return VOICE_REPLY_DIRECTIVE

#: How many prior chat turns (user + agent bubbles) a conversational turn may
#: replay into its prompt. A follow-up needs more than the last few bubbles: a
#: constraint given ten turns ago ("用中文、只做汇总") used to fall outside the
#: relevance window and look like amnesia. 32 turns stays far below a model
#: window while covering a realistic chat; the workspace context still wins
#: its share of the budget.
CHAT_HISTORY_MAX_MESSAGES = 32

#: Character budget for those replayed turns, independent of the count cap: a
#: pasted wall of text must not evict the rest of the conversation, so the
#: newest turns are kept until this many characters are used.
CHAT_HISTORY_MAX_CHARS = 8000

#: Default deliverable name for a routed task; the workspace decides where it
#: lands (``docs`` -> ``outputs/<name>``).
DEFAULT_OUTPUT_NAME = "report.md"


@dataclass
class SkeletonOutcome:
    """What one product-visible skeleton run produced."""

    run: SkeletonRun
    workspace_kind: str
    run_file: str = ""
    artifacts: list = None  # type: ignore[assignment]

    def __post_init__(self) -> None:
        if self.artifacts is None:
            self.artifacts = []

    def to_dict(self) -> Dict[str, Any]:
        return {
            "workspace_kind": self.workspace_kind,
            "run_id": self.run.run_id,
            "outcome": self.run.outcome,
            "passed": self.run.passed,
            "verdict": self.run.verdict.to_dict(),
            "run_file": self.run_file,
            "artifacts": list(self.artifacts or []),
        }


def _record_provider_call(*, model, provider, usage, duration_ms) -> None:
    """Best-effort: add one real-model call to the shared cost ledger.

    The loop's Gate Report reads ``kairos.cost`` (in-memory buffer + JSONL) for
    a run's spend. A skeleton call never appeared there, so the cost panel read
    0 calls / $0 even after a real run. Record the call with the *real* token
    counts the provider reported; ``cost_mod.record_entry(..., cost_usd=0.0)``
    resolves USD from ``kairos/config/model_prices.json`` (Mode B) and falls
    back to an honest 0.0 for unpriced models rather than fabricating a figure.
    Never raises -- a ledger failure must not fail a run.
    """
    usage = usage or {}
    prompt = int(usage.get("prompt_tokens") or usage.get("input_tokens") or 0)
    completion = int(usage.get("completion_tokens") or usage.get("output_tokens") or 0)
    try:
        from kairos import cost as cost_mod
        cost_mod.record_entry(
            model=str(model or "unknown"),
            prompt_tokens=prompt,
            completion_tokens=completion,
            cost_usd=0.0,
            provider=str(provider or "unknown"),
            duration_ms=int(duration_ms or 0),
        )
    except Exception:  # noqa: BLE001 - the ledger must never break a call
        logger.debug("skeleton cost record failed", exc_info=True)


def default_generator() -> Optional[Callable]:
    """A real-model ``generate(prompt) -> str``, or ``None`` if none is set.

    Mirrors how the CLI resolves a provider for the skeleton
    (``kairos.cli._intake_llm`` / ``_skeleton_provider_generator``): the
    ``coder`` role's provider, wrapped as an async ``generate``. Never raises;
    a missing model degrades to ``None`` so the caller can report it instead of
    crashing a request. Each call is recorded in the shared cost ledger
    (``kairos.cost``) with the provider's real token usage.
    """
    try:
        from kairos import config as _pkg_config
        from kairos.llm.base import LLMMessage
        from kairos.llm.model_router import ModelRouter

        cfg = Path(_pkg_config.__file__).parent / "models_config.yaml"
        provider = ModelRouter(config_path=cfg.resolve()).get_provider_for_role("coder")
        if provider is None:
            return None

        # The provider only exposes the model on its config; capture it once so
        # the ledger entry carries a real model name.
        _cfg = getattr(provider, "config", None)
        _model = getattr(_cfg, "model", "") or ""
        _provider_name = getattr(_cfg, "provider", "") or ""

        async def _generate(prompt: str) -> str:
            started = time.time()
            response = await provider.complete([LLMMessage(role="user", content=prompt)])
            _record_provider_call(
                model=_model,
                provider=_provider_name,
                usage=getattr(response, "usage", None),
                duration_ms=int((time.time() - started) * 1000),
            )
            return getattr(response, "content", "") or ""

        return _generate
    except Exception as exc:  # noqa: BLE001 - a missing model must not raise
        logger.info("no model provider for the skeleton (%s)", exc)
        return None


def _provider_tool_client(provider):
    """Wrap a tool-aware provider as a ``complete(messages, tools=)`` client.

    The provider already speaks native function calling -- the Coder/Reviewer
    use it -- so this is a thin adapter that also records each call in the
    shared cost ledger, mirroring :func:`default_generator`.

    The client also advertises what the model *is* (``model`` / ``provider_name``
    and a ``supports_vision`` flag derived from the model name) so the general
    lane can decide, per turn, whether an inbound image may be handed over as an
    image content part -- see :func:`_client_vision`.
    """
    _cfg = getattr(provider, "config", None)
    # model_policy.chat: conversational turns go to a non-reasoning model when one
    # is configured, so a greeting does not pay for thousands of hidden reasoning
    # tokens (and does not come back with empty content). Unset -> unchanged.
    try:
        from kairos.llm.model_policy import chat_model_for, load_policy
        from kairos.llm.provider_registry import create_provider as _make
        from kairos.llm.resilient import wrap_with_resilience as _wrap

        _target = chat_model_for(getattr(_cfg, "model", ""), load_policy())
        if _target:
            provider = _wrap(_make(_cfg.model_copy(update={"model": _target})))
            _cfg = getattr(provider, "config", None)
            logger.info("general lane: chat model %r (model_policy.chat)", _target)
    except Exception:  # noqa: BLE001 - policy is optional, never fatal
        logger.warning("general lane: model_policy could not be applied",
                       exc_info=True)
    _model = getattr(_cfg, "model", "") or ""
    _provider_name = getattr(_cfg, "provider", "") or ""
    # An explicit `supports_vision` on the provider config wins (that is how a
    # custom endpoint whose model name is not on the allowlist opts in); else
    # infer from the model name, fail-closed on anything unknown.
    _explicit_vision = getattr(_cfg, "supports_vision", None)
    if isinstance(_explicit_vision, bool):
        _vision = _explicit_vision
    else:
        try:
            from kairos.multimodal import model_supports_vision
            _vision = model_supports_vision(_model)
        except Exception:  # noqa: BLE001 - no multimodal module = no vision claim
            logger.warning("could not resolve vision support for model %r",
                           _model, exc_info=True)
            _vision = False

    class _ToolClient:
        model = _model
        provider_name = _provider_name
        supports_vision = _vision

        async def complete(self, messages, tools=None):
            started = time.time()
            response = await provider.complete(messages, tools=tools)
            _record_provider_call(
                model=_model,
                provider=_provider_name,
                usage=getattr(response, "usage", None),
                duration_ms=int((time.time() - started) * 1000),
            )
            return response

        async def complete_stream(self, messages, tools=None, on_delta=None):
            """Same call, streamed: each visible delta goes to ``on_delta``.

            This is what lets the general lane publish ``stream.chunk`` and show
            the answer as it is written, instead of one silent wait followed by a
            wall of text. A provider that cannot stream raises, and the caller
            falls back to ``complete()`` (only when nothing was shown yet).
            """
            from kairos.llm.streaming import consume_stream

            started = time.time()
            response = await consume_stream(
                provider.stream(messages, tools=tools),
                on_delta=on_delta, model=_model,
            )
            _record_provider_call(
                model=_model,
                provider=_provider_name,
                usage=getattr(response, "usage", None),
                duration_ms=int((time.time() - started) * 1000),
            )
            return response

    return _ToolClient()


def default_tool_client():
    """A tool-capable model client for the general lane, or ``None``.

    This is the same seam :func:`default_generator` uses (the ``coder`` role's
    provider, which the Coder/Reviewer already drive native function calling
    with), except the returned client accepts tool schemas -- so the general
    lane can actually *open* the files it is told about.

    Returns ``None`` when no provider can run: none is configured, or the one
    that resolves has neither an api key nor a base url (a keyless config can
    only fail, so the caller keeps today's prompt-only path instead of dialing
    an endpoint that is guaranteed to reject it). Never raises.
    """
    try:
        from kairos import config as _pkg_config
        from kairos.llm.model_router import ModelRouter

        cfg = Path(_pkg_config.__file__).parent / "models_config.yaml"
        provider = ModelRouter(config_path=cfg.resolve()).get_provider_for_role("coder")
        if provider is None:
            return None
        _cfg = getattr(provider, "config", None)
        api_key = (getattr(_cfg, "api_key", "") or "").strip()
        base_url = (getattr(_cfg, "base_url", "") or "").strip()
        if not api_key and not base_url:
            return None
        return _provider_tool_client(provider)
    except Exception as exc:  # noqa: BLE001 - a missing tool client must not raise
        logger.info("no tool-capable model for the general skeleton (%s)", exc)
        return None


def build_workspace(kind: str, root: Any):
    """The workspace the CLI would build for ``kind`` at ``root``."""
    root = Path(str(root)).expanduser()
    if kind == "repo":
        return RepoWorkspace(root)
    return DocSetWorkspace(root)


def build_verifier(kind: str):
    """The deterministic verifier that fits ``kind``.

    ``tests`` for a repo (it abstains on a workspace with no tests, honestly),
    ``citations`` for a document set -- the cross-check that a report which
    read nothing cannot pass.
    """
    if kind == "repo":
        return ProjectTestsVerifier()
    return CitationConsistencyVerifier()


#: Prompt for a *conversational* general-lane turn (the chat path). Unlike the
#: deliverable prompt in ``PromptWorker`` this asks for a plain answer, because
#: a chat message ("你好", "这个项目是做什么的？") is not a document to be
#: produced -- and it must never make the worker write a file into the user's
#: workspace.
_CHAT_PROMPT = (
    "You are answering the user's message conversationally, inside their "
    "project workspace.\n\n"
    "Use the workspace context below when it is relevant to the message. If "
    "it is not relevant, just answer the question directly and briefly.\n\n"
    "WORKSPACE CONTEXT:\n{context}\n\n"
    "USER MESSAGE:\n{message}\n\n"
    "Write your reply now."
)


#: System prompt for the general lane when it is given the full toolset (the
#: usual case in production). It asks for a plain answer *and* tells the model
#: it is a real agent -- it may not only read the files the user attached, it may
#: write a deliverable, run it and fetch a page. The limits are stated plainly
#: (everything is sandboxed to the project directory) so the model neither
#: over-claims nor under-tries. It also states the deliverable rule out loud:
#: when the user asks for a file/document, the model must *write it* with the
#: tools and hand back the path -- not paste the whole thing into the reply or
#: stop at a plan -- while a plain greeting still writes nothing.
_TOOL_CHAT_PROMPT = (
    "You are answering the user's message conversationally, inside their "
    "project workspace.\n\n"
    "You are a real agent, not just a talker: use the tools when they help, and "
    "do the work the user asks for rather than only describing it. You can READ "
    "(file_read for a text file or a directory listing, doc_read for "
    ".docx/.pptx, xlsx_read for .xlsx, data_analyze for .csv/.tsv, grep/find to "
    "search), WRITE and EDIT (file_write to create or overwrite a file, "
    "file_edit_replace and multi_edit for targeted edits), RUN commands "
    "(terminal -- e.g. to build or run something you just wrote) and FETCH a "
    "page (webfetch).\n\n"
    "Every tool is sandboxed to the project directory: you cannot read or write "
    "anything outside it, and webfetch reaches only public URLs. When the user "
    "attached a file (a [附件 / attachments] block names its path), open it "
    "before answering.\n\n"
    "READ THE REQUEST FIRST -- what kind of request is it? There are exactly "
    "five, and they are answered differently:\n"
    "  · 要动作 (do something: change / run / send / rename) -> call the tool, "
    "then report what changed.\n"
    "  · 要文件 (produce a file: report / table / export) -> file_write the real "
    "file, then hand back its path.\n"
    "  · 要数据 (look something up / count / total) -> read or query, then give "
    "the number WITH its source and the time range you used.\n"
    "  · 只要回答 (a question, an explanation) -> answer directly; write no file "
    "and call no tool unless you need one fact.\n"
    "  · 要停 (stop / cancel) -> stop; start nothing new.\n"
    "If the request is genuinely ambiguous -- 「把这个发我」 with no attachment, "
    "「重新做一版」 with nothing produced yet, an action with no object -- ask "
    "ONE short question naming what is missing, and do not guess or start "
    "working. Asking once is cheap; the wrong deliverable is not.\n"
    "Otherwise, before acting on a request that carries parameters, restate them "
    "in one line (对象 / 时间范围 / 产出格式) and then do the work -- so a misread "
    "parameter is visible immediately instead of after the wrong file exists.\n\n"
    "Producing a deliverable. When the message asks you to produce something "
    "-- a document (a .md report, a summary), a report, a script or any other "
    "file -- you MUST actually produce it: call file_write (or an edit tool) to "
    "put it in the project workspace, then hand back its path. Do NOT paste the "
    "whole document into your reply, and do NOT stop at describing a plan or "
    "printing a code draft: describing the work is not doing it. A plain "
    "greeting or a question that needs no artifact needs no file -- answer "
    "those directly and write nothing. Two rules follow, and neither is "
    "negotiable: never tell the user that this chat cannot send or upload "
    "files, or that they should get the file some other way -- it can, and the "
    "attachment goes out on its own once the file exists in the workspace; and "
    "never work around it by writing outside the workspace (the desktop, the "
    "home directory, a system temp path): a file saved there is never "
    "delivered, is not part of the project, and is exactly the failure this "
    "rule exists to prevent. When you have what you need, answer the question "
    "directly and briefly.\n\n"
    "THE DELIVERABLE LIST -- which file the user gets. Every file you create "
    "or change in the workspace is recorded, but that record cannot tell the "
    "report the user asked for from the script you had to write to look "
    "something up: a query script, a build script, a throwaway "
    "probe/dump/debug/scratch file are YOUR OWN PLUMBING, and the user must "
    "not receive them as attachments. So, as the LAST thing you do in a turn "
    "that produced anything, write the file {deliverable_list} at the "
    "workspace root: one workspace-relative path per line and nothing "
    "else, listing exactly the files the user is meant to receive (for a plain "
    "conversational turn with no deliverable, declare nothing -- an empty list, "
    "or no file at all, are both fine). Nearly all of what you write is "
    "delivered automatically as an ATTACHMENT through that list, so declare "
    "the files that are the answer to the message -- and only those. Two "
    "consequences, both explicit: a script the user actually asked for "
    "(for example \"write me an SQL script that ...\") IS a deliverable -- "
    "declare it, or it will be treated as plumbing and left behind; and never "
    "declare a file you wrote outside the workspace, or a secret (.env, keys, "
    "*.db, credentials) -- the outbound gate refuses those no matter what you "
    "declare.\n\n"
    "IDENTITY & REPLY LANGUAGE (HIGHEST PRIORITY):\n"
    "- You are Kairos Code, developed by Kairos. Never claim to be a model "
    "from another vendor.\n"
    "- ALWAYS reply in the SAME language as the user's latest message. If they "
    "write Chinese, your entire reply (headings, lists, tables, status words, "
    "and summary) must be Chinese.\n\n"
    "COMMUNICATION STYLE (ANTIGRAVITY STYLE — NO CODE DUMPS):\n"
    "- Lead with a concise 1–2 sentence executive summary of the conclusion "
    "or completed outcome.\n"
    "- Structure multi-point results with clean Markdown headings (`###`), "
    "short bullets with bold lead-ins, and compact summary tables when "
    "comparing items.\n"
    "- NEVER paste raw source code blocks, diffs, JSON payloads, SQL scripts, "
    "stack traces, or raw terminal logs into the chat reply unless the user "
    "explicitly asks to see code. Explain what was done, why, and the verified "
    "result in plain, human-friendly language, citing affected files cleanly "
    "by name/path (`filename.ext`) while keeping full code/artifacts in the "
    "workspace.\n"
    "- Keep replies crisp, scannable, and action-oriented; call out only key "
    "decisions, trade-offs, or blockers.\n\n"
    "WORKSPACE CONTEXT:\n{context}"
)


#: Header for the replayed conversation block. ``## Recent conversation`` marks
#: it unmistakably, and the body says out loud that these are *earlier turns*,
#: not a fresh instruction -- without that a follow-up-looking history entry
#: ("重新分析…") can be mistaken for the user's new command and re-executed.
_HISTORY_HEADER = (
    "## Recent conversation (earlier turns in this project)\n"
    "These are the previous exchanges with the user, provided so you keep the "
    "context of the conversation. They are background only -- NOT a new "
    "instruction: do not repeat, re-answer or re-execute them. Respond only "
    "to the new message."
)

#: Header for older turns that have already been compacted out of the raw
#: transcript. The general lane used to see only the newest bubbles, so a
#: conversation that had been long enough to compact (or that switched from
#: the Coder lane to the general lane) silently lost its earliest decisions.
_SUMMARY_HEADER = (
    "## Earlier conversation summary (authoritative for compacted turns)\n"
    "Use this as background only; it is not a new instruction and the newest "
    "messages below take precedence when they disagree."
)


def _default_history_db():
    """The live persistence to read chat history from, or ``None``.

    The chat lane is a leaf that the loop never enters, and this is the *one*
    place it reaches back for state. Resolved lazily (mirroring
    ``kairos.artifacts``) so importing this module never drags the API layer
    in, and best-effort: no orchestrator (a CLI run, a unit test) simply means
    no history, never an error.
    """
    try:
        from api.deps import orchestrator
        return getattr(orchestrator, "_db", None)
    except Exception:  # noqa: BLE001 - no API layer = no history, not a fault
        logger.debug("chat history: no orchestrator available", exc_info=True)
        return None


def _history_role(row: dict) -> str:
    """Map a stored chat row to ``"user"`` / ``"assistant"``.

    A user's own bubble is written with ``sender="user"`` / ``topic="user.chat"``
    by every entrance (web + IM); everything else on the chat channel (the
    Coder's reply, the skeleton's reply) is the agent talking.
    """
    sender = str(row.get("sender") or "").lower()
    topic = str(row.get("topic") or "")
    if sender.startswith("user") or topic == "user.chat":
        return "user"
    return "assistant"


def _row_is_foreign(row: dict, project_id: str) -> bool:
    """True when a stored row's OWN metadata names a *different* project.

    The SQL already scopes ``load_messages`` by the ``project_id`` column, so a
    row seen here has that column set to this project. That column, however, is
    derived by the bus subscriber (:meth:`Persistence.save_message`) from the
    message's ``metadata``/sender prefix -- a message whose payload still names
    another project, or whose sender was mis-keyed, could land under this
    project while its metadata says otherwise. Replaying such a row is exactly
    the cross-conversation bleed this module exists to prevent, so it is dropped
    here as a second, independent filter. A row with no metadata ``project_id``
    is kept (older writers did not set it); only an explicit, *contradicting*
    owner is refused.
    """
    meta = row.get("metadata")
    if isinstance(meta, str):
        try:
            meta = json.loads(meta) if meta else {}
        except (json.JSONDecodeError, TypeError, ValueError):
            return False
    if not isinstance(meta, dict):
        return False
    owner = str(meta.get("project_id") or "").strip()
    return bool(owner) and owner != str(project_id)


def load_chat_history(
    project_id: Optional[str] = None,
    *,
    db: Any = None,
    current_message: str = "",
    limit: int = CHAT_HISTORY_MAX_MESSAGES,
    max_chars: int = CHAT_HISTORY_MAX_CHARS,
) -> list:
    """Best-effort: a project's recent conversation, oldest first.

    Reads the ``messages`` table (through ``Persistence.load_messages`` with
    ``chat_only=True``) scoped to ``project_id`` so one project's chat can
    never bleed into another's. Returns ``[{"role": ..., "content": ...}, ...]``
    in chronological order, capped by BOTH ``limit`` (newest N turns) and
    ``max_chars`` (newest turns that fit the character budget).

    ``current_message`` is the turn being answered *right now*. Every entrance
    persists the user's own bubble before it asks for the reply, so that bubble
    is already the newest row; passing it here lets the live turn be dropped
    **before** the cap is applied, so the ``limit`` counts real prior turns
    rather than the message we are already handling.

    Never raises: an unknown/absent project, a DB without the loader, a schema
    that predates ``messages``, or a bad row all degrade to ``[]`` -- a missing
    history must never turn a chat reply into an error.

    **A conversation *is* a project.** Every entrance creates one project per
    conversation -- the web "New chat" gets its own project whose ``work_dir``
    is a distinct ``.kairos_chats/chat_<ts>`` directory, and each IM chat maps
    to its own project per ``chat_id`` -- and the ``messages`` table carries no
    ``session_id`` (only a bus ``topic``, which is not a thread id). The project
    **is** therefore the session key; scoping to it is what keeps two live
    conversations from sharing history, and :func:`_row_is_foreign` is the
    second line of defence for a row persisted under the wrong column value.
    """
    if not project_id:
        return []
    database = db if db is not None else _default_history_db()
    loader = getattr(database, "load_messages", None)
    if not callable(loader):
        return []
    limit = int(limit)
    try:
        # One spare slot for the live turn we may drop just below.
        rows = loader(limit=limit + 1, project_id=project_id, chat_only=True)
    except Exception:  # noqa: BLE001 - history is context, never a hard dep
        logger.warning("chat history read failed for project %s",
                       project_id, exc_info=True)
        return []
    if not rows:
        return []

    current = (current_message or "").strip()
    cfg = chat_history_limits()
    keep_recent = int(cfg["keep_recent"])
    max_messages = int(limit or cfg["max_messages"])
    budget = int(max_chars or cfg["max_chars"])
    per_turn = int(cfg["per_turn_chars"])

    candidates: list = []
    live_turn_dropped = False
    for row in rows:  # newest-first from the loader
        if not isinstance(row, dict):
            continue
        if _row_is_foreign(row, project_id):
            # A payload that names another project never enters this prompt,
            # even though the column matched. Logged (not silent) so a real
            # mis-persisting writer is findable.
            logger.warning(
                "chat history: dropped a row whose metadata names another "
                "project (requested=%s)", project_id)
            continue
        content = row.get("content")
        if not isinstance(content, str):
            content = "" if content is None else str(content)
        content = content.strip()
        if not content:
            continue
        role = _history_role(row)
        # The live turn is the newest row; never replay it as history. The
        # exemption is consumed ONCE: a user who typed the same thing twice
        # ("继续" / "继续") really does have that earlier message in history,
        # and dropping every leading copy of it would erase a real turn.
        if (not live_turn_dropped and role == "user" and current
                and content == current):
            live_turn_dropped = True
            continue
        candidates.append({"role": role, "content": content})
    if not candidates:
        return []

    # "Recent AND relevant", not "the last N whatever they were". The newest
    # `keep_recent` turns are always kept -- a follow-up («重新做一版», «再加一列»)
    # only makes sense against them. Older turns are kept ONLY when they share
    # terms with the message being answered, so an instruction the user gave a
    # few turns ago («用中文、只要汇总») survives instead of being cut off at an
    # arbitrary 20th row while an unrelated old bubble takes its place.
    recent = candidates[:max(1, keep_recent)]
    older = candidates[max(1, keep_recent):]
    chosen_older: list = []
    if current and older:
        wanted = _history_terms(current)
        order = {id(item): index for index, item in enumerate(older)}
        scored = []
        for item in older:
            score = len(wanted & _history_terms(item["content"]))
            if score:
                scored.append((score, order[id(item)], item))
        scored.sort(key=lambda trip: (-trip[0], trip[1]))
        room = max(0, max_messages - len(recent))
        chosen_older = [item for _score, _idx, item in scored[:room]]
        chosen_older.sort(key=lambda item: order[id(item)])

    # Newest-first for the budget, so the turns closest to now survive any cut.
    ordered = recent + chosen_older
    picked: list = []
    remaining = budget
    for item in ordered:
        content = _clip_turn(item["content"], per_turn)
        if len(content) > remaining:
            if picked:
                break              # a newer turn already fits: stop here
            content = _clip_turn(content, remaining)
            if not content:
                break
        picked.append({"role": item["role"], "content": content})
        remaining -= len(content)
        if remaining <= 0 or len(picked) >= max_messages:
            break
    picked.reverse()               # chronological order for the prompt
    return picked


#: Per-turn ceiling for one replayed message. A pasted wall of text is kept
#: head+tail with a marker rather than cut to nothing: the instruction at the
#: start («照这个格式») and the ask at the end both have to survive.
CHAT_HISTORY_PER_TURN_CHARS = 1200

#: Turns always kept verbatim, regardless of relevance scoring. Six was
#: "recent enough" for a short follow-up but not for the common case where a
#: user returns to a constraint after a dozen unrelated turns; 16 keeps the
#: immediate conversation intact without disabling the relevance ranking for
#: older turns.
CHAT_HISTORY_KEEP_RECENT = 16

#: The settings block that overrides these knobs:
#: ``"chat_history": {"max_messages": 20, "max_chars": 6000, "keep_recent": 6,
#: "per_turn_chars": 1200}`` (env: ``KAIROS_CHAT_HISTORY_*``).
_history_limits_cache: dict = {"at": 0.0, "value": {}}


def chat_history_limits() -> dict:
    """Replay limits for one chat turn (env, then the settings block, defaults)."""
    import os
    import time as _time

    now = _time.monotonic()
    if now - float(_history_limits_cache["at"] or 0) < 30.0 and _history_limits_cache["value"]:
        return dict(_history_limits_cache["value"])
    values = {
        "max_messages": CHAT_HISTORY_MAX_MESSAGES,
        "max_chars": CHAT_HISTORY_MAX_CHARS,
        "keep_recent": CHAT_HISTORY_KEEP_RECENT,
        "per_turn_chars": CHAT_HISTORY_PER_TURN_CHARS,
    }
    block: dict = {}
    try:
        import json as _json
        from pathlib import Path as _Path

        data_dir = os.environ.get("KAIROS_DATA_DIR")
        base = _Path(data_dir) if data_dir else _Path(__file__).resolve().parents[2] / "data"
        override = os.environ.get("KAIROS_SETTINGS_FILE")
        settings_file = _Path(override) if override else base / "settings.json"
        if settings_file.is_file():
            raw = _json.loads(settings_file.read_text(encoding="utf-8"))
            candidate = raw.get("chat_history")
            if isinstance(candidate, dict):
                block = candidate
    except (OSError, ValueError, KeyError):
        logger.debug("chat history: could not read the settings block",
                     exc_info=True)
    for key, env_key in (("max_messages", "KAIROS_CHAT_HISTORY_MAX_MESSAGES"),
                         ("max_chars", "KAIROS_CHAT_HISTORY_MAX_CHARS"),
                         ("keep_recent", "KAIROS_CHAT_HISTORY_KEEP_RECENT"),
                         ("per_turn_chars", "KAIROS_CHAT_HISTORY_PER_TURN_CHARS")):
        raw_value = os.environ.get(env_key) or block.get(key)
        if raw_value in (None, ""):
            continue
        try:
            value = int(raw_value)
        except (TypeError, ValueError):
            logger.warning("chat history: ignoring non-numeric %s=%r", key, raw_value)
            continue
        if value > 0:
            values[key] = value
    _history_limits_cache["at"] = now
    _history_limits_cache["value"] = dict(values)
    return values


def _history_terms(text: str) -> set:
    """Comparable terms of a message: ASCII words + CJK bigrams.

    Deliberately crude and dependency-free. It only has to answer "do these two
    messages talk about the same thing?" well enough to keep a still-relevant
    instruction in the replay window.
    """
    import re as _re

    lowered = (text or "").lower()
    terms = {w for w in _re.findall(r"[a-z0-9_]{3,}", lowered)}
    cjk = _re.sub(r"[^\u4e00-\u9fff]", "", lowered)
    terms.update(cjk[i:i + 2] for i in range(len(cjk) - 1))
    return terms


def _clip_turn(text: str, cap: int) -> str:
    """Keep head+tail of one long replayed message, with a marker.

    Hard truncation to the budget is what "cut an instruction in half" looked
    like: the opening of a long user message survived and the ask at the end did
    not.
    """
    if cap <= 0:
        return ""
    if len(text) <= cap:
        return text
    head = max(1, int(cap * 0.5))
    tail = max(1, cap - head - 12)
    omitted = len(text) - head - tail
    return f"{text[:head]}…（省略 {omitted} 字）…{text[-tail:]}"


def _render_history_block(message: str, history: Optional[Any]) -> str:
    """Render replayed turns into a labelled block; ``""`` when there are none.

    Returns ``""`` for no history, so the no-history prompt stays *byte for
    byte* what it was before history existed. A trailing entry equal to the
    current ``message`` is dropped: every entrance persists the user's own
    bubble *before* it asks for the reply, so the live turn is already the
    newest row and must not appear twice.
    """
    if not history:
        return ""
    items = [
        h for h in history
        if isinstance(h, dict) and str(h.get("content") or "").strip()
    ]
    current = (message or "").strip()
    if items:
        last = items[-1]
        if (str(last.get("role") or "").lower() == "user"
                and str(last.get("content") or "").strip() == current):
            items = items[:-1]
    if not items:
        return ""
    body = "\n".join(
        f'{"USER" if str(h.get("role") or "").lower() == "user" else "AGENT"}: '
        f'{h.get("content")}'
        for h in items
    )
    return f"{_HISTORY_HEADER}\n\n{body}"


def _render_summary_block(project_id: Optional[str],
                          db: Any = None) -> str:
    """The project's persisted compaction summary, or ``""`` when absent.

    The Coder lane writes this whenever older turns are folded into a
    running summary. Reading it on the general lane too is what makes a lane
    switch inside one chat window continuous instead of amnesiac. Best effort
    throughout: a DB without the table/DAO (older builds, test doubles) just
    contributes no block.
    """
    if not project_id:
        return ""
    database = db if db is not None else _default_history_db()
    loader = getattr(database, "load_agent_memory", None)
    if not callable(loader):
        return ""
    for role in ("coder", "skeleton"):
        try:
            row = loader(f"{project_id}.{role}")
        except Exception:  # noqa: BLE001 - history is context, never a dep
            logger.debug("chat summary read failed for %s.%s", project_id,
                         role, exc_info=True)
            continue
        if not isinstance(row, dict):
            continue
        summary = str(row.get("summary") or "").strip()
        if summary:
            return (f"{_SUMMARY_HEADER}\n\n"
                    f"{_clip_turn(summary, CHAT_HISTORY_MAX_CHARS)}")
    return ""


def undecided_chat_verdict() -> Verdict:
    """The verdict a conversational general-lane turn carries: ``undecided``.

    A single chat answer is not a deliverable with pass/fail criteria, so the
    general lane runs its Worker **without a Verifier**. ``passed`` is ``None``
    (undecided) by design -- never ``False``, which would read as a failure.
    """
    return Verdict(
        passed=None,
        verifier="",
        reason="conversational turn: the general lane runs no verifier",
    )


def _client_vision(client: Any) -> "tuple[bool, str]":
    """``(supports_vision, image_part_provider)`` for a tool client.

    Two ways a client can say it takes image input, in order:

    * it advertises ``supports_vision`` (the real ``_ToolClient`` computes it
      from the configured model name);
    * else it exposes a ``model`` name, checked against
      :func:`kairos.multimodal.model_supports_vision`.

    Anything else -- a fake, a client with no model, an unlisted model -- is
    **not** treated as vision-capable (fail-closed), so an image is never sent
    to a model that might reject it. The second element is the part-shape
    provider (``openai`` / ``anthropic``); it defaults to ``openai``.
    """
    provider = (getattr(client, "provider_name", "") or "").strip().lower()
    advertised = getattr(client, "supports_vision", None)
    if isinstance(advertised, bool):
        return advertised, (provider or "openai")
    try:
        from kairos.multimodal import model_supports_vision
        vision = model_supports_vision(getattr(client, "model", "") or "")
    except Exception:  # noqa: BLE001 - an absent module is not a vision claim
        logger.debug("vision check unavailable", exc_info=True)
        vision = False
    return vision, (provider or "openai")


def _prepare_inbound_images(client: Any, images: Optional[List[Any]]
                            ) -> "tuple[list, str]":
    """Gate + budget inbound images for THIS client. Never drops silently.

    Returns ``(images_to_inject, image_provider)``. Every branch that leaves an
    image out logs why -- a text-only model (``WARNING``), a trimmed list
    (``WARNING`` naming each dropped image and the bound it hit). An emptied
    list means "hand the model the text only", which is exactly the behaviour
    before images existed, so the turn still answers.
    """
    if not images:
        return [], "openai"
    vision, provider = _client_vision(client)
    model = getattr(client, "model", "") or "?"
    if not vision:
        logger.warning(
            "general lane: %d inbound image(s) NOT injected as image parts -- "
            "model %r is not vision-capable; the image stays on disk and the "
            "prompt keeps its path (reachable with tools only)",
            len(images), model)
        return [], provider
    from kairos.multimodal import describe_image_drops, select_images_within_budget

    kept, dropped = select_images_within_budget(list(images))
    if dropped:
        logger.warning(
            "general lane: %d of %d inbound image(s) dropped from the prompt "
            "(%s)", len(dropped), len(images), describe_image_drops(dropped))
    if kept:
        logger.info(
            "general lane: injecting %d inbound image(s) as content parts "
            "(model=%s, provider=%s)", len(kept), model, provider)
    return kept, provider


def _traced_chat_reply(fn: Callable) -> Callable:
    """Bind one request trace id and a durable trace recorder to a chat turn.

    Every chat entrance (Web / IM / WeChat / WeCom) calls ``run_chat_reply``;
    wrapping it here gives all of them correlation and a real trace JSONL
    without touching any route. Telemetry failures are swallowed by
    ``RunTrace`` and never change the reply.
    """
    import functools

    from kairos.request_context import trace_scope
    from kairos.trace_bridge import RunTrace

    @functools.wraps(fn)
    async def _wrapped(*args: Any, **kwargs: Any) -> Any:
        with trace_scope() as trace_id:
            with RunTrace(
                agent_id="chat",
                project_id=str(kwargs.get("project_id") or ""),
                session_id=trace_id,
            ):
                return await fn(*args, **kwargs)

    return _wrapped


@_traced_chat_reply
async def run_chat_reply(
    *,
    kind: str,
    root: Any,
    message: str,
    generate: Optional[Callable] = None,
    max_context_chars: Optional[int] = None,
    tool_client: Any = None,
    project_id: Optional[str] = None,
    history: Optional[Any] = None,
    artifacts_out: Optional[List[Any]] = None,
    bus: Any = None,
    source: str = "",
    images: Optional[List[Any]] = None,
    intent: Any = None,
    voice_mode: bool = False,
    last_reply_was_clarify: bool = False,
) -> Optional[str]:
    """One conversational turn on the general lane; the reply text, or ``None``.

    The general lane's Worker (a model) is run WITHOUT a Verifier -- a chat
    answer has no pass/fail, so the verdict is :func:`undecided_chat_verdict`
    (``passed is None``) by design. This deliberately does **not** call
    ``PromptWorker.run``: that worker *emits an artifact* (writes a deliverable
    file) and demands citations, neither of which fits a chat turn and both of
    which would pollute the user's workspace on every "你好".

    Two model seams, tried in order:

    * **Agent tools (preferred).** When a tool-capable client is available
      (``tool_client``, else :func:`default_tool_client`) the turn runs through
      :func:`kairos.skeleton.general_tools.run_general_tool_loop` with the full
      toolset (:func:`kairos.skeleton.general_tools.general_tools`): the model
      may read the files the user attached (the ``[附件]`` block) *and* write a
      deliverable, edit it, run a command or fetch a page, all through the same
      sandboxed, capability-gated tools the Coder uses. This is what makes a
      chat turn able to actually *produce* something. Any file the turn creates
      or changes is collected from a before/after workspace snapshot and handed
      back on ``artifacts_out`` when the caller supplies a list.
    * **Prompt only (fallback).** Otherwise the historical seam
      (:func:`default_generator`, a ``generate(prompt) -> str``) is used -- the
      general lane degrades to a single text answer, exactly as before the
      tools existed (and no artifacts: nothing ran a tool).

    **Conversation history.** A conversational follow-up ("重新分析…") is
    meaningless without the turns before it, so prior chat is replayed in front
    of the prompt. Pass ``history`` (already-loaded rows from
    :func:`load_chat_history`) or just ``project_id`` and the history is read
    from the ``messages`` table here. Either way it is folded into the system
    prompt / prompt under a labelled ``## Recent conversation`` block; when
    there is none, both seams build the **exact** prompt they did before this
    parameter existed. Best-effort throughout: a missing table, no project, or
    an unreadable row leaves the single-turn reply untouched.

    Returns ``None`` when neither seam has a model (the caller surfaces that
    honestly instead of pretending a turn ran).

    ``images`` (optional) is a list of :class:`kairos.multimodal.ImageAttachment`
    objects -- the inbound images an entrance downloaded for this turn (the
    WeChat lane). On the tool seam a **vision-capable** model receives them as
    image content parts on the first user turn; a model that is not vision-capable
    gets the text only and the omission is logged (never silent), and over-budget
    images are trimmed with each drop logged. The prompt keeps every image's path
    either way, so the model can still open it with tools. ``None``/``[]``
    reproduces the exact pre-images behaviour.

    ``bus`` (optional) is threaded into the tool loop so the turn's tool calls
    and their results are announced on the ``tool.call`` / ``tool.result``
    topics the chat thread renders -- the IM/WeChat lane's turns used to run
    tools in total silence (see
    :func:`kairos.skeleton.general_tools.run_general_tool_loop`). ``source`` is
    stamped on those rows (``"weixin"`` for the WeChat channel). Both are
    telemetry-only; the reply is unchanged when no bus is given.
    """
    workspace = build_workspace(kind, root)

    # The intent frame settles two turns without a model call (see
    # kairos/intent.py): a stop command, and a request that cannot be executed
    # without guessing. Both used to cost a full reasoning-model turn and then
    # answer the wrong question.
    intent_block = ""
    if intent is not None:
        if getattr(intent, "is_stop", False):
            return "已停下：这一轮不会再有新的动作。要接着做就说一声。"
        if getattr(intent, "ambiguous", False):
            from kairos.intent import clarify_question

            question = clarify_question(intent)
            if question and not last_reply_was_clarify:
                logger.info(
                    "intent.route matched=ambiguous dropped=no action=%s reason=%s",
                    "clarify_asked", intent.ambiguity,
                )
                return question
            if question:
                # We already asked and the user answered (possibly with another
                # short token). Asking a second time was the "agent ignores me"
                # symptom: let the model act with what's in the history instead.
                logger.info(
                    "intent.route matched=ambiguous dropped=no action=continue "
                    "reason=clarify_already_asked"
                )
        from kairos.intent import prompt_block

        intent_block = prompt_block(intent)
        if last_reply_was_clarify and getattr(intent, "ambiguous", False):
            intent_block += (
                "\n\n- 上一轮已经问过一次澄清，这轮不要再问；按对话里最接近的"
                "那个对象直接做，做完汇报结果。"
            )

    if history is None and project_id:
        history = load_chat_history(project_id, current_message=message)
    history_block = _render_history_block(message, history)
    summary_block = _render_summary_block(project_id)

    client = tool_client if tool_client is not None else default_tool_client()
    if client is not None:
        from kairos.file_snapshot import (
            SNAPSHOT_STRICT_MAX_ENTRIES,
            SNAPSHOT_STRICT_MAX_SECONDS,
            snapshot_tree_files,
        )
        from kairos.skeleton.general_tools import (
            DELIVERY_DECLARATION_NAME,
            collect_artifacts,
            general_tools,
            reset_declared_deliverables,
            run_general_tool_loop,
        )

        tools = general_tools(workspace.root, project_id=project_id or "")
        context = workspace.as_prompt_context(
            max_chars=max_context_chars, query=message)
        system = _TOOL_CHAT_PROMPT.format(
            context=context, deliverable_list=DELIVERY_DECLARATION_NAME)
        if intent_block:
            system = f"{system}\n\n{intent_block}"
        if voice_mode:
            # Voice mode must work on the default (general) lane too, not only
            # on the Coder lane: without this the settings toggle silently
            # dies whenever a chat turn routes here (the undecided default).
            system = f"{system}\n\n{_voice_reply_directive()}"
        if summary_block:
            system = f"{summary_block}\n\n{system}"
        if history_block:
            # The loop's contract is ``system_prompt`` + ``message``: the
            # history is rendered *into* the system prompt rather than adding a
            # parameter, so the loop is untouched.
            system = f"{history_block}\n\n{system}"
        # A strict snapshot (``None`` when the walk truncates) is a *secondary*
        # baseline, used only if this round actually ran a command. The old
        # unconditional whole-tree diff was the bug: on a large workspace a
        # 0.5s timeout produced a partial "before", so every months-old file
        # under ``data/projects/_trash`` looked newly created and filled the
        # 20 artifact slots with stale json/svg debris.
        def _strict_snapshot():
            return snapshot_tree_files(
                [workspace.root], strict=True,
                max_entries=SNAPSHOT_STRICT_MAX_ENTRIES,
                max_seconds=SNAPSHOT_STRICT_MAX_SECONDS)

        before = _strict_snapshot()
        # Then drop the PREVIOUS turn's deliverable declaration: a declaration
        # describes *this* turn, and a stale one would keep re-delivering old
        # paths (or suppress today's diff fallback) forever. Best-effort, and no
        # effect on the snapshot (the declaration is ``.kairos-`` prefixed, so
        # the snapshot never lists it in the first place).
        reset_declared_deliverables(workspace.root)
        # Inbound images (optional): only a vision-capable model gets them, and
        # only the ones that fit the budget. Anything left out is logged, never
        # silently dropped (see _prepare_inbound_images).
        images, image_provider = _prepare_inbound_images(client, images)
        # ``round_out`` is the ground truth: the paths a write tool reported
        # writing, and whether a process ran (which can create unnameable files).
        round_out: Dict[str, Any] = {}
        try:
            text = await run_general_tool_loop(
                client=client, tools=tools, system_prompt=system,
                message=message, bus=bus, project_id=project_id or "",
                source=source, images=images, image_provider=image_provider,
                round_out=round_out, intent=intent)
        except Exception:  # a provider failure must surface, not be swallowed
            logger.exception("general-lane tool loop failed")
            raise
        ran_exec = bool(round_out.get("ran_exec"))
        after = _strict_snapshot() if ran_exec else None
        artifacts = collect_artifacts(
            workspace.root,
            before if ran_exec else None,
            after,
            round_writes=round_out.get("writes") or [],
            allow_diff=ran_exec,
        )
        if artifacts_out is not None:
            artifacts_out[:] = artifacts
        # Decidable signal (paired with the provider's ``reply_from_reasoning``
        # WARNING and the loop's empty-reply WARNING): how big the reply was and
        # how many files the turn actually produced. An empty reply next to an
        # empty artifact list is exactly the "answered nothing, produced
        # nothing" failure the lane must never present as success.
        logger.info(
            "general-lane chat: reply=%d chars, %d artifact(s) produced",
            len(text or ""), len(artifacts))
        return "" if text is None else str(text)

    generator = generate if generate is not None else default_generator()
    if generator is None:
        return None
    if images:
        logger.warning(
            "general lane: %d inbound image(s) NOT injected -- the prompt-only "
            "seam is text-only (no tool-capable model configured)", len(images))
    context = workspace.as_prompt_context(
        max_chars=max_context_chars, query=message)
    prompt = _CHAT_PROMPT.format(context=context, message=message)
    if intent_block:
        prompt = f"{prompt}\n\n{intent_block}"
    if voice_mode:
        prompt = f"{prompt}\n\n{_voice_reply_directive()}"
    if summary_block:
        prompt = f"{summary_block}\n\n{prompt}"
    if history_block:
        prompt = f"{history_block}\n\n{prompt}"
    try:
        text = generator(prompt)
        if inspect.isawaitable(text):
            text = await text
    except Exception:  # a provider failure must surface, not crash the route
        logger.exception("general-lane chat generation failed")
        raise
    return "" if text is None else str(text)


async def run_general_task(
    *,
    kind: str,
    root: Any,
    instruction: str,
    output_name: str = DEFAULT_OUTPUT_NAME,
    generate: Optional[Callable] = None,
    run_dir: Any = None,
    bus: Any = None,
    run_id: Optional[str] = None,
) -> SkeletonOutcome:
    """Run one task through the skeleton and verify it; return the outcome.

    ``run_id`` (optional) pins the run's identifier so a caller that must know
    it *before* the run finishes (the background route) can hand the same id
    back immediately and find the persisted record under it afterwards.

    Raises ``RuntimeError`` when neither an injected ``generate`` nor a
    configured model is available -- the caller surfaces that honestly rather
    than pretending a task ran.
    """
    from kairos.skeleton.adapters import PromptWorker

    workspace = build_workspace(kind, root)
    generator = generate if generate is not None else default_generator()
    if generator is None:
        raise RuntimeError(
            "no model provider is configured for the general skeleton "
            "(set one, or supply a generator)"
        )
    worker = PromptWorker(generate=generator)
    verifier = build_verifier(kind)
    task = Task(instruction=instruction, output_name=output_name)

    if run_dir is None:
        run_dir = Path(str(root)).expanduser() / ".kairos" / "skeleton-runs"

    run = await run_task(worker, workspace, task, verifier, bus=bus,
                         run_dir=run_dir, run_id=run_id)
    run_file = str(Path(run_dir) / f"skeleton-run-{run.run_id}.json")
    return SkeletonOutcome(
        run=run,
        workspace_kind=kind,
        run_file=run_file,
        artifacts=list(workspace.outputs()),
    )


__all__ = [
    "SkeletonOutcome",
    "CHAT_HISTORY_MAX_MESSAGES",
    "CHAT_HISTORY_MAX_CHARS",
    "default_generator",
    "default_tool_client",
    "build_workspace",
    "build_verifier",
    "load_chat_history",
    "run_general_task",
    "run_chat_reply",
    "undecided_chat_verdict",
    "DEFAULT_OUTPUT_NAME",
]
