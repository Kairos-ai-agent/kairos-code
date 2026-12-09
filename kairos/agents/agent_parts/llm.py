"""Mixin AgentLLMMixin — split from kairos/agents/base.py."""
from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any, Dict, List, Optional, Tuple

from kairos.core.message_bus import Message, MessageBus
from kairos.llm.base import LLMConfig, LLMResponse, ToolCall
from kairos.llm.provider_registry import create_provider

logger = logging.getLogger(__name__)


#: How many characters of the model's hidden reasoning one ``agent.thinking``
#: message carries. The full channel can run to ~24k characters on a single
#: turn and only the tail is ever displayed, so only the tail leaves the process.
AGENT_THINKING_TAIL_CHARS = 400

#: Minimum seconds between two streamed ``agent.thinking`` messages. A reasoning
#: model streams one delta per token; without a floor that is one WebSocket
#: frame (and one DB write path) per token, which swamps the socket.
AGENT_THINKING_MIN_INTERVAL_S = 0.15


def _thinking_tail(text: str, n: int = AGENT_THINKING_TAIL_CHARS) -> str:
    """The last ``n`` characters of ``text``."""
    if not text:
        return ""
    return text if len(text) <= n else text[-n:]


def redact_tool_args_for_reporting(args: Any) -> str:
    """JSON of a tool call's arguments, safe to put on the message bus.

    ``tool.call`` is persisted into the chat DB, so a credential the model
    put in a command / argument must never reach it verbatim. Sentinel's
    pattern list is the single source of redactions; a trimmed install falls
    back to the data guard's flag-only masking rather than leaking text.
    """
    try:
        blob = json.dumps(args, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        blob = str(args)
    try:
        from kairos.data_guard import redact_for_reporting

        return redact_for_reporting(blob)
    except Exception:  # noqa: BLE001 - never let telemetry break a tool call
        return blob


async def publish_tool_call(bus: Any, sender: str, tool_name: str, args: Any,
                            *, task_id: str = "", turn: int = 0,
                            source: str = "") -> None:
    """Publish the single ``tool.call`` telemetry message for one call.

    Kept here (rather than duplicated in the two agent loops) so there is one
    place where the persisted payload is redacted. A bus failure is logged and
    swallowed: an unanswered ``tool_calls`` on the provider side is worse than
    a missing telemetry row.
    """
    metadata: Dict[str, Any] = {"task_id": task_id, "tool": tool_name,
                                "turn": turn}
    if source:
        metadata["source"] = source
    try:
        await bus.publish(Message(
            sender=sender,
            topic="tool.call",
            content=(f"Calling {tool_name}("
                     f"{redact_tool_args_for_reporting(args)[:200]})"),
            msg_type="text",
            metadata=metadata,
        ))
    except Exception:  # noqa: BLE001 - telemetry must never break a tool call
        logger.debug("tool.call publish failed", exc_info=True)


def screen_model_tool_call(tool_name: str, args: Any, tools: List[Any]) -> Optional[str]:
    """Refusal reason for a model-produced call, or ``None`` to proceed.

    Two checks, both at the dispatch boundary and both a no-op for ordinary
    calls:

    1. the schema contract — a key the model was never told about (``env``,
       ``stdin``, ``stream``, callbacks) is a shadow capability and is refused
       before the tool runs;
    2. the project's data read-only screen — ``screen_tool_arguments`` inspects
       executable-text fields (``command`` / ``code`` / ``edits[].content``)
       and refuses a write against a read-only data project.
    """
    if isinstance(args, dict):
        tool = next((t for t in tools
                     if getattr(t, "name", None) == tool_name), None)
        if tool is not None:
            try:
                from kairos.tools.arg_normalize import normalize_tool_arguments
                from kairos.tools.terminal import undeclared_argument_keys

                # Normalise first: aliases (``cmd`` -> ``command``, ``file``
                # -> ``path``) and wrapper keys are legitimate and repaired
                # by the dispatcher anyway. Only a key that survives that
                # repair is a genuine undeclared capability.
                norm = normalize_tool_arguments(tool_name, args, tool)
                candidate = norm.args if norm.ok else args
                bad = undeclared_argument_keys(tool, candidate)
            except Exception:  # noqa: BLE001 - a probe must not break a call
                bad = []
            if bad:
                return (
                    f"undeclared tool argument(s) for {tool_name}: "
                    f"{', '.join(bad)}; the model-facing schema does not "
                    f"allow them.")
    # 3. The external-session data lock (ability layer). Unlike the command
    #    screen above, this does NOT try to guess whether a snippet writes to a
    #    database: in an IM turn, code execution and unknown tools are refused
    #    outright. Fail-closed: a screening error is a refusal, not a pass.
    try:
        from kairos.im_data_lock import screen_im_tool

        im_denial = screen_im_tool(tool_name, args)
        if im_denial:
            return im_denial
    except Exception as exc:  # noqa: BLE001 - fail closed on a broken gate
        logger.exception("im data lock unavailable; refusing %s", tool_name)
        return (f"refused: the external-session data lock could not be "
                f"consulted ({type(exc).__name__})")

    try:
        from kairos.data_guard import screen_tool_arguments

        return screen_tool_arguments(tool_name, args)
    except Exception:  # noqa: BLE001 - a guard failure must not block a call
        logger.debug("tool argument screen unavailable", exc_info=True)
        return None




class AgentLLMMixin:
    # Attributes contributed by the concrete ``KairosAgent`` (which inherits
    # this mixin). They are assigned in ``KairosAgent.__init__`` (or in a
    # sibling mixin), so mypy cannot see them on ``self`` here unless we
    # declare them. Typed as the real runtime types where known.
    #
    # NOTE: a name declared here MUST be declared with the SAME type in every
    # sibling mixin that also declares it — mypy rejects a concrete class
    # whose bases disagree on an attribute's type.
    _llm_config: LLMConfig
    _llm: Any                       # provider instance (BaseLLMProvider or a
                                    # resilience wrapper around one)
    _chat_llm_cache: Optional[Tuple[str, Any, LLMConfig]]
    agent_id: str
    message_bus: MessageBus
    temperature: Optional[float]
    tools: List[Any]

    @property
    def _llm_timeout_s(self) -> Optional[float]:
        """Per-call wall-clock timeout in seconds, or ``None`` for no limit.

        ``LLMConfig.timeout_s`` (provider level) governs when set: 0 or a
        negative number means "no limit" — a local model on modest hardware can
        legitimately need several minutes for one turn, and the 120s historical
        default is what made Kairos disconnect (``Client disconnected. Stopping
        generation...``) mid-answer. Unset (``None``) keeps the exact previous
        behaviour (``timeout or 60``), so a cloud provider's deadline is never
        silently lengthened or shortened.

        P1: a durable task (``kairos.chat_tasks``) is background work — nobody
        is watching a spinner, so one call is allowed its whole per-call budget
        (``DEFAULT_TOTAL_BUDGET_S``, 600s) instead of the 120s cloud default.
        Without this the wider budget would only buy five 120s attempts: each
        one cut, thrown away and retried, which is exactly the "it stopped
        halfway" behaviour the budget was raised to stop. The budget still
        bounds the call, and the task lane's stall detection is progress-based.
        """
        # One authoritative clock (P1-9). A ResilientProvider already owns a
        # per-attempt timeout, a total budget and a per-read stream-stall
        # guard, and — crucially — *classifies* which one fired. An outer
        # 60s wait_for used to kill the call first and flatten
        # ``LLMStreamStalled`` / ``LLMBudgetExceeded`` into a generic timeout.
        # Defer to the provider: let the outer wait span its whole budget plus
        # a small margin, or leave it unlimited when the budget is disabled.
        try:
            from kairos.llm.resilient import ResilientProvider

            provider = getattr(self, "_llm", None)
        except Exception:  # noqa: BLE001 - a probe must never break a call
            provider = None
        if isinstance(provider, ResilientProvider):
            try:
                budget = provider._total_budget()
            except Exception:  # noqa: BLE001
                budget = self._per_call_budget_s()
            if budget is None:
                return None
            return max(float(budget) + 30.0, 1.0)

        raw = getattr(self._llm_config, "timeout_s", None)
        if raw is not None:
            try:
                value = float(raw)
            except (TypeError, ValueError):
                value = None
            if value is not None:
                return None if value <= 0 else value
        if self._in_task_lane():
            budget = self._per_call_budget_s()
            if budget:
                return max(float(self._llm_config.timeout or 0), budget)
        return float(self._llm_config.timeout or 60)

    @staticmethod
    def _in_task_lane() -> bool:
        """Whether this turn is executing for a durable background task."""
        try:
            from kairos.chat_tasks import TASK_LANE

            return bool(TASK_LANE.get())
        except Exception:  # noqa: BLE001 - a probe must never break a chat
            logger.debug("task lane probe failed", exc_info=True)
            return False

    def _per_call_budget_s(self) -> Optional[float]:
        """This provider's per-call ceiling (``None`` = unlimited)."""
        try:
            from kairos.llm.retry_policy import resolve_total_budget

            return resolve_total_budget(
                getattr(self._llm_config, "total_budget_s", None))
        except Exception:  # noqa: BLE001 - fall back to the historical timeout
            logger.debug("per-call budget probe failed", exc_info=True)
            return None

    @property
    def _llm_timeout_label(self) -> str:
        """Human label for the per-call timeout, safe when it is unlimited."""
        seconds = self._llm_timeout_s
        return "no limit" if seconds is None else f"{seconds:.0f}s"

    def _light_tools_active(self) -> bool:
        """Whether only the core tool schemas should be advertised (task ③)."""
        from kairos.tools.light_mode import is_light_mode
        return is_light_mode(self._llm_config)

    # -- chat lane: model choice + streaming --------------------------------

    def _chat_llm(self):
        """``(provider, config)`` the **chat** lane should call.

        ``model_policy.chat`` (settings.json / ``KAIROS_CHAT_MODEL``) can point
        short conversational turns at a non-reasoning model while long work keeps
        the active one. Unset -> the agent's own provider, unchanged. The chosen
        provider is cached per (model, key, base_url) so a chat turn never pays
        for a second client.
        """
        from kairos.llm.model_policy import chat_model_for, load_policy

        try:
            policy = load_policy()
        except Exception:  # noqa: BLE001 - a bad policy file must not break chat
            logger.debug("model policy unavailable; using the active model",
                         exc_info=True)
            return self._llm, self._llm_config
        target = chat_model_for(getattr(self._llm_config, "model", ""), policy)
        if not target:
            return self._llm, self._llm_config
        cache = getattr(self, "_chat_llm_cache", None)
        if cache is not None and cache[0] == target:
            return cache[1], cache[2]
        from kairos.llm.resilient import wrap_with_resilience

        cfg = self._llm_config.model_copy(update={"model": target})
        provider = wrap_with_resilience(create_provider(cfg))
        self._chat_llm_cache = (target, provider, cfg)
        logger.info(
            "%s: chat lane uses model_policy.chat=%r (active model is %r)",
            getattr(self, "agent_id", "?"), target,
            getattr(self._llm_config, "model", "?"),
        )
        return provider, cfg

    def _chat_streaming_enabled(self, provider=None) -> bool:
        """Whether the chat lane streams its answer (first token shows early).

        Precedence: ``KAIROS_CHAT_STREAM`` (0/1) -> ``LLMConfig.chat_streaming``
        -> on for a cloud endpoint, off for a local one (a local model's stream
        is often the same latency as its completion, and some local servers do
        not implement it).
        """
        import os

        env = (os.environ.get("KAIROS_CHAT_STREAM") or "").strip().lower()
        if env in ("0", "false", "no", "off"):
            return False
        if env in ("1", "true", "yes", "on"):
            return True
        cfg = getattr(self._llm_config, "chat_streaming", None)
        if isinstance(cfg, bool):
            return cfg
        from kairos.llm.retry_policy import host_is_local
        from kairos.llm.stream_guard import stream_unsafe

        model = getattr(self._llm_config, "model", "") or ""
        if stream_unsafe(model):
            # Learned on a previous turn: this model's stream carries channel /
            # tool syntax as text, so streaming produced a worse answer.
            return False
        from kairos.llm.model_policy import is_reasoning_model

        if is_reasoning_model(model):
            # A reasoning model streams its hidden thinking first, so the user
            # still sees nothing until the answer starts — the latency win is
            # small and the markup risk is real. Turns on automatically once
            # model_policy.chat points the chat lane at a non-reasoning model.
            logger.debug("%s: not streaming chat (%r is a reasoning model)",
                         getattr(self, "agent_id", "?"), model)
            return False
        return not host_is_local(getattr(self._llm_config, "base_url", None))

    async def _chat_completion(self, messages, tools, turn: int) -> LLMResponse:
        """One model call for the chat lane, streamed when possible.

        Streaming is what turns 「反应速度很慢」 into "it started answering in a
        second": each content delta is published as ``stream.chunk`` so the
        web/IM surface can show progress, and the returned ``LLMResponse`` is
        identical in shape to the non-streaming one. When the provider cannot
        stream (or raises before the first chunk) ``_stream_complete`` degrades
        to ``complete()`` by itself.
        """
        provider, _cfg = self._chat_llm()
        task_id = getattr(getattr(self, "current_task", None), "id", "")
        if self._chat_streaming_enabled(provider):
            from types import SimpleNamespace

            # The stream publishes its own `agent.thinking` (throttled hints
            # plus a closing one), or hands the turn to `_fallback_complete`
            # which publishes instead. Nothing is published here.
            return await self._stream_complete(
                messages, tools, SimpleNamespace(id=task_id), turn,
                provider=provider,
            )
        # No stream was attempted, so nothing has been published for this turn:
        # the whole reasoning channel arrives with the response, and this is
        # the one hint the chat lane publishes for it.
        resp = await asyncio.wait_for(
            provider.complete(messages, tools=tools,
                              temperature=self.temperature),
            timeout=self._llm_timeout_s,
        )
        await self._publish_complete_reasoning(resp, task_id, turn)
        return resp

    def _prompt_budget(self) -> Optional[int]:
        """Total prompt-token ceiling for one request, or ``None`` (unset).

        An explicit provider-level ``max_prompt_tokens`` wins; otherwise a known
        ``context_window`` yields the window minus room for the answer and the
        fixed request overhead (tool schemas). ``None`` means "no pre-emptive
        trimming" — the historical behaviour — so nothing changes for a cloud
        model whose window nobody configured.
        """
        explicit = getattr(self._llm_config, "max_prompt_tokens", None)
        if explicit is not None:
            try:
                value = int(explicit)
            except (TypeError, ValueError):
                value = 0
            if value > 0:
                return value
        window = getattr(self, "_context_window", None)
        if not window:
            return None
        try:
            window = int(window)
        except (TypeError, ValueError):
            return None
        if window <= 0:
            return None
        reserve_out = getattr(self._llm_config, "max_tokens", 0) or 4096
        # The reply must fit in the same window; never reserve more than half of
        # it, or a small window would leave no room for the prompt at all.
        reserve = min(int(reserve_out), max(512, window // 2))
        return max(1024, window - reserve)

    async def _fit_request_budget(self, messages, tool_schemas,
                                  *, task_id: str = "", turn: int = 0):
        """Trim an assembled request to the prompt budget before it is sent.

        Returns ``(messages, tool_schemas, report)``. A no-op that returns the
        inputs untouched when no budget is configured. Telemetry rides
        ``agent.progress`` so a trim is auditable and is never silent.
        """
        from kairos.context_governor import fit_to_budget
        from kairos.tools.light_mode import CORE_TOOL_NAMES

        budget = self._prompt_budget()
        if not budget:
            return messages, tool_schemas, None
        fitted, fitted_tools, report = fit_to_budget(
            messages, tool_schemas, budget,
            core_tool_names=CORE_TOOL_NAMES,
        )
        if report is None or not report.trimmed:
            return fitted, fitted_tools, report
        # Dropping whole messages can break tool-call/reply pairing; the same
        # repair the overflow path uses keeps the request provider-valid.
        sanitize = getattr(self, "_sanitize_memory", None)
        if sanitize is not None:
            fitted = sanitize(fitted)
        logger.info(
            "%s: request trimmed to the %d-token prompt budget — %s "
            "(~%d → ~%d tokens)",
            getattr(self, "agent_id", "?"), budget, report.summary(),
            report.approx_tokens_before, report.approx_tokens_after,
        )
        try:
            await self.message_bus.publish(Message(
                sender=self.agent_id,
                topic="agent.progress",
                content=(
                    f"Prompt trimmed to fit the model window "
                    f"(~{report.approx_tokens_before} → "
                    f"~{report.approx_tokens_after} tokens): {report.summary()}."
                ),
                msg_type="text",
                metadata={
                    "task_id": task_id,
                    "turn": turn,
                    "reason": "prompt_budget_trimmed",
                    "budget_tokens": budget,
                    "trimmed": {
                        "elided": report.elided,
                        "tools_dropped": report.tools_dropped,
                        "dropped": report.dropped,
                        "system_trimmed": report.system_trimmed,
                    },
                },
            ))
        except Exception:  # noqa: BLE001 - telemetry must never break a call
            logger.debug("prompt-trim telemetry publish failed", exc_info=True)
        return fitted, fitted_tools, report

    async def _publish_thinking(
        self, text: str, *, task_id: str = "", turn: int = 0,
        reasoning_chars: int = 0, transient: bool = False, done: bool = False,
    ) -> None:
        """Publish the TAIL of the model's hidden reasoning as ``agent.thinking``.

        The WebSocket/persistence layer already knew this topic
        (``api/routes/websocket.py`` AGENT_STATE_TRIGGERS,
        ``Persistence.CHAT_TOPICS``) but nothing ever published it, so the UI's
        "thinking" line had no real source. This is that source.

        ``transient=True`` marks a mid-stream hint: the UI shows it as a single
        rolling line and drops it when the answer starts, so it is not worth
        persisting (``Orchestrator._persist_message`` skips it). ``done=True``
        marks the closing hint of a stream — the answer is about to start, so
        the UI must NOT re-show the tail it just cleared.

        Invariant: the reasoning text travels on this channel ONLY. It is never
        appended to ``LLMResponse.content`` — thinking is not an answer.
        """
        tail = _thinking_tail(text)
        if not tail:
            return
        metadata = {"task_id": task_id, "turn": turn,
                    "reasoning_chars": reasoning_chars}
        if transient:
            metadata["transient"] = True
        elif done:
            metadata["thinking_done"] = True
        try:
            await self.message_bus.publish(Message(
                sender=self.agent_id,
                topic="agent.thinking",
                content=tail,
                msg_type="text",
                metadata=metadata,
            ))
        except Exception:
            logger.debug("agent.thinking publish failed", exc_info=True)

    async def _publish_complete_reasoning(self, resp, task_id: str = "",
                                          turn: int = 0) -> None:
        """Publish a NON-streaming reply's reasoning tail, when it has one.

        ``chat()`` uses ``complete()``, not ``stream()``, so the whole reasoning
        channel arrives in one piece after the call returns. There is nothing to
        throttle here — a single message is what lets the UI show what the model
        was thinking instead of a bare spinner. It is NOT marked ``done``: there
        is no earlier tail to clear, so the rolling line should show this text.
        """
        tail = getattr(resp, "reasoning_tail", "") or ""
        if not tail:
            return
        await self._publish_thinking(
            tail, task_id=task_id, turn=turn,
            reasoning_chars=int(getattr(resp, "reasoning_chars", 0) or 0),
        )

    async def _fallback_complete(self, messages, tools, llm, task,
                                 turn_no: int) -> LLMResponse:
        """The unstreamed answer for a turn whose stream failed or ran dry.

        Streaming fell through, so no `agent.thinking` hint has been published
        for this turn yet: the whole reasoning channel arrives with the
        response, and this is the single place that publishes it. Every other
        publisher is on a path this one did not take — a stream that produced
        chunks publishes its own closing hint, and a lane that never tried to
        stream publishes its own — so a turn reaches exactly one of them.
        """
        with self._traced_llm_call(messages, tools) as _trace_span:
            resp = await llm.complete(messages, tools=tools,
                                      temperature=self.temperature)
        _trace_span.set_output(
            content=resp.content,
            prompt_tokens=resp.usage.get("prompt_tokens", 0),
            completion_tokens=resp.usage.get("completion_tokens", 0),
            finish_reason=resp.finish_reason,
        )
        await self._publish_complete_reasoning(resp, task.id, turn_no)
        return resp

    async def _stream_complete(self, messages, tools, task, turn_no: int,
                               provider=None) -> LLMResponse:
        """Call LLM with streaming. Each content delta is published as a
        `stream.chunk` event so the UI can render a typewriter effect.

        Falls back to non-streaming `complete()` if the provider raises
        any streaming-specific error — better a working non-stream than a
        crashed tool call.

        ``provider`` lets the chat lane stream through the provider it picked
        from ``model_policy`` (see ``_chat_completion``); when omitted the
        agent's own provider is used, exactly as before.
        """
        llm = provider if provider is not None else self._llm
        accumulated_text = ""
        accumulated_tool_calls = []
        finish_reason = ""
        model_name = self._llm_config.model
        usage: Dict[str, Any] = {}
        reasoning_chars = 0
        reply_from_reasoning = False
        chunk_seq = 0
        # Hidden-reasoning text streamed so far, and the last moment we
        # published a (throttled) hint from it.
        reasoning_text = ""
        last_think_at = 0.0
        # Did the provider actually stream anything? A provider that "supports"
        # stream() but yields nothing must degrade to a normal completion, not be
        # reported as an empty answer (some stubs and some gateways do this).
        saw_chunks = 0
        # The first characters are held back until the stream is known to carry
        # prose (see kairos/llm/stream_guard): a model that streams channel
        # markup as text must fall back to a non-streaming call BEFORE anything
        # is shown, not after the user has read a line of syntax.
        from kairos.llm.stream_guard import OpeningGuard

        guard = OpeningGuard(key=str(getattr(self._llm_config, "model", "")
                                     or self._llm_config.model))

        try:
            with self._traced_llm_call(messages, tools) as _trace_span:
                stream_ctx = llm.stream(messages, tools=tools,
                                        temperature=self.temperature)
        except Exception as e:
            logger.debug("stream() unavailable, falling back to complete(): %s", e)
            return await self._fallback_complete(
                messages, tools, llm, task, turn_no)

        # Iterate chunks. The provider's stream() is an AsyncIterator[str]
        # — OpenAI emits raw delta strings AND a final sentinel
        # '{"type":"tool_calls", "tool_calls":[...]}' line that we have to
        # parse out. Other providers may differ; we tolerate either.
        try:
            async for chunk in stream_ctx:
                saw_chunks += 1
                # The stream contract is "plain text deltas plus typed JSON
                # envelopes". Only *known* envelope types are consumed;
                # anything else — including content that merely starts with
                # "{" — falls through and is treated as text, exactly as it
                # was before.
                if isinstance(chunk, str) and chunk.startswith("{"):
                    parsed = None
                    try:
                        parsed = json.loads(chunk)
                    except (json.JSONDecodeError, ValueError):
                        parsed = None
                    if isinstance(parsed, dict):
                        kind = parsed.get("type")
                        if kind == "tool_calls":
                            for tc in parsed.get("tool_calls") or []:
                                args = tc.get("arguments")
                                if isinstance(args, str):
                                    try:
                                        args = json.loads(args)
                                    except (json.JSONDecodeError, TypeError):
                                        pass
                                accumulated_tool_calls.append(ToolCall(
                                    id=tc.get("id", ""),
                                    name=tc.get("name", ""),
                                    arguments=args if args is not None else "",
                                ))
                            continue
                        if kind == "stream_meta":
                            # What the provider only knows at the end of the
                            # stream: why it stopped, how much hidden thinking
                            # it did, and the token usage the cost ledger
                            # needs. Without this every streamed call was
                            # recorded as 0 tokens and an empty reply could
                            # not say why it was empty.
                            finish_reason = (
                                parsed.get("finish_reason") or finish_reason
                            )
                            reasoning_chars = int(
                                parsed.get("reasoning_chars") or reasoning_chars
                            )
                            reply_from_reasoning = bool(
                                parsed.get("reply_from_reasoning")
                                or reply_from_reasoning
                            )
                            stream_usage = parsed.get("usage") or {}
                            if stream_usage:
                                usage = stream_usage
                            continue
                        if kind == "reasoning":
                            # A hidden-reasoning increment (see the provider:
                            # ``reasoning_content`` is never merged into the
                            # content deltas). Accumulate it for the closing
                            # message and, throttled, publish its tail so the
                            # UI can show a live thinking line.
                            reasoning_text += parsed.get("text") or ""
                            now = time.monotonic()
                            if (reasoning_text
                                    and now - last_think_at
                                        >= AGENT_THINKING_MIN_INTERVAL_S):
                                last_think_at = now
                                await self._publish_thinking(
                                    reasoning_text,
                                    task_id=task.id, turn=turn_no,
                                    reasoning_chars=len(reasoning_text),
                                    transient=True,
                                )
                            continue
                # Plain text delta — emit as stream.chunk and accumulate.
                chunk = guard.feed(chunk)
                if not chunk:
                    continue
                accumulated_text += chunk
                chunk_seq += 1
                # Publish every delta. Throttling is the UI's job.
                await self.message_bus.publish(Message(
                    sender=self.agent_id,
                    topic="stream.chunk",
                    content=chunk,
                    msg_type="text",
                    metadata={
                        "task_id": task.id,
                        "turn": turn_no,
                        "seq": chunk_seq,
                        "accumulated_len": len(accumulated_text),
                    },
                ))
        except Exception as e:
            logger.debug("Stream interrupted mid-way (%s); falling back", e)
            # Close the abandoned provider stream: raising out of the loop body
            # (the markup guard does exactly that) would otherwise leave the HTTP
            # stream open until the async generator is collected.
            aclose = getattr(stream_ctx, "aclose", None)
            if aclose is not None:
                try:
                    await aclose()
                except Exception:  # noqa: BLE001 - closing is best-effort
                    logger.debug("closing the stream failed", exc_info=True)
            from kairos.llm.retry_policy import (
                LLMBudgetExceeded,
                LLMStreamStalled,
            )

            if isinstance(e, (LLMStreamStalled, LLMBudgetExceeded)):
                # "The provider went silent" and "the call ran out of time" are
                # not fixed by asking again non-streamed — that only buys a
                # second wait of the same length, which is exactly the frozen
                # spinner the stall guard exists to end. Let the caller park or
                # report it.
                logger.warning("stream ended by %s; not retrying it as a "
                               "non-streaming call", type(e).__name__)
                raise
            if accumulated_text:
                # Part of the answer is already on screen: replaying the request
                # non-streamed would print the same text twice.
                logger.warning("stream broke after %d chars were shown; "
                               "surfacing it instead of replaying",
                               len(accumulated_text))
                raise
            # Fall back to non-stream so we still get a final answer.
            try:
                return await self._fallback_complete(
                    messages, tools, llm, task, turn_no)
            except Exception:
                # Re-raise the original stream error if complete also fails.
                raise

        # Release whatever the guard was still holding (a short answer never
        # reaches the guard's decision threshold).
        if saw_chunks == 0 and not accumulated_tool_calls:
            logger.info(
                "%s: provider streamed no chunks; using a non-streaming call "
                "for this turn", getattr(self, "agent_id", "?"),
            )
            return await self._fallback_complete(
                messages, tools, llm, task, turn_no)

        tail_text = guard.flush()
        if tail_text:
            accumulated_text += tail_text
            chunk_seq += 1
            await self.message_bus.publish(Message(
                sender=self.agent_id,
                topic="stream.chunk",
                content=tail_text,
                msg_type="text",
                metadata={"task_id": task.id, "turn": turn_no,
                          "seq": chunk_seq,
                          "accumulated_len": len(accumulated_text)},
            ))

        # The reasoning is over. Publish a closing hint that carries the tail
        # and the total character count, so the UI can fold the rolling line
        # back into the process block (and a refresh still shows the model did
        # think). Mid-stream hints above are marked transient; this one is not.
        if reasoning_text:
            await self._publish_thinking(
                reasoning_text, task_id=task.id, turn=turn_no,
                reasoning_chars=len(reasoning_text), done=True,
            )

        # Record the streaming call's output on the trace span
        # (started at the top of _stream_complete). usage is populated
        # by the underlying provider if it tracks it; otherwise empty.
        try:
            _trace_span.set_output(
                content=accumulated_text[:500] if accumulated_text else "",
                prompt_tokens=int(usage.get("prompt_tokens", 0)) if usage else 0,
                completion_tokens=int(usage.get("completion_tokens", 0)) if usage else 0,
                finish_reason=finish_reason,
            )
        except Exception:
            pass
        return LLMResponse(
            content=accumulated_text,
            model=model_name,
            usage=usage,
            finish_reason=finish_reason,
            tool_calls=accumulated_tool_calls if accumulated_tool_calls else None,
            reasoning_chars=reasoning_chars,
            reply_from_reasoning=reply_from_reasoning,
        )

    def _traced_llm_call(self, messages, tools=None):
        """Return a context manager that wraps an LLM call in a tracer
        span. The default tracer is a no-op (in-memory) so this is
        safe to call from any code path; production users wire
        Langfuse / OTLP via ``init_default_tracer()``.

        Usage:
            with self._traced_llm_call(messages, tools) as span:
                response = await self._llm.complete(messages, tools=tools)
                span.set_output(...)
        """
        from kairos.observability import get_default_tracer
        tracer = get_default_tracer()
        # Build a list-shaped copy for the message_count attribute
        msgs_list = list(messages) if messages else []
        return tracer.llm_call(
            model=getattr(self._llm_config, "model", "unknown"),
            provider=getattr(self._llm_config, "provider", ""),
            messages=msgs_list,
        )

    def _get_tool_schemas(self) -> Optional[List[dict]]:
        """Get tool schemas for LLM function calling.

        In light mode (a small local model, or an explicit ``light_tools``) only
        the core tools' schemas are returned: the ~22-schema catalogue is the
        largest single block of a small prompt and the block that pushed a real
        request past an 8192-token window. The tools stay wired on the agent
        (an unexpected call is still dispatched); only what the model is *told*
        about is narrowed. Default mode returns every tool, unchanged.
        """
        if not self.tools:
            return None
        from kairos.tools.light_mode import is_light_mode, select_light_tools

        chosen = select_light_tools(self.tools) if is_light_mode(
            self._llm_config) else list(self.tools)
        if not chosen:
            # A model misconfigured into light mode but wired with none of the
            # core tools must not end up with an empty toolset — fall back to
            # the full list rather than silently disabling tools.
            chosen = list(self.tools)
        schemas = []
        for tool in chosen:
            schema = tool.to_schema()
            schemas.append({
                "name": schema["name"],
                "description": schema.get("description", ""),
                "parameters": schema.get("parameters", {
                    "type": "object",
                    "properties": {},
                }),
            })
        return schemas
