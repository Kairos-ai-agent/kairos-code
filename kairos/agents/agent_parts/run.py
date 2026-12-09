"""Mixin AgentRunMixin — split from kairos/agents/base.py."""
from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING, Any, Dict, List, Optional

from kairos.agents.agent_parts.llm import publish_tool_call, screen_model_tool_call
from kairos.agents.agent_parts.tools import REPEAT_CALL_NUDGE
from kairos.context_governor import shrink_for_overflow
from kairos.core.message_bus import Message, MessageBus
from kairos.llm.base import LLMConfig, LLMMessage
from kairos.llm.errors import is_context_length_error
from kairos.tools.base import ToolResult, failure_kind_of

if TYPE_CHECKING:
    from kairos.agents.base import AgentTask

logger = logging.getLogger(__name__)


class AgentRunMixin:
    # Attributes and sibling-mixin methods contributed by the concrete
    # ``KairosAgent`` (or a sibling mixin). Declared here, without values,
    # so mypy can check this mixin standalone — the same convention the
    # other mixins use (see AgentChatMixin / AgentLLMMixin). A name
    # declared here MUST keep the SAME type in every sibling mixin that
    # also declares it. Methods from sibling mixins are declared ``Any``.
    agent_id: str
    role: str
    message_bus: MessageBus
    _llm_config: LLMConfig
    _memory: List[LLMMessage]
    status: Any
    tools: List[Any]
    current_task: Any
    current_turn: int
    total_turns: int
    current_tool: Optional[str]
    plan_tracker: Any
    _output_guardrail: Any
    last_usage: Dict[str, Any]
    _current_project_id: str
    MAX_TOOL_TURNS: int
    # Implemented by the concrete ``KairosAgent`` (``_build_task_prompt``)
    # or a sibling mixin; called from ``_run_impl``.
    _accumulate_usage: Any
    _build_messages: Any
    _build_task_prompt: Any
    _dispatch_tool_with_args: Any
    _fit_request_budget: Any
    _get_tool_schemas: Any
    _handle_write_todos: Any
    _hook_override_args: Any
    _llm_timeout_label: Any
    _llm_timeout_s: Any
    _maybe_summarize_memory: Any
    _note_call_signature: Any
    _prefetch_parallel_reads: Any
    _recover_context_overflow: Any
    _stream_complete: Any

    async def _run_impl(self, task: AgentTask, plan_mode: bool = False) -> str:
        """Internal run implementation (called with lock held)."""
        self.current_task = task
        # Start each run with a clean token accumulator (see self.last_usage).
        self.last_usage = {}
        self.status = AgentStatus.THINKING
        self.current_turn = 0
        self.total_turns = self.MAX_TOOL_TURNS
        self.current_tool = None
        # Stash the project_id on the agent so hooks can reach it without
        # threading it through every call. Default "" for tests that
        # don't care about hooks.
        self._current_project_id = (task.context or {}).get("project_id", "")

        # A Coder run is a round too: the tool-result cache
        # (kairos/tools/cache.py) is a process-wide singleton and its
        # documented lifetime is one round. The full Coder<->Reviewer loop
        # clears it per round (kairos/loop/loop_runner), and so do the chat
        # lanes; this agent's own tool loop -- the one ``coder.chat()`` and
        # every ``spawn_subagent`` child run -- never did, so a file read in a
        # prior run (or by this project's sibling run) could answer a read
        # here. Start every run with a clean cache. Best-effort: a cache hiccup
        # must not fail the run.
        try:
            from kairos.tools.cache import clear_round
            clear_round()
        except Exception:  # noqa: BLE001 - a cache hiccup must not fail the run
            logger.debug("%s: could not clear the round tool cache",
                         self.agent_id, exc_info=True)

        # Check API key
        if not self._llm_config.api_key or self._llm_config.api_key == "sk-placeholder":
            self.status = AgentStatus.ERROR
            error_msg = f"No API key for {self._llm_config.model}. Configure in Settings."
            task.status = "failed"
            task.result = error_msg
            return error_msg

        try:
            # Add task to memory
            user_message = LLMMessage(
                role="user",
                content=self._build_task_prompt(task),
            )
            self._memory.append(user_message)

            # Get tool schemas. In plan_mode, hide tools entirely on the
            # first turn so the agent can't skip planning and start
            # editing. The orchestrator runs plan-mode agents with a
            # plan_mode flag, captures the markdown plan, and asks the
            # user to approve before allowing real tool execution.
            tool_schemas = None if plan_mode else self._get_tool_schemas()

            # Tool-calling loop
            result = ""
            timed_out = False
            # Set when the model repeats a byte-identical tool call: the next
            # request then carries a "change strategy" line as its newest turn.
            repeat_nudge_active = False
            # Sentinel: stays True only if we ran out of turns without
            # breaking out of the for loop (i.e. every turn had at least
            # one tool call, so the agent never converged to a final
            # answer). See the post-loop `if hit_turn_limit` below.
            hit_turn_limit = True
            for turn in range(self.MAX_TOOL_TURNS):
                self.status = AgentStatus.THINKING
                self.current_turn = turn + 1
                self.current_tool = None
                # Announce this turn on the bus. R38.6.3: send to
                # the dedicated ``agent.progress`` topic so the chat
                # thread can filter it out and the Workbench can
                # subscribe separately. The chat view should
                # only show the agent's actual responses, not
                # per-turn reasoning chatter.
                await self.message_bus.publish(Message(
                    sender=self.agent_id,
                    topic="agent.progress",
                    content=f"Turn {turn + 1}/{self.MAX_TOOL_TURNS}: reasoning...",
                    msg_type="text",
                    metadata={"task_id": task.id, "turn": turn + 1,
                              "total_turns": self.MAX_TOOL_TURNS},
                ))
                messages = self._build_messages()
                # A repeated identical call rides the request as the newest
                # user turn, so it is the last thing the model reads before it
                # decides what to do next.
                if repeat_nudge_active:
                    messages.append(
                        LLMMessage(role="user", content=REPEAT_CALL_NUDGE))
                    repeat_nudge_active = False
                # Prompt-budget fit (②): trim before sending so a small local
                # window never rejects the request. No-op without a budget.
                messages, tool_schemas, _ = await self._fit_request_budget(
                    messages, tool_schemas, task_id=task.id, turn=turn + 1,
                )
                # Per-call timeout so a hung provider can't tie up the whole
                # dispatch. asyncio.TimeoutError surfaces as a clear failure
                # to the UI instead of an opaque 2-minute freeze.
                #
                # A "prompt is too long" rejection is retried once from a
                # strictly smaller request instead of being reported. The
                # provider is telling us how to succeed; an error path is
                # only a failure path if we let it be one.
                response = None
                timed_out = False
                for _attempt in range(2):
                    try:
                        response = await asyncio.wait_for(
                            self._stream_complete(messages, tool_schemas, task, turn + 1),
                            timeout=self._llm_timeout_s,
                        )
                        break
                    except asyncio.TimeoutError as exc:
                        # A classified provider timeout is a TimeoutError
                        # subclass. It is NOT the outer wall-clock guard
                        # firing: re-raise it so its own message ("stream
                        # stalled" / "budget exceeded") reaches the user
                        # instead of being flattened into "LLM call timed
                        # out after 60s" (P1-9).
                        from kairos.llm.retry_policy import (
                            LLMBudgetExceeded,
                            LLMStreamStalled,
                        )

                        if isinstance(exc, (LLMStreamStalled, LLMBudgetExceeded)):
                            raise
                        timed_out = True
                        break
                    except Exception as exc:
                        if _attempt == 0 and is_context_length_error(exc):
                            await self._recover_context_overflow(task, exc)
                            messages = shrink_for_overflow(
                                self._build_messages()
                            )[0]
                            continue
                        raise
                if timed_out:
                    # This is a timeout, NOT a tool-call-limit: clear the
                    # sentinel so the post-loop block below doesn't overwrite
                    # our timeout message with "Tool call limit reached".
                    hit_turn_limit = False
                    result = (
                        f"LLM call timed out after {self._llm_timeout_label} "
                        f"on turn {turn + 1}/{self.MAX_TOOL_TURNS}"
                    )
                    await self.message_bus.publish(Message(
                        sender=self.agent_id,
                        topic="task.error",
                        content=result,
                        msg_type="error",
                        metadata={"task_id": task.id, "turn": turn + 1,
                                  "reason": "llm_timeout"},
                    ))
                    break
                if response is None:
                    raise RuntimeError(
                        f"LLM call returned no response on turn {turn + 1}"
                    )

                # Fold this turn's real provider token usage into the run
                # accumulator so the loop can bill accurate tokens. Falls back
                # silently when a provider reports no usage (we then estimate).
                u = getattr(response, "usage", None) or {}
                if u:
                    self._accumulate_usage(u)

                # Store assistant response in memory (always, even if content is empty but has tool_calls)
                self._memory.append(LLMMessage(
                    role="assistant",
                    content=response.content or "",
                    tool_calls=response.tool_calls,
                ))

                # Surface the LLM's interim text so the UI shows something
                # between "thinking" and the final result. This is what the
                # chat page renders as the agent's reply, so it goes out whole
                # (see MAX_PUBLISHED_TEXT for why we no longer clip it).
                interim = (response.content or "").strip()
                if interim:
                    # Telemetry only — must not abort the turn (a raise here
                    # would orphan the assistant ``tool_calls`` recorded above).
                    try:
                        await self.message_bus.publish(Message(
                            sender=self.agent_id,
                            topic="agent.response",
                            content=interim[:MAX_PUBLISHED_TEXT],
                            msg_type="text",
                            metadata={"task_id": task.id, "turn": turn + 1},
                        ))
                    except Exception:
                        logger.debug("agent.response publish failed", exc_info=True)

                # No tool calls -> done
                if not response.tool_calls:
                    result = response.content
                    hit_turn_limit = False
                    break

                # Execute tool calls
                self.status = AgentStatus.ACTING
                # Read-only calls in this turn run concurrently; the loop below
                # still walks them in order, so events and memory pairing are
                # untouched (see `_prefetch_parallel_reads`).
                prefetched = await self._prefetch_parallel_reads(
                    response.tool_calls)
                for tc in response.tool_calls:
                    self.current_tool = tc.name
                    # Dispatch boundary (P1-1 / P1-2 / P2-2): refuse a call
                    # that carries arguments the model was never promised
                    # (``env`` / ``stdin`` / callbacks) or that the project's
                    # read-only data policy screens, BEFORE it is published or
                    # executed. Answer the tool call so the provider does not
                    # see an orphaned ``tool_calls`` on the next request.
                    _denial = screen_model_tool_call(
                        tc.name, tc.arguments, self.tools)
                    if _denial:
                        tool_result = ToolResult(
                            success=False, output="", error=_denial,
                            metadata={"failure_kind": "bad_arguments"})
                        self._memory.append(LLMMessage(
                            role="tool", content=f"Error: {_denial}",
                            tool_call_id=tc.id, name=tc.name,
                        ))
                        try:
                            await self.message_bus.publish(Message(
                                sender=self.agent_id, topic="tool.result",
                                content=f"{tc.name}: {_denial}", msg_type="text",
                                metadata={"task_id": task.id, "tool": tc.name,
                                          "turn": turn + 1,
                                          "failure_kind": "bad_arguments"},
                            ))
                        except Exception:
                            logger.debug("tool.result publish failed", exc_info=True)
                        self.current_tool = None
                        continue
                    # Publish tool call to bus. Telemetry only — a bus failure
                    # must never skip the tool result below, which would leave
                    # this assistant ``tool_calls`` unanswered → provider 400
                    # ("insufficient tool messages following tool_calls").
                    # The payload is redacted inside publish_tool_call:
                    # tool.call rows are persisted to the chat DB.
                    await publish_tool_call(
                        self.message_bus, self.agent_id, tc.name, tc.arguments,
                        task_id=task.id, turn=turn + 1,
                    )

                    # Hooks: let user-defined pre_tool_use hooks see (and
                    # optionally rewrite) the arguments before they hit
                    # the tool. Default no-op if no hooks are installed.
                    # A raising hook must NOT abort the turn before the tool
                    # result is recorded (that would orphan the tool_calls).
                    tc_args = self._hook_override_args(tc)

                    # Round 11: built-in ``write_todos`` interception.
                    # The LLM emits TodoWrite-style plan updates as a
                    # tool call; we apply the diff to the plan_tracker
                    # and short-circuit the dispatch so the tool
                    # itself is never actually invoked.
                    if tc.name == "write_todos" and self.plan_tracker is not None:
                        tool_result = await self._handle_write_todos(
                            tc.arguments if isinstance(tc.arguments, dict) else {},
                            task=task, turn=turn,
                        )
                        self.current_tool = None
                        # Memory injection (matches real tool result shape)
                        self._memory.append(LLMMessage(
                            role="tool",
                            content=tool_result.output if tool_result.success else f"Error: {tool_result.error}",
                            tool_call_id=tc.id,
                            name=tc.name,
                        ))
                        # Publish result on the bus so the chat history
                        # shows the agent's plan update.
                        await self.message_bus.publish(Message(
                            sender=self.agent_id,
                            topic="tool.result",
                            content=tool_result.output[:500] if tool_result.success else f"Error: {tool_result.error}",
                            msg_type="text",
                            metadata={"task_id": task.id, "tool": tc.name,
                                      "turn": turn + 1,
                                      "success": tool_result.success,
                                      "failure_kind": failure_kind_of(tool_result)},
                        ))
                        continue

                    # A prefetched (read-only) call already ran concurrently
                    # with its siblings; reuse that result instead of running
                    # it a second time. The lookup goes through its own
                    # variable: ``tool_result`` is already a ``ToolResult``
                    # here (the write_todos branch above), so it cannot take
                    # the Optional the lookup returns.
                    prefetched_result = prefetched.get(tc.id)
                    tool_result = (
                        prefetched_result
                        if prefetched_result is not None
                        else await self._dispatch_tool_with_args(tc, tc_args)
                    )
                    self.current_tool = None

                    # Post-tool hooks (fire-and-forget).
                    try:
                        from kairos.hooks import get_runner
                        get_runner().post_tool_use(
                            tool_name=tc.name,
                            # A hook always gets a dict: ``tc_args`` is None
                            # only when the pre-tool hook runner itself
                            # failed, and a hook must not have to guard
                            # against that.
                            arguments=(tc_args if isinstance(tc_args, dict)
                                       else {}),
                            result=tool_result,
                            agent_id=self.agent_id,
                            project_id=getattr(self, "_current_project_id", ""),
                        )
                    except Exception:
                        logger.debug("post_tool_use hook dispatch failed",
                                     exc_info=True)

                    # Loop detector: the same call with the same arguments,
                    # twice in a row, cannot produce a different answer.
                    if self._note_call_signature(
                            tc.name,
                            tc_args if isinstance(tc_args, dict)
                            else (tc.arguments
                                  if isinstance(tc.arguments, dict) else None)):
                        repeat_nudge_active = True

                    # Store tool result in memory
                    self._memory.append(LLMMessage(
                        role="tool",
                        content=tool_result.output if tool_result.success else f"Error: {tool_result.error}",
                        tool_call_id=tc.id,
                        name=tc.name,
                    ))

                    # Publish tool result to bus
                    await self.message_bus.publish(Message(
                        sender=self.agent_id,
                        topic="tool.result",
                        content=f"{tc.name}: {'OK' if tool_result.success else tool_result.error}",
                        msg_type="text",
                        metadata={"task_id": task.id, "tool": tc.name,
                                  "success": tool_result.success, "turn": turn + 1,
                                  "failure_kind": failure_kind_of(tool_result)},
                    ))

                # End-of-turn: condense older turns into a running
                # summary (the cloud task-Harness-style retained reasoning).
                # Runs only every _summarize_every_n turns or when
                # memory approaches the token budget, so per-turn cost
                # is usually zero. Indented 16 spaces so it lives
                # inside the for-turn loop body.
                await self._maybe_summarize_memory(turn + 1)

            # We can't use a bare `for/else` here because we're inside
            # a try block (Python parses `else` as a try-else clause).
            # The `hit_turn_limit` sentinel below is set to False by
            # the inner `if not response.tool_calls: break` branch; if
            # it's still True after the loop, every turn produced at
            # least one tool call and the agent never converged.
            if hit_turn_limit:
                result = f"Tool call limit reached after {self.MAX_TOOL_TURNS} turns."

            # Publish final result
            await self.message_bus.publish(Message(
                sender=self.agent_id,
                topic="task.result",
                content=result[:MAX_PUBLISHED_TEXT],
                msg_type="result",
                metadata={"task_id": task.id},
            ))

            task.status = "completed" if not timed_out else "failed"
            task.result = result

            # the cloud task-Harness-style output guardrail hook. If a reviewer
            # guardrail is attached, let it grade the final result.
            # The guardrail publishes its own verdict to the bus; we
            # also stamp the task with a "guardrail" flag so the
            # orchestrator can decide whether to re-dispatch the
            # Coder or surface a warning. We do NOT mutate ``result``
            # itself — the Coder's answer is preserved verbatim so
            # the user can read it even when the guardrail trips.
            if self._output_guardrail is not None:
                try:
                    g_result = await self._output_guardrail.check(
                        self.agent_id, result,
                        context={"task_id": task.id, "role": self.role},
                    )
                    task.guardrail = g_result.to_dict()
                    if g_result.tripwire:
                        logger.warning(
                            "%s: output guardrail tripped (%s): %s",
                            self.agent_id, g_result.severity,
                            g_result.summary,
                        )
                except Exception as exc:
                    logger.warning(
                        "%s: guardrail raised %s; treating as pass",
                        self.agent_id, exc,
                    )
            self.status = AgentStatus.IDLE
            self.current_turn = 0
            self.total_turns = 0
            self.current_tool = None
            return result

        except Exception as e:
            self.status = AgentStatus.ERROR
            task.status = "failed"
            task.result = str(e)
            await self.message_bus.publish(Message(
                sender=self.agent_id,
                topic="task.error",
                content=str(e),
                msg_type="error",
                metadata={"task_id": task.id},
            ))
            return f"Error: {e}"

        finally:
            self.current_task = None
            self.current_turn = 0
            self.total_turns = 0
            self.current_tool = None


# NOTE (split of kairos/agents/base.py): the names below are DEFINED in
# ``kairos.agents.base`` and deliberately imported HERE, at the bottom of
# this module, instead of at the top. ``base`` imports this mixin, so a
# top-level ``from kairos.agents.base import ...`` would deadlock the
# import whenever this module is imported first. At the bottom the class
# is already defined, so both orders work: importing ``base`` first finds
# the names already bound, and importing this module first finds
# ``AgentRunMixin`` already bound when ``base`` imports it back. The moved
# method only reads these names at call time, never at import time.
from kairos.agents.base import AgentStatus, MAX_PUBLISHED_TEXT  # noqa: E402
