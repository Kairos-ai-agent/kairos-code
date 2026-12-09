"""Mixin AgentToolMixin — split from kairos/agents/base.py."""
from __future__ import annotations

import asyncio
import json
import logging
from typing import TYPE_CHECKING, Any, Dict, List, Optional, cast

from kairos.agents.agent_parts.untrusted import _label_untrusted
from kairos.core.message_bus import Message, MessageBus
from kairos.llm.base import LLMConfig, LLMMessage, ToolCall
from kairos.llm.provider_registry import create_provider
from kairos.taint import release_tracker, use_tracker
from kairos.tools.arg_normalize import normalize_tool_arguments
from kairos.tools.base import ToolResult

logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from kairos.agents.base import AgentTask, KairosAgent


#: Tools that only read. A turn that asks for four of these is asking for four
#: round trips that do not depend on each other, and the discipline prompt
#: tells the model to batch exactly that way ("能并行的调用就并行"). The runtime
#: used to `await` them one by one anyway — the prompt promised parallelism the
#: executor never delivered.
#:
#: Deliberately conservative: anything that writes, runs a command, asks the
#: user, or touches git state stays serial. A wrong guess here changes tool
#: semantics, which is far more expensive than the wall-clock it saves.
PARALLEL_READ_TOOLS = frozenset({
    "file_read",
    "grep",
    "find",
    "code_search",
    "doc_read",
    "doc_search",
    "history_search",
    "webfetch",
    "web_search",
})

#: Reads are cheap to run together, but not free: four at a time keeps the
#: event loop responsive and avoids opening fifty files in one burst.
MAX_PARALLEL_TOOL_CALLS = 4

#: How many consecutive failures of the SAME tool before the error itself starts
#: telling the model to change strategy. Two is a transient glitch; three is a
#: loop. The nudge text at 1/3/5 is preserved unchanged (P0-4.3).
TOOL_FAILURE_NUDGE_THRESHOLD = 3

#: P0-4.3 hard stop: after this many consecutive failures of one tool the run
#: is terminated with a short explanation and marked failed. Without this a
#: Coder could burn all 200 tool turns on a command that never succeeds.
TOOL_FAILURE_HARD_STOP = 8


class ToolFailureLimitExceeded(RuntimeError):
    """Raised when one tool fails ``TOOL_FAILURE_HARD_STOP`` times in a row.

    The exception message IS the terminal text the task layer persists as the
    failure explanation. Propagating it (rather than returning another soft
    ``ToolResult``) is what makes the owning chat/autonomous task end in FAILED
    instead of a polished-looking "completed".
    """

    def __init__(self, tool_name: str, streak: int, last_error: str = ""):
        self.tool_name = tool_name
        self.streak = streak
        self.last_error = str(last_error or "")
        super().__init__(
            f"工具 {tool_name} 连续失败 {streak} 次，已停止任务。"
            + (f"最后一次错误：{self.last_error[:200]}。" if self.last_error else "")
            + "请修正参数/权限或改用其他工具后再继续。"
        )


def _get_failure_streaks(owner: Any) -> Dict[str, int]:
    """Per-run failure counters; reset when a new run starts (turn drops).

    Both ``run()`` and ``chat()`` reset ``current_turn`` to 0 and climb from
    1, so a decreasing turn number is a reliable run boundary without editing
    those mixins. Uses ``getattr`` / ``setattr`` so a partial test stub that
    binds only ``_note_tool_failure_text`` still works.
    """
    streaks = getattr(owner, "_tool_failures", None)
    turn = getattr(owner, "current_turn", 0)
    last = getattr(owner, "_tool_failures_turn", None)
    if streaks is None or (last is not None and turn < last):
        streaks = {}
        try:
            owner._tool_failures = streaks
        except Exception as exc:  # noqa: BLE001 - a stub may reject new attributes
            logger.debug("could not attach failure streaks to %s: %s",
                         type(owner).__name__, exc)
    try:
        owner._tool_failures_turn = turn
    except Exception as exc:  # noqa: BLE001
        logger.debug("could not stamp failure-turn on %s: %s",
                     type(owner).__name__, exc)
    return streaks


#: How many times in a row the model may send a byte-identical tool call before
#: it is told to stop. 2 means the *third* identical call trips it.
REPEAT_CALL_NUDGE_THRESHOLD = 2

REPEAT_CALL_NUDGE = (
    "你刚才连续用完全相同的参数调用了同一个工具，结果不会变。\n"
    "不要再重复这一次调用：换参数、换工具、换思路，或者直接说明卡在哪里。"
    "如果上一次结果是「被截断」，用 offset / 更窄的范围续读，而不是原样重跑。"
)


def describe_tool_error(tool_name: str, exc: BaseException) -> str:
    """Turn an exception into one line the model can act on.

    ``str(exc)`` alone is what a stack trace says to a human who can see the
    code; the model cannot. "No such file or directory: 'src//a.py'" does not
    tell it whether the path is wrong, the cwd is wrong, or the file was never
    created — so it retries the same call. Each branch below names the likely
    cause and the next move.
    """
    name = type(exc).__name__
    msg = str(exc).strip() or name
    if isinstance(exc, FileNotFoundError):
        hint = ("the path does not exist from the working directory — list the "
                "directory (find/grep) before reading it, and check for a typo "
                "or a path relative to the wrong root")
    elif isinstance(exc, PermissionError):
        hint = ("permission denied — the file or directory is outside what this "
                "tool may touch; do not retry, tell the user what is blocked")
    elif isinstance(exc, (TimeoutError, asyncio.TimeoutError)):
        hint = ("the call timed out — narrow the scope (fewer files, a tighter "
                "pattern, a shorter command) instead of retrying as-is")
    elif isinstance(exc, json.JSONDecodeError):
        hint = "the data was not valid JSON — inspect the raw bytes first"
    elif isinstance(exc, (ConnectionError, OSError)) and "connect" in msg.lower():
        hint = ("could not reach the service — check the URL/port; do not retry "
                "the identical call")
    elif isinstance(exc, ValueError):
        hint = "an argument was rejected — re-read the tool's parameter contract"
    else:
        hint = ("unexpected failure — if the same call fails again, change the "
                "approach rather than repeating it")
    return f"{name}: {msg[:400]} — {hint}"


class AgentToolMixin:
    # Attributes contributed by the concrete ``KairosAgent`` (which inherits
    # this mixin). They are assigned in ``KairosAgent.__init__`` (or in a
    # sibling mixin), so mypy cannot see them on ``self`` here unless we
    # declare them. Typed as the real runtime types where known.
    #
    # NOTE: a name declared here MUST be declared with the SAME type in every
    # sibling mixin that also declares it — mypy rejects a concrete class
    # whose bases disagree on an attribute's type.
    agent_id: str
    message_bus: MessageBus
    _llm: Any
    _llm_config: LLMConfig
    _memory: List[LLMMessage]
    _memory_summary: str
    _last_summarized_at_turn: int
    _lock: asyncio.Lock
    _last_call_sig: Optional[str]
    _repeat_call_count: int
    _tool_failures: Dict[str, int]
    plan_tracker: Any
    status: Any
    current_turn: int
    current_tool: Optional[str]
    current_task: Any
    total_turns: int
    tools: List[Any]
    taint: Any
    sentinel: Any
    _current_project_id: str

    async def _dispatch_tool(self, tool_call: ToolCall) -> ToolResult:
        """Execute a tool call and return the result."""
        return await self._dispatch_tool_with_args(tool_call, None)

    def _note_tool_failure(self, tool_name: str, exc: BaseException) -> str:
        """Record a failure and return the error text the model will see.

        The counter is per tool and resets on that tool's next success. Past
        ``TOOL_FAILURE_NUDGE_THRESHOLD`` the error text itself says "change
        strategy": the alternative was waiting for the round-level no-progress
        detector, which only fires for read-only streaks and never for a write
        or command that keeps failing.
        """
        return self._note_tool_failure_text(
            tool_name, describe_tool_error(tool_name, exc))

    def _note_tool_failure_text(self, tool_name: str, text: str) -> str:
        """:meth:`_note_tool_failure` for a failure that is already a message.

        A malformed call never reaches ``execute``, so it raises nothing --
        but it is still a failure, and a model that keeps re-sending an empty
        terminal call used to get the same line forever with no "you have
        tried this N times" escalation. Counting it here closes that hole.
        """
        streaks = _get_failure_streaks(self)
        streak = streaks.get(tool_name, 0) + 1
        streaks[tool_name] = streak
        if streak >= TOOL_FAILURE_NUDGE_THRESHOLD:
            # Existing 1/3/5 "change strategy" nudge — keep verbatim.
            text += (
                f"\n\n[{tool_name} has failed {streak} times in a row. Do not "
                f"send the same call again: change the command or arguments, "
                f"use a different tool, or stop and report the blocker with "
                f"what you tried.]"
            )
        if streak >= TOOL_FAILURE_HARD_STOP:
            raise ToolFailureLimitExceeded(tool_name, streak, text)
        return text

    def _note_tool_success(self, tool_name: str) -> None:
        streaks = getattr(self, "_tool_failures", None)
        if streaks:
            streaks.pop(tool_name, None)

    async def _dispatch_tool_with_args(self, tool_call: ToolCall,
                                        override_args) -> ToolResult:
        """Like _dispatch_tool but `override_args` (a dict) replaces the
        tool call's parsed arguments. Used by the hook system to let
        pre_tool_use hooks rewrite tool calls.

        This is also the single enforcement point for the gate. Every built-in
        tool and every MCP tool (they are exposed as BaseTool adapters) reaches
        the outside world through here, so a refusal cannot be routed around by
        picking a different tool. The agent proposes; the gate decides; and the
        agent is told why in a form it can report to the user.
        """
        for tool in self.tools:
            if tool.name == tool_call.name:
                if override_args is not None:
                    args = dict(override_args)
                else:
                    # Models (notably tagged-stream fallbacks for non-OpenAI
                    # providers) sometimes wrap or rename the arguments object.
                    # Dispatching that raw makes the tool run on its defaults --
                    # terminal with command="" -> "No command provided" -- which
                    # is recorded as a failed step even though the model meant
                    # a real call. Normalise first; well-formed dicts pass
                    # through untouched. A hook override is already trusted.
                    norm = normalize_tool_arguments(
                        tool_call.name, tool_call.arguments, tool)
                    if not norm.ok:
                        # Never dispatch with empty/unknown args: the tool would
                        # run on its defaults, "succeed" at the wrong job and
                        # teach the model that a malformed call is fine. The
                        # streak counter still sees it, so a model that keeps
                        # re-sending the same empty call is told to change tack.
                        note = getattr(self, "_note_tool_failure_text", None)
                        error = (note(tool_call.name, norm.error)
                                 if callable(note) else norm.error)
                        return ToolResult(success=False, output="",
                                          error=error,
                                          metadata={"failure_kind": "bad_arguments"})
                    args = norm.args or {}
                    if norm.fixes:
                        logger.info("TOOL_ARGS_NORMALIZED tool=%s fixes=%s",
                                    tool_call.name, ",".join(norm.fixes))
                # Prefer the async variant: it is the same ruling, except that
                # an ASK becomes a question the user can answer instead of a
                # verdict decided for them. A sentinel without it (a stub in a
                # test, an older object) keeps the sync behaviour.
                # Typed as Dict[str, Any] so the ``**`` splat matches the
                # gate's keyword-only parameters — an inferred dict of
                # heterogeneous values cannot be splatted against a signature.
                gate_kwargs: Dict[str, Any] = dict(
                    taint=self.taint, origin="agent",
                    agent_id=self.agent_id,
                    project_id=getattr(self, "_current_project_id", ""))
                async_gate = getattr(self.sentinel, "authorize_async", None)
                if async_gate is not None:
                    ruling = await async_gate(tool_call.name, args, **gate_kwargs)
                else:
                    ruling = self.sentinel.authorize(tool_call.name, args, **gate_kwargs)
                if ruling.denied:
                    from kairos import metrics as _metrics

                    _metrics.record_tool_call(tool_call.name, "blocked")
                    return ToolResult(success=False, output="",
                                      error=ruling.message(),
                                      metadata={"gate": ruling.to_dict()})
                token = use_tracker(self.taint)
                try:
                    # Bind the project for the call so a project-scoped policy
                    # (an IM / WeChat project's read-only data档) reaches the
                    # tool here too. Switching to the Coder lane must not walk
                    # around a policy the chat lane enforces.
                    pid = getattr(self, "_current_project_id", "") or ""
                    if pid:
                        from kairos import data_guard

                        with data_guard.use_project(pid):
                            result = await tool.execute(**args)
                    else:
                        result = await tool.execute(**args)
                except Exception as e:
                    # One line the model can act on (cause + next move), plus a
                    # "change strategy" nudge once this tool keeps failing.
                    from kairos import metrics as _metrics

                    _metrics.record_tool_call(tool_call.name, "error")
                    return ToolResult(
                        success=False, output="",
                        error=self._note_tool_failure(tool_call.name, e))
                finally:
                    release_tracker(token)
                from kairos import metrics as _metrics

                _metrics.record_tool_call(tool_call.name,
                                          "ok" if result.success else "error")
                # What the agent just read decides what it may do next.
                self.sentinel.observe_result(tool_call.name, self.taint, tool)
                self._note_tool_success(tool_call.name)
                return _label_untrusted(tool_call.name, result, tool)
        return ToolResult(success=False, output="", error=f"Unknown tool: {tool_call.name}")

    def _note_call_signature(self, tool_name: str,
                             args: Optional[Dict[str, Any]]) -> bool:
        """Track identical consecutive tool calls; True when the agent loops.

        The read-only streak detector answers "is it only investigating?"; it
        says nothing about "is it asking for the *same thing* again?". A model
        that re-issues ``grep`` with byte-identical arguments — because the
        result was truncated, or because it forgot it already ran — burns a
        turn each time and learns nothing. Two identical calls in a row is the
        signal; the third is the loop.
        """
        try:
            sig = f"{tool_name}:{json.dumps(args or {}, sort_keys=True, ensure_ascii=False)}"
        except (TypeError, ValueError):
            sig = f"{tool_name}:<?>"
        prev = getattr(self, "_last_call_sig", None)
        if sig == prev:
            count = getattr(self, "_repeat_call_count", 0) + 1
        else:
            count = 0
        self._last_call_sig = sig
        self._repeat_call_count = count
        return count >= REPEAT_CALL_NUDGE_THRESHOLD

    def _clear_call_signature(self) -> None:
        self._last_call_sig = None
        self._repeat_call_count = 0

    def _hook_override_args(self, tool_call: ToolCall) -> Optional[Dict[str, Any]]:
        """Ask the pre_tool_use hooks whether they want to rewrite the args.

        A raising hook must never abort a turn before its tool result is
        recorded (that orphans the ``tool_calls`` and the provider rejects the
        next request), so a failure degrades to "use the raw arguments".
        """
        try:
            from kairos.hooks import get_runner
            return get_runner().pre_tool_use(
                tool_name=tool_call.name,
                arguments=(tool_call.arguments
                           if isinstance(tool_call.arguments, dict) else {}),
                agent_id=self.agent_id,
                project_id=getattr(self, "_current_project_id", ""),
            )
        except Exception:
            logger.debug("pre_tool_use hook failed; using raw args", exc_info=True)
            return None

    async def _prefetch_parallel_reads(
        self, tool_calls: List[ToolCall],
    ) -> Dict[str, ToolResult]:
        """Run a turn's read-only tool calls concurrently.

        Returns ``{tool_call_id: ToolResult}``. The caller still walks the calls
        in order, publishing events and appending memory exactly as before —
        only the *execution* moves off the critical path, so tool/message
        pairing and bus ordering are unchanged.

        Skipped (returns an empty dict) when the turn has fewer than two
        parallel-safe calls: one call has nothing to overlap with, and going
        through a gather for it only adds overhead.
        """
        safe = [
            tc for tc in tool_calls
            if getattr(tc, "id", "") and tc.name in PARALLEL_READ_TOOLS
        ]
        if len(safe) < 2:
            return {}
        gate = asyncio.Semaphore(MAX_PARALLEL_TOOL_CALLS)

        async def _run(tc: ToolCall) -> tuple[str, ToolResult]:
            async with gate:
                try:
                    result = await self._dispatch_tool_with_args(
                        tc, self._hook_override_args(tc))
                except ToolFailureLimitExceeded:
                    # P0-4.3: the hard-stop verdict must reach the task layer,
                    # not be demoted to a soft failed ToolResult.
                    raise
                except Exception as exc:  # noqa: BLE001 - mirrors the serial path
                    result = ToolResult(success=False, output="", error=str(exc))
                return tc.id, result

        pairs = await asyncio.gather(*(_run(tc) for tc in safe))
        return {call_id: result for call_id, result in pairs}

    async def _handle_write_todos(
        self, arguments: Dict[str, Any],
        task: "AgentTask", turn: int,
    ) -> ToolResult:
        """Apply a ``write_todos`` tool call to ``self.plan_tracker``.

        Round 11 wiring. The LLM emits a fresh plan as a tool call
        (Anthropic / DeepAgents pattern); we diff it against the
        current plan and publish the diff on the bus so the UI
        can render a live "Current plan" panel.

        Returns a synthetic ``ToolResult`` so the agent's tool loop
        continues without a real tool being invoked.
        """
        from kairos.loop.plan import apply_write_todos
        from kairos.tools.base import ToolResult
        try:
            diffs = apply_write_todos(self.plan_tracker, arguments or {})
        except Exception as exc:  # malformed input — surface as tool error
            logger.debug("write_todos apply failed: %s", exc)
            return ToolResult(
                success=False,
                output="",
                error=f"write_todos failed: {exc}",
            )
        # `apply_write_todos` returns a list of diff strings; if
        # the only entry starts with "write_todos: invalid", the
        # input was malformed and the apply was a no-op.
        if diffs and len(diffs) == 1 and diffs[0].startswith("write_todos: invalid"):
            return ToolResult(
                success=False,
                output="",
                error=diffs[0],
            )
        diff_text = "\n".join(diffs) if diffs else "(no changes)"
        # Publish on the bus so the UI can update its plan panel.
        try:
            await self.message_bus.publish(Message(
                sender=self.agent_id,
                topic="plan.updated",
                content=diff_text,
                msg_type="text",
                metadata={
                    "task_id": task.id,
                    "turn": turn + 1,
                    "plan": self.plan_tracker.to_dict(),
                },
            ))
        except Exception:
            logger.debug("plan.updated publish failed (non-fatal)",
                          exc_info=True)
        return ToolResult(
            success=True,
            output=(
                f"Plan updated. Current state:\n"
                f"{self._render_plan_inline()}"
            ),
        )

    def _render_plan_inline(self) -> str:
        """Compact inline rendering of the current plan, used in
        the synthetic tool output so the model can see its own plan
        state in subsequent turns.
        """
        try:
            from kairos.loop.plan import render_plan_block
            return render_plan_block(self.plan_tracker) or "(empty plan)"
        except Exception:
            return "(plan render failed)"

    def refresh_model(self, llm_config: LLMConfig):
        """Swap this agent's LLM provider safely.

        Builds the new provider BEFORE mutating state, so a construction
        failure leaves the agent usable and a concurrent reader never sees a
        new config paired with an old provider.

        NOTE: we deliberately do NOT close the previous provider here. It may
        still be referenced by ``ModelRouter._provider_cache`` (providers are
        cached per role) or by another agent, so closing it would break later
        calls with "client has been closed". The old provider is left for GC —
        same as before this method was hardened.
        """
        new_llm = create_provider(llm_config)
        self._llm_config = llm_config
        self._llm = new_llm

    def fork(self) -> "KairosAgent":
        """Return a parallel-worker copy of this agent.

        Shares the LLM client, tools, message bus, and checkpointer, but gets
        an ISOLATED copy of ``_memory`` (and ``_memory_summary``) plus a fresh
        ``_lock``. This lets best-of-N / team workers run *truly concurrently*
        without one attempt's tool/message history leaking into another.

        The copy keeps the same ``agent_id`` / ``role`` / ``model``; only
        mutable per-run state is reset.
        """
        import copy

        clone = cast("KairosAgent", copy.copy(self))
        # Isolate the mutable per-run state. The baseline ``LLMMessage``
        # objects are appended-to-in-place (run() only appends new ones), so
        # a shallow list copy gives each worker its own history view.
        clone._memory = list(self._memory)
        clone._memory_summary = self._memory_summary
        clone._last_summarized_at_turn = self._last_summarized_at_turn
        clone._lock = asyncio.Lock()
        clone.status = type(self.status).IDLE
        clone.current_turn = 0
        clone.current_tool = None
        clone.current_task = None
        clone.total_turns = 0
        return clone
