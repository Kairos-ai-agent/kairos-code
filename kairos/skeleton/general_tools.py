"""The general chat lane as a *real* agent: the full toolset + its bounded loop.

Why this exists
---------------
The general lane (``kairos/skeleton``) answers ordinary web/IM chat. Until now
it was handed only the **read-only** toolset (:mod:`kairos.skeleton.read_tools`),
so the one thing a user actually wants from a chat -- "produce the file",
"run it", "go fetch that page" -- was impossible: the model could not write, run
a command or reach the network. This module gives the lane the *complete*
toolset and a loop that drives it, so a chat turn can do real work and hand back
what it produced.

Same tools, same fences -- not a second policy
----------------------------------------------
Every tool here is the very class the Coder is wired with (``kairos/core/
orchestrator.py``), built with the **same sandbox root** the Coder's file tools
use. ``BaseTool.__init_subclass__`` routes every ``execute`` through the
capability gate (:func:`kairos.capabilities.assess`), so the project-directory
fence (:func:`kairos.tools.base.resolve_within_root`, honouring
``is_full_access()``), the webfetch SSRF guard (:mod:`kairos.netsec`) and the
terminal's always-deny heads all apply unchanged. There is no second path
policy and no way around the gate: a call is judged inside the tool.

Read-only stays read-only
-------------------------
:mod:`kairos.skeleton.read_tools` is left exactly as it was -- a read-only
primitive with its own tested loop. This module is the general lane's toolset;
the two do not share a filter, so neither can weaken the other.

What is *not* here (deliberate)
-------------------------------
``browser`` / ``computer_use`` (``EXTERNAL_WRITE``), ``spawn_subagent`` and MCP
tools are absent, and the loop refuses -- before executing -- any tool whose
resolved capabilities are not a subset of :data:`GENERAL_TOOL_CAPABILITIES`.
That keeps the lane to read + write + edit + run + fetch, and leaves the
higher-blast-radius capabilities to the Coder lane.
"""
from __future__ import annotations

import inspect
import json
import logging
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from kairos.capabilities import Capability, resolve_capabilities
from kairos.sentinel import authorize_tool
from kairos.taint import current_tracker
from kairos.tools.arg_normalize import normalize_tool_arguments
from kairos.tools.base import BaseTool, ToolResult, failure_kind_of

logger = logging.getLogger(__name__)

#: The capabilities the general chat lane may ever expose: read, write, edit
#: (all ``WRITE_FILE``), run a process, and reach the network. ``EXTERNAL_WRITE``
#: (a browser / the desktop / an MCP server) is *not* here -- the loop refuses
#: such a tool even if one were added to the list by mistake.
GENERAL_TOOL_CAPABILITIES = frozenset({
    Capability.READ_FILE,
    Capability.WRITE_FILE,
    Capability.EXEC_PROCESS,
    Capability.NETWORK,
})

#: How many model turns a single general-lane chat may spend on tools.
#:
#: Raised from the read-only lane's 6: that budget was sized for "open the
#: attachment a user pasted" (a handful of reads). A real agent turn is a
#: *task* -- read the input, write the file, run it, fix it, answer -- and 6 is
#: routinely too few to finish one, which is exactly the "chat that can't
#: actually do anything" the lane is being fixed for. 12 is deliberately
#: modest: large enough for read -> write -> run -> verify -> answer with a
#: retry or two, small enough that a runaway model cannot spin. It is bounded
#: *together with* :data:`MAX_TOOL_RESULT_CHARS`, so the injected transcript
#: stays inside the model's context budget (see that constant).
GENERAL_CHAT_MAX_TURNS = 12

#: The Coder lane already extends a chat that is still working
#: (``MAX_CHAT_CONTINUATIONS`` / ``MAX_PRODUCTIVE_CONTINUATIONS`` in
#: ``kairos/agents/base.py``). The general lane is the DEFAULT route for web
#: chat -- ``task_router.default_route()`` returns ``skeleton`` -- yet it used
#: to spend one ``GENERAL_CHAT_MAX_TURNS`` budget and then stop. A task that
#: needed read -> write -> verify -> fix simply ran out halfway and returned
#: "本轮工具预算已用尽", asking the user to say "继续". That is the single
#: biggest source of the "runs a bit, stops, writes a small report" complaint.
#: We give the same two bounded kinds of extension here: one for a segment
#: that only investigated, one for a segment that really wrote / executed.
GENERAL_CHAT_CONTINUATIONS = 3
GENERAL_CHAT_PRODUCTIVE_CONTINUATIONS = 6

#: Wall-clock ceiling for the whole general-lane turn, including all its
#: continuations. Per-model timeouts already bound a single call; without an
#: outer ceiling twelve tool rounds times four segments could still hold a
#: browser request for many minutes. 240s leaves the API's 300s deadline room
#: to publish a terminal event. 0 or negative disables it.
GENERAL_CHAT_TOTAL_BUDGET_S = 240.0

#: Cap on the characters of a single tool result written back into the model's
#: transcript. Without it, one ``terminal`` dump or a huge ``file_read`` repeated
#: across :data:`GENERAL_CHAT_MAX_TURNS` turns could push the window over its
#: budget -- the loop would keep calling the model with a transcript that never
#: fits. Individual tools already cap their own output; this is the belt-and-
#: braces ceiling at the loop, so the *loop* cannot be the thing that blows the
#: budget no matter what a tool returns.
MAX_TOOL_RESULT_CHARS = 40_000

#: Most produced files a single chat turn reports back.
MAX_CHAT_ARTIFACTS = 20

#: Largest produced file counted as an artifact (bigger files are still on disk;
#: they are just not offered for download).
MAX_ARTIFACT_BYTES = 50 * 1024 * 1024

#: Tools that can create/overwrite a file in the general lane. Their arguments
#: (or their ``ToolResult.metadata``) tell us the path, so a round's real writes
#: are **known** instead of guessed from a whole-tree mtime diff.
WRITE_TOOL_NAMES = frozenset({
    "file_write", "file_edit_replace", "multi_edit", "make_document",
})

#: Tools that can run arbitrary code and therefore write files we cannot name
#: from the tool call. Their presence is the *only* reason to keep a bounded
#: snapshot diff as a secondary signal.
EXEC_TOOL_NAMES = frozenset({"terminal"})

#: The bus topics a general-lane turn publishes its tool use on. The Coder's
#: task loop publishes exactly these two (``kairos/agents/base.py``), and both
#: are in ``Persistence.CHAT_TOPICS``, so a turn that ran tools appears in the
#: chat thread (and in the ``messages`` table) instead of vanishing. Before
#: this, the general lane -- the lane every IM/WeChat message lands on when it
#: is not coding -- executed tools and published **nothing**: the store showed
#: zero ``tool.call`` / ``tool.result`` rows for a WeChat project even though
#: its files were really written, so the lane was indistinguishable from a
#: model that only talks (`微信车道的工具调用去哪了`).
TOOL_CALL_TOPIC = "tool.call"
TOOL_RESULT_TOPIC = "tool.result"

#: Streamed answer text. The Coder's chat loop publishes the same topic
#: (``kairos/agents/agent_parts/llm.py``), so the chat thread renders both lanes'
#: live output identically and needs no new handler.
STREAM_CHUNK_TOPIC = "stream.chunk"

#: Characters of a tool call's arguments put in the ``tool.call`` line. Same
#: width the Coder's loop uses, so the two lanes' rows read alike.
TOOL_CALL_PREVIEW_CHARS = 200


async def _publish_tool_event(bus: Any, *, topic: str, content: str,
                              project_id: str = "", source: str = "",
                              agent_id: str = "", tool: str = "", turn: int = 0,
                              success: Optional[bool] = None,
                              failure_kind: str = "") -> None:
    """Best-effort: put one tool.call / tool.result on the bus; never raises.

    Telemetry only. A missing bus (a CLI run, a unit test, an entrance that
    passed none) is a silent no-op, and a publish failure is logged at DEBUG
    and dropped -- exactly the contract the Coder's loop has, because a broken
    bus must never turn a working tool call into a failed turn.
    """
    if bus is None:
        return
    metadata: Dict[str, Any] = {"tool": tool, "turn": int(turn)}
    if project_id:
        metadata["project_id"] = project_id
    if source:
        metadata["source"] = source
    if success is not None:
        metadata["success"] = bool(success)
        metadata["failure_kind"] = (
            failure_kind or ("ok" if success else "tool_error"))
    sender = agent_id or (f"{project_id}.skeleton" if project_id else "skeleton")
    try:
        from kairos.core.message_bus import Message
        await bus.publish(Message(sender=sender, topic=topic, content=content,
                                  msg_type="text", metadata=metadata))
    except Exception:  # noqa: BLE001 - telemetry must never break the turn
        logger.debug("general lane: %s publish failed", topic, exc_info=True)


#: How many times a single general-lane chat may recover from a turn that
#: produced no visible answer AND called no tool. Two now: one was observed to
#: be spent on the model repeating its reasoning-only turn, leaving no chance
#: to actually deliver. Still bounded so a model that refuses to act cannot
#: spin the loop.
GENERAL_CHAT_EMPTY_RECOVERIES = 2

#: The nudge appended (as a user turn) when a model turn ended with no content
#: and no tool call. It names the two honest outcomes -- act and hand back the
#: file, or answer -- so "I'll write a script" becomes a real ``file_write``.
GENERAL_CHAT_EMPTY_ANSWER_NUDGE = (
    "你上一条回复没有任何可见正文，也没有调用任何工具 —— 只是在内部思考或"
    "描述计划，用户什么也看不到。现在就给出结果：\n"
    "· 如果用户要的是文件 / 文档 / 报告 / 脚本，请立刻调用 file_write（或编辑"
    "类工具）把内容写进项目工作区，不要在回复里粘贴全文，也不要只打印计划或"
    "代码草稿；写完后在回复里给出文件路径。写进工作区的文件会**自动作为附件"
    "推回给用户**，所以不要说你无法发送 / 上传文件，也不要把文件写到工作区之外"
    "（桌面 / 家目录 / 系统临时目录）去「交付」。\n"
    "· 否则直接写出最终答复。"
)

#: How many times a single chat may be called out for *promising* work (a plan /
#: "I'll do it" / a pasted code draft) without actually calling a tool. The same
#: ceiling is used for the stronger "execution request answered with prose"
#: recovery. Two nudges are needed in practice: reasoning models spend the
#: first one re-planning. Still bounded -- a third prose-only answer is a real
#: refusal and must be reported as such, not argued with.
GENERAL_CHAT_PROMISE_RECOVERIES = 2

#: How many consecutive calls with unusable arguments the loop tolerates before
#: it stops the turn. One refusal is worth a retry (a provider can drop the
#: argument object once); the second means the same broken call is being
#: re-sent, and every attempt costs a full model round-trip (40-90s on a slow
#: endpoint) while doing nothing. Observed live: four blank ``terminal`` calls
#: in a row, all answered "No command provided", 254s spent for zero work.
GENERAL_CHAT_BAD_ARGS_LIMIT = 2

#: The nudge appended when the model answered with a plan or a draft but called
#: no tool. "描述工作不是工作" is the whole point.
GENERAL_CHAT_PROMISE_NUDGE = (
    "你上一条回复只是描述了计划，或者贴了一段内容 / 代码草稿，并没有真正动手 —— "
    "用户要的是结果，不是计划。现在就执行：\n"
    "· 如果用户要的是文件 / 文档 / 报告 / 脚本，立刻调用 file_write（或编辑类"
    "工具）把内容写进项目工作区，然后在回复里只给出文件路径和一句说明，"
    "不要再把全文或代码粘进对话。写进工作区的文件会**自动作为附件推回给用户**，"
    "所以不要说你无法发送 / 上传文件，也不要把文件写到工作区之外"
    "（桌面 / 家目录 / 系统临时目录）去「交付」。\n"
    "· 否则直接给出最终答复。"
)

#: The nudge appended when the turn budget ran out *while the model was still
#: calling tools*. Its last turn is then a tool call with no prose, so the loop
#: handed the caller an empty string -- which the route turns into "the model
#: produced no answer". That is how a 18-step investigation ended in an empty
#: bubble: the work was done, the answer was never written. One final call
#: without tools converts the transcript into a reply instead of throwing the
#: whole turn away.
GENERAL_CHAT_BUDGET_NUDGE = (
    "步数预算已用尽，不能再调用任何工具。请基于上面已经读到的内容和已经完成的"
    "操作，直接写出给用户的最终答复：做了什么、得到了什么结论、还有什么没做完。"
    "不要再请求调用工具，也不要把中间的读取过程再复述一遍。"
)


def general_tools(root: Any, project_id: str = "") -> List[BaseTool]:
    """Build the general lane's full toolset, sandboxed to ``root``.

    The same classes the Coder is wired with -- readers, writers/editors, the
    terminal and webfetch -- so a file a chat may touch is decided by the exact
    fence, gate and guards the Coder uses.
    """
    # Imported lazily (mirroring the read-only lane) so importing this module
    # never drags in a tool a trimmed install might not ship.
    from kairos.tools.data_analyze import DataAnalyzeTool
    from kairos.tools.doc_read import DocReadTool
    from kairos.tools.doc_search import DocSearchTool
    from kairos.tools.file_edit import (FileEditReplaceTool, FileEditTool,
                                        MultiEditTool)
    from kairos.tools.file_read import FileReadTool
    from kairos.tools.find import FindTool
    from kairos.tools.grep_tool import GrepTool
    from kairos.tools.make_document import MakeDocumentTool
    from kairos.tools.output_ref import OutputRefGetTool
    from kairos.tools.terminal import TerminalTool
    from kairos.tools.webfetch import WebFetchTool
    from kairos.tools.xlsx_read import XlsxReadTool

    root = str(root)
    return [
        # readers (unchanged from the read-only lane)
        FileReadTool(allowed_root=root),     # text files (and dir listings)
        DocReadTool(allowed_root=root),      # .docx / .pptx
        # Ranked search over uploaded document *content*: answers
        # "which passage says X" without reading whole files.
        DocSearchTool(allowed_root=root, project_id=project_id),
        XlsxReadTool(allowed_root=root),     # .xlsx
        DataAnalyzeTool(allowed_root=root),  # .csv / .tsv / delimited
        GrepTool(allowed_root=root),         # search text
        FindTool(allowed_root=root),         # locate files
        # writers / editors -- inside the same root, gated the same way
        FileEditTool(allowed_root=root),         # create / overwrite a file
        FileEditReplaceTool(allowed_root=root),  # replace text in a file
        MultiEditTool(allowed_root=root),        # many edits across files
        OutputRefGetTool(allowed_root=root),     # recover an elided tool output
        # read a SQLite table and write a md / xlsx / pdf deliverable from it.
        # READ_FILE + WRITE_FILE only: no process, no network -- which is what
        # makes it work in the shipped sandboxed default, where `terminal` may
        # not run python at all.
        MakeDocumentTool(allowed_root=root),
        # run a command, sandboxed to the same root (cwd)
        TerminalTool(allowed_cwd=root),
        # fetch a public URL (SSRF-guarded)
        WebFetchTool(allowed_root=root),
    ]


def tool_names(tools: List[BaseTool]) -> List[str]:
    """The names of ``tools``, in order (for telemetry / assertions)."""
    return [getattr(t, "name", "") for t in tools]


def is_allowed(tool: Any) -> bool:
    """Whether ``tool`` declares only capabilities the general lane may expose.

    An undeclared tool is *not* allowed (the gate is fail-closed, so an
    undeclared tool is not permitted either).
    """
    caps = resolve_capabilities(getattr(tool, "name", "") or "", obj=tool)
    if caps is None or not caps:
        return False
    return caps <= GENERAL_TOOL_CAPABILITIES


def _clip(text: str) -> str:
    """Bound one tool result before it enters the transcript (context guard)."""
    if text is None:
        return ""
    text = str(text)
    if len(text) <= MAX_TOOL_RESULT_CHARS:
        return text
    return (text[:MAX_TOOL_RESULT_CHARS]
            + f"\n... [truncated: {len(text) - MAX_TOOL_RESULT_CHARS} more "
              f"characters not shown]")


def _written_paths_from_call(name: str, args: Dict[str, Any],
                             result: Any) -> List[str]:
    """The workspace paths one successful write tool actually wrote.

    Ground truth for the artifact list: nothing reaches the user as "produced
    this round" unless a tool *said* it wrote it (or the model declared it).
    Never raises -- a weirdly shaped result just contributes no paths, and the
    outbound gate still judges every path before it is handed out.

    ``make_document`` may append a suffix, so its ``metadata.relative_path``
    wins over the raw argument. ``multi_edit`` carries a list of edits.
    """
    if name not in WRITE_TOOL_NAMES or not getattr(result, "success", False):
        return []
    out: List[str] = []
    if name == "multi_edit":
        edits = args.get("edits")
        if isinstance(edits, (list, tuple)):
            for edit in edits:
                if isinstance(edit, dict):
                    path = edit.get("path")
                    if path and str(path).strip():
                        out.append(str(path))
        return out
    md = getattr(result, "metadata", None) or {}
    path = (md.get("relative_path") or md.get("path")
            or args.get("path") or args.get("output_path"))
    if path and str(path).strip():
        out.append(str(path))
    return out


def _find_tool(tools: List[BaseTool], name: str) -> Optional[BaseTool]:
    return next((t for t in tools if getattr(t, "name", "") == name), None)


def _prepare_call_args(tools: List[BaseTool],
                       tool_call: Any) -> Tuple[Dict[str, Any], Optional[str]]:
    """``(dispatchable args, error)`` for one model tool call.

    The loop needs the repaired dict *before* it announces the call, so the
    row the user reads shows the command that will actually run -- the raw
    payload can be ``{"args": "dir"}`` or empty even though the real call is
    fine. ``error`` is the readable refusal, or ``None``.
    """
    name = getattr(tool_call, "name", "") or ""
    tool = _find_tool(tools, name)
    if tool is None:
        return {}, None  # _execute_general_tool owns the "Unknown tool" verdict
    norm = normalize_tool_arguments(
        name, getattr(tool_call, "arguments", ""), tool)
    if not norm.ok:
        return {}, norm.error
    return norm.args or {}, None


async def _execute_general_tool(tools: List[BaseTool],
                                tool_call: Any,
                                project_id: str = "",
                                args: Optional[Dict[str, Any]] = None
                                ) -> ToolResult:
    """Run one model-proposed tool call, or refuse it with a readable result.

    Refusals the loop owns (an unknown name, a tool outside
    :data:`GENERAL_TOOL_CAPABILITIES`) come back as a failed
    :class:`ToolResult` the model reads and can react to -- never a crash. The
    tool's own ``execute`` is capability-gated, so the path fence, the network
    guard and the terminal's red lines still apply inside it.

    ``project_id`` (optional) is bound for the duration of the call
    (``kairos.data_guard.use_project``) so a project-scoped policy -- the
    read-only data档 an IM / WeChat project is created with -- reaches the tool
    without threading it through every tool's signature. Absent/empty binds no
    project, which is exactly the behaviour before this existed.
    """
    name = getattr(tool_call, "name", "") or ""
    tool = _find_tool(tools, name)
    if tool is None:
        return ToolResult(success=False, output="",
                          error=f"Unknown tool: {name}")
    if not is_allowed(tool):
        return ToolResult(
            success=False, output="",
            error=(f"Refused: {name} is outside the general lane's capability "
                   f"set (read / write / run / fetch only)."))
    # Same argument repair the Coder lane applies (``arg_normalize``): the two
    # lanes share the tools, so they must share the reading of a model's
    # arguments. Without it this loop ran the tool on its defaults -- an empty
    # ``terminal`` call answered "No command provided", which is both a failed
    # step and a worse instruction than "re-issue with {\"command\": ...}".
    if args is None:
        args, error = _prepare_call_args(tools, tool_call)
        if error is not None:
            return ToolResult(success=False, output="", error=error,
                              metadata={"failure_kind": "bad_arguments"})
    # The same ruling the Coder lane gets, before anything is executed. The
    # chat lane has no agent object holding a sentinel, so ``authorize_tool``
    # uses the process-wide gate and fails closed; ``origin`` marks these calls
    # apart from the Coder's in the audit trail. The taint tracker is context-
    # local, so a turn that already read a page keeps its exfiltration ban.
    try:
        ruling = await authorize_tool(
            name, args, taint=current_tracker(), origin="chat",
            project_id=project_id or "")
    except Exception as exc:  # noqa: BLE001 - belt and braces: never execute ungated
        logger.warning("general lane: gate unavailable for %s (%s); refusing",
                       name, exc)
        return ToolResult(
            success=False, output="",
            error=(f"Refused: the safety gate could not be consulted for "
                   f"{name} ({type(exc).__name__}: {exc})."),
            metadata={"failure_kind": "blocked"})
    if ruling.denied:
        from kairos import metrics as _metrics

        _metrics.record_tool_call(name, "blocked")
        return ToolResult(success=False, output="", error=ruling.message(),
                          metadata={"failure_kind": "blocked"})
    try:
        if project_id:
            from kairos import data_guard

            with data_guard.use_project(project_id):
                result = await tool.execute(**args)
        else:
            result = await tool.execute(**args)
    except Exception as exc:  # noqa: BLE001 - one readable line, not a crash
        from kairos import metrics as _metrics

        _metrics.record_tool_call(name, "error")
        return ToolResult(success=False, output="",
                          error=f"{name} failed: {type(exc).__name__}: {exc}")
    from kairos import metrics as _metrics

    _metrics.record_tool_call(name, "ok" if result.success else "error")
    return result


def _build_user_message(message: str, images: Optional[Sequence[Any]],
                        image_provider: str):
    """The first user turn: plain text, or text + image parts when images exist.

    Reuses the single shared builder (:func:`kairos.multimodal.
    build_multimodal_message`) -- this is not a second multimodal
    implementation, only the place the general lane calls it. With no image the
    message is exactly the ``LLMMessage(role="user", content=message)`` it always
    was, so every text-only turn is byte-for-byte unchanged.
    """
    from kairos.llm.base import LLMMessage

    if not images:
        return LLMMessage(role="user", content=message)
    from kairos.multimodal import build_multimodal_message

    built = build_multimodal_message(message, list(images),
                                     provider=image_provider or "openai")
    return LLMMessage(role="user", content=built["content"])


async def run_general_tool_loop(
    *,
    client: Any,
    tools: List[BaseTool],
    system_prompt: str,
    message: str,
    max_turns: int = GENERAL_CHAT_MAX_TURNS,
    bus: Any = None,
    project_id: str = "",
    source: str = "",
    images: Optional[Sequence[Any]] = None,
    image_provider: str = "openai",
    round_out: Optional[Dict[str, Any]] = None,
    intent: Any = None,
) -> str:
    """Answer ``message`` on the general lane, letting the model act.

    ``client`` is any object with ``async complete(messages, tools=...) ->
    response`` where ``response`` has ``content`` and (optionally) ``tool_calls``
    -- the exact contract the Coder's provider implements
    (:class:`kairos.llm.base.BaseLLMProvider`), so the same model call does the
    same native function calling here.

    ``images`` (optional) is a list of :class:`kairos.multimodal.ImageAttachment`
    objects to hand the model as **image content parts** on the first user turn
    (see :func:`_build_user_message`). The caller (``run_chat_reply``) is
    responsible for having confirmed the model accepts image input and for
    budgeting the list; the loop only builds the parts. Absent/empty -> the
    first user turn is exactly the plain-text message it always was.
    ``image_provider`` selects the part shape (``openai`` default, ``anthropic``).

    The loop is bounded: at most ``max_turns`` model turns, each tool result
    clipped to :data:`MAX_TOOL_RESULT_CHARS`, and every tool call judged by
    :func:`is_allowed` (read / write / run / fetch only). Returns the model's
    final text -- which the caller treats exactly like the prompt-only seam's
    answer (empty/None still means "no answer", so the caller can fall back).

    ``bus`` (optional) is where each tool call and its result are announced --
    the same ``tool.call`` / ``tool.result`` topics the Coder's task loop
    publishes (:class:`kairos.agents.base.KairosAgent`), so an IM / WeChat turn
    that runs tools is *visible* in the chat thread and in the ``messages``
    table instead of looking like a model that only talks. ``project_id`` /
    ``source`` ride the metadata so the row lands under the right project.
    Telemetry only: no bus, or a publish failure, changes nothing about the
    turn (see :func:`_publish_tool_event`).

    ``round_out`` (optional) is a caller-owned dict the loop fills with the
    ground truth of what this round did:

    ``{"writes": [<workspace-relative path>, ...], "ran_exec": bool}``.

    It replaces "guess the deliverables by diffing the whole tree" with "the
    files a write tool actually reported writing". ``ran_exec`` is True only
    when a process-running tool was called -- that is the one case where a
    bounded, strict snapshot diff is still worth consulting, because a command
    can create files the loop cannot name.
    """
    from kairos.llm.base import LLMMessage

    if round_out is None:
        # D-8: the wrap-up fallback reads this record, so the loop keeps its
        # own even when the caller did not ask for one -- a caller forgetting
        # ``round_out`` must not silently disable the non-empty guarantee.
        round_out = {"writes": [], "ran_exec": False}
    else:
        round_out.clear()
        round_out["writes"] = []
        round_out["ran_exec"] = False

    # The tool-result cache (kairos/tools/cache.py) is a process-wide singleton
    # documented as per-round. A chat turn is this lane's round: start it clean,
    # so a read after a write returns fresh bytes and one project's read can
    # never answer another's.
    try:
        from kairos.tools.cache import clear_round
        clear_round()
    except Exception:  # noqa: BLE001 - a cache hiccup must not kill the turn
        logger.debug("general lane: could not clear the round cache",
                     exc_info=True)

    schemas = []
    for tool in tools:
        if not is_allowed(tool):
            # Belt and braces: never advertise a tool the loop would refuse.
            continue
        try:
            schema = tool.to_schema()
        except Exception:  # noqa: BLE001 - a broken schema must not kill the turn
            continue
        schemas.append({
            "name": schema["name"],
            "description": schema.get("description", ""),
            "parameters": schema.get("parameters", {"type": "object",
                                                    "properties": {}}),
        })

    messages: List[Any] = [
        LLMMessage(role="system", content=system_prompt),
        _build_user_message(message, images, image_provider),
    ]

    if not schemas:
        # No usable tool (all imports failed): degrade to a plain answer.
        response = await client.complete(messages, tools=None)
        return "" if response is None else (getattr(response, "content", "") or "")

    # The "promised but didn't act" detector is the Coder lane's own -- one
    # source of truth for what counts as a first-person commitment. Imported
    # lazily so the skeleton lane never drags the agent stack in at import time;
    # if it is unavailable the promise nudge simply never fires.
    # Declared before the import so both paths agree on one type: the imported
    # tuple has a fixed length, and reassigning ``()`` to that failed.
    FOLLOW_THROUGH_MARKERS: Tuple[str, ...] = ()
    ACT_EXECUTION_NUDGE_LOCAL = (
        "这条请求已被判定为「要动手执行」，但你只回了文字，没有发出任何工具调用。\n"
        "现在立刻发出真实工具调用，把用户点名的事做完；不要写评估报告，"
        "不要把计划贴进聊天窗口，也不要问是否继续。做完再用一两句话报结果。"
    )

    _needs_execution_tool: Callable[[Any], bool] = lambda _intent: False

    try:
        from kairos.agents.base import (FOLLOW_THROUGH_MARKERS,
                                        _promises_action)
        from kairos.agents.agent_parts.progress import (
            ACT_EXECUTION_NUDGE, intent_requires_tool,
        )
        ACT_EXECUTION_NUDGE_LOCAL = ACT_EXECUTION_NUDGE
        _needs_execution_tool = intent_requires_tool
    except Exception:  # pragma: no cover - degrade to "no promise detected"
        def _promises_action(_text: str) -> bool:  # type: ignore[misc]
            return False

    def _execution_is_required() -> bool:
        """Gate a report-only answer against the request, with a safe fallback.

        Entrances that call the loop directly (CLI, some IM lanes, tests) pass
        no intent frame. ``intent_requires_tool(None)`` is False, so an act /
        file request could be answered with prose and the gate would never
        fire. Parse a frame from the message here -- but ONLY for this gate.
        Doing it in ``run_chat_reply`` would be wrong: the bare parser lacks
        attachment / recent-deliverable context and would call「给我写一份
        md文档」ambiguous, returning a clarifying question instead of acting.
        """
        if intent is not None:
            return _needs_execution_tool(intent)
        try:
            from kairos.intent import parse_intent as _parse_intent

            return _needs_execution_tool(_parse_intent(message))
        except Exception:  # noqa: BLE001 - a parse failure must not lose the turn
            logger.debug("general lane: execution-intent fallback failed",
                         exc_info=True)
            return False

    def _looks_like_a_promise_or_draft(text: str) -> bool:
        """True when a reply announces work / pastes a draft instead of doing it."""
        if not text:
            return False
        if "```" in text and getattr(intent, "act", "") != "answer":
            return True
        if any(m in text.lower() for m in FOLLOW_THROUGH_MARKERS):
            return True
        return _promises_action(text)

    last_text = ""
    empty_recoveries = 0
    promise_recoveries = 0
    execution_recoveries = 0
    any_tool_call = False
    # A model that keeps sending an unusable call (an empty terminal, a
    # dropped argument object) burns one model round-trip per retry -- each
    # 40-90s of silence on a slow endpoint -- and never reaches the work. The
    # turn is cut after a second consecutive refusal and says so, instead of
    # spending all ``max_turns`` on the same malformed call.
    bad_args_streak = 0
    gave_up_on = ""

    # One budget is a *segment*, not the whole turn. The general lane is the
    # default web route; stopping after one segment is what produced the
    # "ran a bit, stopped, wrote a small report" complaint. Each new segment
    # reuses the SAME messages, so the model keeps the context it built.
    base_budget = max(1, int(max_turns))
    turn_no = 0
    segment_ceiling = base_budget
    continuations = 0
    productive_continuations = 0
    _budget = float(GENERAL_CHAT_TOTAL_BUDGET_S)
    deadline = time.perf_counter() + _budget if _budget > 0 else None
    budget_exceeded = False
    hard_stop = False
    segment_had_tool = False
    segment_made_progress = False

    while turn_no < segment_ceiling:
        turn_no += 1
        if deadline is not None and time.perf_counter() >= deadline:
            # A graceful stop here still leaves the wrap-up below free to
            # summarise what the tools already did -- no silent truncation.
            budget_exceeded = True
            hard_stop = True
            break
        emitted = {"any": False}

        async def _on_delta(text: str, _turn: int = turn_no) -> None:
            # Publish each visible delta so the chat shows the answer being
            # written. Same topic the Coder's loop uses, so the UI needs no new
            # handling; a bus failure is logged and dropped (telemetry only).
            emitted["any"] = True
            await _publish_tool_event(
                bus, topic=STREAM_CHUNK_TOPIC, content=text,
                project_id=project_id, source=source, turn=_turn,
            )

        response = None
        stream_ok = False
        if callable(getattr(client, "complete_stream", None)):
            if any_tool_call or not _execution_is_required():
                try:
                    from kairos.llm.stream_guard import stream_allowed

                    stream_ok = stream_allowed(str(getattr(client, "model", "") or ""))
                except Exception:  # noqa: BLE001 - streaming is an optimisation
                    logger.debug("general lane: stream_allowed failed", exc_info=True)
        if stream_ok:
            try:
                response = await client.complete_stream(
                    messages, tools=schemas, on_delta=_on_delta)
            except Exception as exc:  # noqa: BLE001
                if emitted["any"]:
                    # Part of the answer is already on screen; replaying the
                    # request would duplicate it. Surface the real failure.
                    logger.warning(
                        "general lane: stream failed after partial output (%s)",
                        exc)
                    raise
                logger.info(
                    "general lane: streaming unavailable (%s); using a plain "
                    "completion for this turn", exc)
        if response is None:
            response = await client.complete(messages, tools=schemas)
        if inspect.isawaitable(response):  # a client that is not a coroutine fn
            response = await response
        if response is None:
            break
        content = getattr(response, "content", "") or ""
        calls = getattr(response, "tool_calls", None) or []
        if not calls:
            text = content.strip()
            if not text and empty_recoveries < GENERAL_CHAT_EMPTY_RECOVERIES:
                # The model stopped without saying anything AND without acting:
                # the exact shape a thinking model produces when it spends the
                # turn on hidden reasoning (``reply_from_reasoning``). Returning
                # that empty text is how the user ends up with no answer and no
                # file -- so ask once, explicitly, for the result. This is the
                # decidable recovery: the WARNING below records that the lane
                # had to nudge.
                empty_recoveries += 1
                logger.warning(
                    "general lane: empty reply with no tool call "
                    "(model=%s, from_reasoning=%s); asking once for the result",
                    getattr(response, "model", ""),
                    bool(getattr(response, "reply_from_reasoning", False)),
                )
                messages.append(LLMMessage(
                    role="user", content=GENERAL_CHAT_EMPTY_ANSWER_NUDGE))
                continue
            if not text:
                # All nudges are spent. An empty bubble after a silent model is
                # indistinguishable from "the agent ignored my message", which
                # is one of the reported failure shapes. Return a deterministic
                # line that says nothing ran, instead of pretending success.
                logger.warning(
                    "general lane: %d empty answers in a row with no tool "
                    "call; returning a deterministic no-result notice "
                    "(project=%s)", empty_recoveries, project_id)
                return (
                    "这一轮没有拿到可见结果：模型连续 %d 次只输出了空内容，"
                    "也没有发出任何工具调用，所以没有执行任何操作。\n"
                    "可以直接重发你的要求；如果反复出现，换一个支持原生 "
                    "function calling 的模型（例如 OpenAI / Anthropic）。"
                    % empty_recoveries
                )
            # The parsed intent is stronger than the promise wording: a
            # report-only answer to an act/file/data request is a protocol
            # violation even when the model never said "I'll do it".
            if (text and not any_tool_call
                    and execution_recoveries < GENERAL_CHAT_PROMISE_RECOVERIES
                    and _execution_is_required()):
                execution_recoveries += 1
                logger.warning(
                    "general lane: execution request answered with text only "
                    "(model=%s); holding it to the work",
                    getattr(response, "model", ""),
                )
                messages.append(LLMMessage(
                    role="user", content=ACT_EXECUTION_NUDGE_LOCAL))
                continue
            if (text and not any_tool_call
                    and promise_recoveries < GENERAL_CHAT_PROMISE_RECOVERIES
                    and _looks_like_a_promise_or_draft(text)):
                # The model answered with a plan / "I'll do it" / a pasted draft
                # and called no tool: describing the work is not doing it. Ask
                # once, out loud, for the actual result.
                promise_recoveries += 1
                logger.warning(
                    "general lane: reply only promised a plan/draft and called "
                    "no tool (model=%s); holding it to the work",
                    getattr(response, "model", ""),
                )
                messages.append(LLMMessage(
                    role="user", content=GENERAL_CHAT_PROMISE_NUDGE))
                continue
            return content
        any_tool_call = True
        segment_had_tool = True
        last_text = content
        messages.append(LLMMessage(role="assistant", content=content,
                                   tool_calls=calls))
        for tool_call in calls:
            call_name = getattr(tool_call, "name", "") or ""
            # The repaired dict, so the announced row shows the command that
            # will actually run (the raw payload may be ``{}`` or wrapped).
            call_args, args_error = _prepare_call_args(tools, tool_call)
            if args_error is not None:
                bad_args_streak += 1
            else:
                bad_args_streak = 0
            # Announce the call BEFORE it runs, exactly like the Coder's task
            # loop does, so the thread shows what the turn is doing while it
            # does it (and a hung tool is identifiable from the last row).
            await _publish_tool_event(
                bus, topic=TOOL_CALL_TOPIC,
                content=("Calling %s(%s)" % (
                    call_name,
                    json.dumps(call_args, ensure_ascii=False,
                               default=str)[:TOOL_CALL_PREVIEW_CHARS])),
                project_id=project_id, source=source, tool=call_name,
                turn=turn_no,
            )
            result = await _execute_general_tool(
                tools, tool_call, project_id=project_id or "",
                args=None if args_error is not None else call_args)
            # Record what this round really wrote BEFORE anything else can
            # reinterpret it. ``call_args`` is the normalised, already-parsed
            # dict; a failed write contributes no path.
            if round_out is not None:
                if call_name in EXEC_TOOL_NAMES and args_error is None:
                    round_out["ran_exec"] = True
                    segment_made_progress = True
                written_paths = _written_paths_from_call(
                    call_name, call_args, result)
                if written_paths:
                    segment_made_progress = True
                for written in written_paths:
                    if written not in round_out["writes"]:
                        round_out["writes"].append(written)
            body = result.output if result.success else f"Error: {result.error}"
            await _publish_tool_event(
                bus, topic=TOOL_RESULT_TOPIC,
                content=(f"{call_name}: OK" if result.success
                         else f"{call_name}: {result.error}"),
                project_id=project_id, source=source, tool=call_name,
                turn=turn_no, success=bool(result.success),
                failure_kind=failure_kind_of(result),
            )
            messages.append(LLMMessage(
                role="tool",
                content=_clip(body),
                tool_call_id=getattr(tool_call, "id", "") or "",
                name=call_name,
            ))
            if bad_args_streak >= GENERAL_CHAT_BAD_ARGS_LIMIT:
                gave_up_on = call_name
                break
        if gave_up_on:
            logger.warning(
                "general lane: %d consecutive calls with unusable arguments "
                "(tool=%s); stopping the turn instead of retrying (project=%s)",
                bad_args_streak, gave_up_on, project_id)
            break

        # Only decide about extensions at a SEGMENT boundary. Every earlier
        # turn of the current budget just continues. (Checking this every
        # turn would cut a two-turn budget down to one.)
        if turn_no < segment_ceiling:
            continue

        # Segment boundary. The general lane is the DEFAULT web route; ending
        # the turn here was what made users say "it ran a bit, stopped, and
        # asked me to continue". Extend the budget on the SAME messages so the
        # context the model built is not lost. A segment that really wrote or
        # executed a command draws from the larger productive pool; one that
        # only investigated draws from the ordinary pool. Both are bounded.
        if hard_stop:
            break
        if not segment_had_tool:
            break
        if deadline is not None and time.perf_counter() >= deadline:
            budget_exceeded = True
            break
        if (segment_made_progress
                and productive_continuations < GENERAL_CHAT_PRODUCTIVE_CONTINUATIONS):
            productive_continuations += 1
            segment_ceiling = turn_no + base_budget
            segment_had_tool = False
            segment_made_progress = False
            logger.info(
                "general lane: productive continuation %d at turn %d (project=%s)",
                productive_continuations, turn_no, project_id)
            continue
        if continuations < GENERAL_CHAT_CONTINUATIONS:
            continuations += 1
            segment_ceiling = turn_no + base_budget
            segment_had_tool = False
            segment_made_progress = False
            logger.info(
                "general lane: continuation %d at turn %d (project=%s)",
                continuations, turn_no, project_id)
            continue
        break
    if gave_up_on:
        # Say what actually happened: nothing ran. The transcript above shows
        # the refusals, and a wrap-up model call would only guess at them.
        return (
            f"这一轮没有真正执行任何操作：模型连续 {bad_args_streak} 次发出空的 "
            f"{gave_up_on} 调用（缺少必填参数），都被工具侧拒绝执行。\n\n"
            f"直接重发同样的要求即可再试一次；如果反复出现，换一个工具调用更稳定"
            f"的模型（例如支持原生 function calling 的 OpenAI / Anthropic 模型）。"
        )
    # The budget ran out with the model still working. Its last turn is a tool
    # call, and a tool-call turn carries no prose -- so `last_text` is empty by
    # construction, and returning it is what produced the "task ran for four
    # minutes and answered nothing" report. Spend exactly one tool-less call
    # turning the transcript into an answer. Bounded on purpose: this is a
    # wrap-up, not a second budget.
    if any_tool_call and not last_text.strip():
        try:
            logger.warning(
                "general lane: turn budget exhausted after %d turns "
                "(%d continuations, cause=%s) with no prose; asking for a "
                "wrap-up (project=%s)",
                turn_no, continuations + productive_continuations,
                "wall-clock" if budget_exceeded else "turn-cap", project_id)
            messages.append(LLMMessage(
                role="user", content=GENERAL_CHAT_BUDGET_NUDGE))
            wrap = await client.complete(messages, tools=None)
            if inspect.isawaitable(wrap):  # a client that is not a coroutine fn
                wrap = await wrap
            text = (getattr(wrap, "content", "") or "").strip() if wrap else ""
            if text:
                return text
        except Exception:  # noqa: BLE001 - losing the wrap-up must not lose the turn
            logger.exception("general lane: wrap-up after turn budget failed")
        # D-8: ``last_text`` is empty by construction here (the last round was
        # a tool call), so returning it ships an empty bubble after minutes of
        # real work. When the round actually produced something, ``round_out``
        # is the ground truth -- say so deterministically; no second model
        # call can fail between the user and this sentence. A read-only turn
        # still returns "" honestly: nothing was produced, nothing to claim.
        summary = deterministic_wrapup_summary(round_out)
        if summary:
            logger.warning("general lane: wrap-up lost; reporting the round's "
                           "actual writes instead (project=%s)", project_id)
            return summary
    return last_text


def deterministic_wrapup_summary(round_out: Optional[Dict[str, Any]]) -> str:
    """D-8: an honest, model-free closing line for a budget-exhausted turn.

    The wrap-up is one more model round-trip, so it can fail exactly when the
    turn has no budget left to recover. ``round_out`` -- the loop's record of
    what its tools really did -- is the only source that cannot fail. Files
    the write tools reported plus whether a process ran; a turn that produced
    nothing gets an empty string back, because "no answer" is the honest
    report for a turn that did nothing visible.
    """
    if not round_out:
        return ""
    writes = [w for w in (round_out.get("writes") or []) if w]
    parts: List[str] = []
    if writes:
        shown = "、".join(f"`{w}`" for w in writes[:8])
        if len(writes) > 8:
            shown += f" 等 {len(writes)} 个文件"
        parts.append(f"已写入文件：{shown}")
    if round_out.get("ran_exec"):
        parts.append("已执行命令/脚本")
    if not parts:
        return ""
    return ("（本轮工具预算已用尽，且收尾总结调用失败；以下为本轮的实际产出）\n"
            + "；".join(parts) + "。")


# ---------------------------------------------------------------------------
# Artifacts: what this turn actually produced
# ---------------------------------------------------------------------------

#: The **deliverable declaration** the model writes at the end of a turn: a
#: plain-text file at the project root, one workspace-relative path per line
#: (``#`` comments and blank lines ignored).
#:
#: Why a file, and why this name: the silent signals are both wrong in one
#: direction. The snapshot diff cannot tell "the report the user asked for"
#: from "the query script I wrote to produce it", so a turn that probes a
#: database used to ship ``check_latest.sql`` to the user as an attachment; and
#: when the user *did* ask for a script, filtering by shape alone would drop it.
#: The model knows the difference, so it is asked to say it out loud -- and the
#: declaration is a workspace file rather than a tool argument because the
#: chat lane's only outbound channel is the workspace.
#:
#: ``.kairos-`` prefixed on purpose (same family as the runtime dirs): the
#: snapshot skips it, so the file is never a diff entry and never a delivery
#: candidate (the outbound ignore list refuses it a second time) -- the
#: declaration itself can never be sent to the user or pollute the artifact
#: scan.
DELIVERY_DECLARATION_NAME = ".kairos-deliverables.txt"

#: How much of a declaration is read at all (a wall of text is not a list).
DELIVERY_DECLARATION_MAX_CHARS = 64_000


def _guess_mime(name: str) -> str:
    """Mime type for a produced file, from the shared neutral table.

    One source of truth (:mod:`kairos.mime_guess`): the same helper the
    ``[附件]`` block and the download endpoint use, so the entry the frontend
    gets and the ``Content-Type`` it downloads are never in disagreement. It is
    a plain, synchronous import -- the skeleton must never reach into the API
    layer here, because importing that from inside a running event loop
    deadlocks.
    """
    from kairos.mime_guess import guess_mime
    return guess_mime(name)


def declared_deliverables_path(root: Any) -> Path:
    """Where the deliverable declaration for ``root`` lives."""
    return Path(str(root)) / DELIVERY_DECLARATION_NAME


def read_declared_deliverables(root: Any) -> List[str]:
    """The paths this turn **declared** as deliverables; ``[]`` when none.

    One entry per line, ``#`` comments and blank lines ignored, order kept.
    Never raises and never guesses: an unreadable / missing / empty file (or an
    undecodable one) is simply "no declaration" -- which means the caller falls
    back to the snapshot diff, i.e. the behaviour of a model that said nothing.
    """
    try:
        text = declared_deliverables_path(root).read_text(
            encoding="utf-8", errors="replace")[:DELIVERY_DECLARATION_MAX_CHARS]
    except (OSError, ValueError):
        return []
    out: List[str] = []
    for line in text.splitlines():
        entry = line.strip().strip('"').strip("'").strip()
        if not entry or entry.startswith("#"):
            continue
        if entry not in out:
            out.append(entry)
    return out


def reset_declared_deliverables(root: Any) -> bool:
    """Drop last turn's declaration so it cannot leak into this one.

    Called once *before* the tool loop: a declaration is a statement about
    **this** turn's deliverables, and a stale file would otherwise re-deliver
    yesterday's paths (or suppress today's diff fallback) for every later turn.
    Best-effort -- a missing file (the normal case) and a failed unlink both
    return ``False`` and never raise.
    """
    try:
        declared_deliverables_path(root).unlink()
        return True
    except (OSError, ValueError):
        return False


def collect_artifacts(
    root: Any,
    before: Optional[Dict[str, Any]],
    after: Optional[Dict[str, Any]],
    *,
    max_files: int = MAX_CHAT_ARTIFACTS,
    max_bytes: int = MAX_ARTIFACT_BYTES,
    declared: Optional[Sequence[Any]] = None,
    round_writes: Optional[Sequence[Any]] = None,
    allow_diff: Optional[bool] = None,
) -> List[Dict[str, Any]]:
    """The files this turn hands back to the user, as delivery entries.

    Three sources, in a fixed priority order. **The whole-tree diff is no
    longer the default** -- it is the weakest signal and was the reason a pure
    question ("is the skill research still running?") came back with 20 stale
    ``_trash/*.json`` / ``*.svg`` cards while the real report was crowded out:

    1. **The declaration** (``<root>/.kairos-deliverables.txt``, see
       :data:`DELIVERY_DECLARATION_NAME`; ``declared`` overrides the file): when
       it names anything it is authoritative and the other two are ignored.
    2. **This round's tool writes** (``round_writes``, from
       :func:`run_general_tool_loop`'s ``round_out``): the paths the write
       tools actually reported writing. Ground truth, not a guess.
    3. **The snapshot diff** (:func:`kairos.file_snapshot.diff_touched_files`),
       a *secondary* signal consulted only when ``allow_diff`` is explicitly
       True (a command ran, so it may have produced a file the loop cannot
       name) **and** both snapshots are complete. A truncated snapshot
       (``None``) yields no diff at all -- a partial "before" makes every old
       file look newly created.

    ``allow_diff`` defaults to ``True`` only for legacy callers that pass
    ``before``/``after`` and no ``round_writes``; callers that know the round
    (`kairos.skeleton.service`) always pass it explicitly. A round that neither
    declared anything, nor wrote a file, nor ran a command returns ``[]`` --
    a question is not a deliverable.

    Every candidate goes through the **shared outbound gate**
    (:mod:`kairos.delivery`): wall / ignore list / credential gate for all
    three, plus the agent's-own-tooling shape filter on the diff path only
    (``.sql`` / ``.py`` / ``.json`` / ``.svg`` … and ``check_*`` / ``probe_*``
    / ``dump_*``). Undeclared candidates are ordered **before** the cap so a
    shallow, user-facing file is never pushed out by deep ``data/…`` debris.

    Each entry is frozen to four fields: ``path`` (project-relative, posix),
    ``name`` (basename), ``size`` (int bytes) and ``mime`` (str). Nothing here
    raises: an unreadable declaration, a missing snapshot or a broken path
    degrades to fewer entries, never a failed turn.
    """
    result: List[Dict[str, Any]] = []
    try:
        root_path = Path(str(root)).resolve()
    except (OSError, ValueError):
        return result
    from kairos.delivery import (
        SOURCE_DECLARED,
        SOURCE_DIFF,
        SOURCE_TOOL_WRITE,
        is_outbound_candidate,
    )
    from kairos.file_snapshot import (
        diff_touched_files,
        self_use_tooling_file,
    )

    # Each candidate carries its own source: the shape filter is meaningful
    # only for "nobody claimed this file" (the diff).
    entries: List[Tuple[Optional[Path], str]] = []
    declared_items = read_declared_deliverables(root_path) \
        if declared is None else [str(item) for item in declared]
    if declared_items:
        entries = [(_resolve_candidate(root_path, item), SOURCE_DECLARED)
                   for item in declared_items]
    else:
        seen: set = set()

        def _add(candidate: Optional[Path], source: str) -> None:
            if candidate is None:
                return
            key = str(candidate)
            if key in seen:
                return
            seen.add(key)
            entries.append((candidate, source))

        # (2) What the tools really wrote -- the primary signal now.
        for item in (round_writes or []):
            _add(_resolve_candidate(root_path, item), SOURCE_TOOL_WRITE)

        # (3) Only a process-running round may consult the diff, and only
        #     with two complete snapshots.
        want_diff = allow_diff
        if want_diff is None:
            want_diff = round_writes is None   # legacy caller: keep old shape
        if want_diff and before is not None and after is not None:
            touched = diff_touched_files(before, after)

            def _priority(p: Path):
                try:
                    parts = p.resolve().relative_to(root_path).parts
                except (OSError, ValueError):
                    parts = p.parts
                # Shallow user-facing files first; ``data/…`` debris last.
                return (len(parts), str(p).lower())

            touched.sort(key=_priority)
            for raw in touched:
                # Same self-use rule the WeChat lane uses, applied *before* the
                # outbound gate sees the candidate. Redundant on purpose: the
                # wiring guard tests this function by name, and a future change
                # to the gate's source handling must not silently re-open the
                # fallback to probe scripts / scratch json.
                if self_use_tooling_file(Path(raw).name):
                    continue
                _add(Path(raw), SOURCE_DIFF)

    for candidate, source in entries:
        if candidate is None:
            continue                      # unreadable declaration entry
        try:
            resolved = candidate.resolve()
            rel = resolved.relative_to(root_path)
        except (OSError, ValueError):
            continue                      # outside the project root -> not ours
        # The one gate every outbound file passes through.
        if not is_outbound_candidate(resolved, root_path, source=source):
            continue
        try:
            if not resolved.is_file():
                continue
            size = resolved.stat().st_size
        except OSError:
            continue
        if size > max_bytes:
            continue
        result.append({
            "path": rel.as_posix(),
            "name": resolved.name,
            "size": int(size),
            "mime": _guess_mime(resolved.name),
        })
        if len(result) >= max_files:
            break
    return result


def _resolve_candidate(root_path: Path, entry: Any) -> Optional[Path]:
    """A declaration entry as a path (relative resolved against the root).

    ``None`` for anything that cannot even be spelled as a path -- the caller
    then just skips it; the wall check happens on the resolved path.
    """
    try:
        text = str(entry or "").strip()
    except Exception as exc:  # noqa: BLE001 - a broken entry is simply not a path
        logger.debug("deliverable entry %r is not a usable string: %s", entry, exc)
        return None
    if not text:
        return None
    try:
        candidate = Path(text)
    except (OSError, ValueError) as exc:
        logger.debug("deliverable entry %r is not a usable path: %s", entry, exc)
        return None
    return candidate if candidate.is_absolute() else root_path / candidate


__all__ = [
    "GENERAL_TOOL_CAPABILITIES",
    "GENERAL_CHAT_MAX_TURNS",
    "GENERAL_CHAT_CONTINUATIONS",
    "GENERAL_CHAT_PRODUCTIVE_CONTINUATIONS",
    "GENERAL_CHAT_TOTAL_BUDGET_S",
    "GENERAL_CHAT_EMPTY_RECOVERIES",
    "GENERAL_CHAT_EMPTY_ANSWER_NUDGE",
    "GENERAL_CHAT_PROMISE_RECOVERIES",
    "GENERAL_CHAT_PROMISE_NUDGE",
    "GENERAL_CHAT_BUDGET_NUDGE",
    "MAX_TOOL_RESULT_CHARS",
    "MAX_CHAT_ARTIFACTS",
    "MAX_ARTIFACT_BYTES",
    "WRITE_TOOL_NAMES",
    "EXEC_TOOL_NAMES",
    "DELIVERY_DECLARATION_NAME",
    "DELIVERY_DECLARATION_MAX_CHARS",
    "declared_deliverables_path",
    "read_declared_deliverables",
    "reset_declared_deliverables",
    "general_tools",
    "tool_names",
    "is_allowed",
    "run_general_tool_loop",
    "collect_artifacts",
]
