"""OpenAI LLM Provider (also compatible with OpenRouter, DeepSeek, etc.)."""

from __future__ import annotations

import json
import logging
import os
import re
from typing import Any, AsyncIterator, Dict, List, Optional

from kairos.llm.base import BaseLLMProvider, LLMConfig, LLMMessage, LLMResponse, ToolCall
from kairos.llm.provider_registry import ProviderRegistry
from kairos.llm.providers.base import format_messages_for_openai
from kairos.llm.tag_markup import TagStream, split_tags

logger = logging.getLogger(__name__)

#: How much of the hidden-reasoning channel a UI hint carries. The full channel
#: can run to tens of thousands of characters on one turn and only its tail is
#: ever displayed, so shipping more would burn WebSocket bandwidth for nothing.
REASONING_TAIL_CHARS = 400


def _reasoning_tail(text: str, n: int = REASONING_TAIL_CHARS) -> str:
    """The last ``n`` characters of ``text`` (what a rolling line shows)."""
    if not text:
        return ""
    return text if len(text) <= n else text[-n:]


def _reasoning_field(message: Any) -> str:
    """The hidden-reasoning text on a message, under either field name.

    OpenAI-compatible servers disagree: DeepSeek and LM Studio use
    ``reasoning_content``; some (vLLM's ``--reasoning-parser``, a few Ollama
    shims) use ``reasoning``. Reading only one of them silently dropped the
    fallback answer on the other. Returns "" when neither is present.
    """
    for attr in ("reasoning_content", "reasoning"):
        value = getattr(message, attr, None)
        if value:
            return value if isinstance(value, str) else str(value)
    return ""


def _normalize_openai_base_url(url: str) -> str:
    """Trim a base_url so the OpenAI SDK's own "/chat/completions" append
    never doubles the path.

    The SDK builds ``<base_url>/chat/completions``. If a base_url already
    ends with a chat path (e.g. ``.../v1/chat`` from a frontend that
    stripped only the last segment of ``.../v1/chat/completions``), the
    request becomes ``.../v1/chat/chat/completions`` (404). Normalize the
    likely variants down to the API root.
    """
    if not url:
        return url
    base = url.rstrip("/")
    base = re.sub(r"/v1/chat/completions$", "", base, flags=re.IGNORECASE)
    base = re.sub(r"/chat/completions$", "", base, flags=re.IGNORECASE)
    base = re.sub(r"/v1/chat$", "", base, flags=re.IGNORECASE)
    base = re.sub(r"/chat$", "", base, flags=re.IGNORECASE)
    return base or url.rstrip("/")


class OpenAIProvider(BaseLLMProvider):
    """OpenAI-compatible provider using the openai Python SDK."""

    def __init__(self, config: LLMConfig):
        super().__init__(config)
        from openai import AsyncOpenAI

        # The SDK's own retry is off on purpose: ResilientProvider owns the
        # retry policy (including the one-retry-then-report rule for timeouts),
        # and two layers multiply their budgets — the SDK's 2 retries on top of
        # 5 attempts is up to 15 requests for one stuck call, which is how a
        # single timeout became ten minutes of spinner.
        kwargs: Dict[str, Any] = {"api_key": config.api_key or "sk-placeholder", "max_retries": 0}
        if config.base_url:
            kwargs["base_url"] = _normalize_openai_base_url(config.base_url)
        # Some OpenAI-compatible proxies (e.g. Cloudflare-fronted ones)
        # reject the SDK's default "OpenAI/Python" user-agent. Allow an
        # override via KAIROS_OPENAI_USER_AGENT so the user can present a
        # different client identity without a rebuild.
        ua = os.environ.get("KAIROS_OPENAI_USER_AGENT", "").strip()
        if ua:
            kwargs["default_headers"] = {"User-Agent": ua}
        self._client = AsyncOpenAI(**kwargs)
        # ``stream_options.include_usage`` is how OpenAI-compatible endpoints
        # report token counts for streamed calls — and streaming is the path
        # the agent loop actually uses, so without it every streamed call was
        # accounted as 0 tokens in the cost ledger. Endpoints that don't know
        # the field reject the whole request rather than ignoring it, so the
        # capability is negotiated once per provider instance in ``stream``.
        self._stream_usage_supported = True

    @staticmethod
    def _rejects_stream_options(exc: Exception) -> bool:
        """True when ``exc`` looks like "I don't know stream_options".

        Only decides whether to retry the same request without the field. A
        false positive costs one extra request before the real error surfaces,
        so the check is deliberately generous; a false negative would only
        mean losing usage reporting again, never a wrong result.
        """
        text = str(exc).lower()
        if "stream_options" in text:
            return True
        return any(word in text for word in (
            "unknown", "unrecognized", "unexpected", "extra fields",
            "invalid request", "unsupported",
        ))

    async def complete(
        self,
        messages: List[LLMMessage],
        tools: Optional[List[dict]] = None,
        temperature: Optional[float] = None,
        max_tokens: Optional[int] = None,
    ) -> LLMResponse:
        # ``Any``-valued on purpose: this dict is an OpenAI-compatible request
        # body (not the SDK's TypedDict), and the ``stream_options`` capability
        # is negotiated at runtime, so no static literal shape can cover it.
        kwargs: Dict[str, Any] = {
            "model": self.config.model,
            "messages": format_messages_for_openai(messages),
            "temperature": temperature or self.config.temperature,
            "max_tokens": max_tokens or self.config.max_tokens,
        }
        if tools:
            kwargs["tools"] = [{"type": "function", "function": t} for t in tools]
            kwargs["tool_choice"] = "auto"

        try:
            response = await self._client.chat.completions.create(**kwargs)
        except Exception as e:
            # Enhanced error handling for better diagnostics. Summarise the provider's
            # reply instead of interpolating it: when the endpoint answers with an HTML
            # block page, ``{e}`` *is* that page, and it used to end up whole in the chat.
            if "text/plain" in str(e).lower() or "not json" in str(e).lower():
                from kairos.llm.errors import describe_provider_error

                raise type(e)(
                    "API returned text/plain instead of JSON. Check base_url and model "
                    f"availability: {describe_provider_error(e)}"
                ) from e
            raise
        
        choice = response.choices[0]
        # Hidden reasoning on the non-streaming path arrives whole on the same
        # message. Count it (an empty reply that spent its budget thinking must
        # be explainable) AND keep the tail so the caller can show a thinking
        # line. It never touches ``content`` below -- unless ``content`` came
        # back empty AND there is reasoning to fall back on (see below).
        reasoning_text = _reasoning_field(choice.message)

        # Small local models (LM Studio's gemma-4-e4b-…, Ollama and friends)
        # and thinking models (deepseek-flash) routinely return an empty
        # ``content`` while filling the hidden-reasoning channel. That reasoning
        # is NOT the answer: promoting it into ``content`` is exactly how a user
        # ends up staring at the model's private monologue ("Let me build a
        # script… Should I ask for clarification?") instead of a reply. The
        # invariant the module has always documented — ``content`` is the answer
        # and only the answer — is enforced here: ``content`` stays whatever the
        # content channel said (empty when empty). The fact that the model
        # thought but did not answer is recorded on ``reply_from_reasoning`` (the
        # decidable telemetry) and the tail is kept for the thinking line, so a
        # caller can retry, explain the empty reply, or nudge the model — never
        # silently receive the thinking as if it were the reply.
        content_text = choice.message.content or ""
        reply_from_reasoning = False
        # Some gateways put the reasoning channel INSIDE content as <think>…</think>
        # markup, and tool calls as <tool_call>{json}</tool_call> text (DeepSeek's
        # streaming path does this). Normalise both, so the same invariant holds
        # on either transport: content is the answer and only the answer.
        tag_content, tag_reasoning, tag_calls = split_tags(content_text)
        if tag_reasoning or tag_calls:
            content_text = tag_content
            reasoning_text = f"{reasoning_text}{tag_reasoning}" if tag_reasoning \
                else reasoning_text
            if tag_calls and not getattr(choice.message, "tool_calls", None):
                parsed_calls = []
                for index, call in enumerate(tag_calls):
                    args = call.get("arguments")
                    if isinstance(args, str):
                        try:
                            args = json.loads(args)
                        except (json.JSONDecodeError, TypeError):
                            logger.debug(
                                "openai provider: tag tool arguments were not "
                                "JSON; passing them through as text: %r",
                                args[:80])
                    parsed_calls.append(ToolCall(
                        id=f"tag_call_{index}", name=str(call.get("name") or ""),
                        arguments=args if args is not None else "",
                    ))
                tagged_tool_calls = parsed_calls
            else:
                tagged_tool_calls = None
        else:
            tagged_tool_calls = None
        if not content_text.strip() and reasoning_text.strip():
            reply_from_reasoning = True
            logger.warning(
                "provider returned empty content with %d chars of reasoning; "
                "NOT using the reasoning channel as the reply "
                "(model=%s, finish_reason=%s)",
                len(reasoning_text), self.config.model,
                choice.finish_reason or "",
            )

        # Parse tool calls (native first; tag markup as a fallback)
        tool_calls = tagged_tool_calls
        if choice.message.tool_calls:
            tool_calls = []
            for tc in choice.message.tool_calls:
                try:
                    args = json.loads(tc.function.arguments)
                except (json.JSONDecodeError, TypeError):
                    args = tc.function.arguments
                tool_calls.append(ToolCall(
                    id=tc.id,
                    name=tc.function.name,
                    arguments=args,
                ))

        return LLMResponse(
            content=content_text,
            model=response.model,
            usage=response.usage.model_dump() if response.usage else {},
            finish_reason=choice.finish_reason or "",
            tool_calls=tool_calls,
            # Thinking models put their hidden reasoning on a separate field.
            # Counting it is what lets an empty answer be explained instead of
            # looking like a silent failure; the tail rides along so a
            # non-streaming caller can show a live thinking line.
            reasoning_chars=len(reasoning_text),
            reasoning_tail=_reasoning_tail(reasoning_text),
            reply_from_reasoning=reply_from_reasoning,
        )

    async def stream(
        self,
        messages: List[LLMMessage],
        tools: Optional[List[dict]] = None,
        temperature: Optional[float] = None,
        max_tokens: Optional[int] = None,
    ) -> AsyncIterator[str]:
        kwargs: Dict[str, Any] = {
            "model": self.config.model,
            "messages": format_messages_for_openai(messages),
            "temperature": temperature or self.config.temperature,
            "max_tokens": max_tokens or self.config.max_tokens,
            "stream": True,
        }
        if tools:
            kwargs["tools"] = [{"type": "function", "function": t} for t in tools]
            kwargs["tool_choice"] = "auto"
        if self._stream_usage_supported:
            kwargs["stream_options"] = {"include_usage": True}
        try:
            response = await self._client.chat.completions.create(**kwargs)
        except Exception as exc:
            if not (self._stream_usage_supported
                    and self._rejects_stream_options(exc)):
                raise
            # The endpoint doesn't know the field. Drop it for good and send
            # the same request again: this costs one extra round trip on the
            # first call of a provider that lacks support, and nothing after.
            logger.info(
                "endpoint rejects stream_options; token usage will not be "
                "reported for streamed calls (model=%s): %s",
                self.config.model, exc,
            )
            self._stream_usage_supported = False
            kwargs.pop("stream_options", None)
            response = await self._client.chat.completions.create(**kwargs)

        # Accumulate tool_call deltas. ``tag_stream`` also splits channel markup
        # that some gateways put inside ``content`` (see kairos/llm/tag_markup).
        tag_stream = TagStream()
        tag_calls: list = []
        tool_calls_by_index: dict = {}
        finish_reason = ""
        reasoning_chars = 0
        reasoning_accum = ""
        content_chars = 0
        usage: dict = {}
        async for chunk in response:
            # Some endpoints attach usage to the last content chunk; others
            # send a trailing chunk with no choices at all.
            chunk_usage = getattr(chunk, "usage", None)
            if chunk_usage is not None:
                usage = (chunk_usage.model_dump()
                         if hasattr(chunk_usage, "model_dump")
                         else dict(chunk_usage))
            choices = getattr(chunk, "choices", None) or []
            if not choices:
                continue
            choice = choices[0]
            if getattr(choice, "finish_reason", None):
                finish_reason = choice.finish_reason or finish_reason
            delta = getattr(choice, "delta", None)
            if delta is None:
                continue
            # Thinking models stream hidden reasoning on its own channel
            # (DeepSeek's ``reasoning_content``). Count it: an empty answer
            # that spent its budget thinking is explainable, one with no
            # evidence at all is not. Never merge it into the reply — thinking
            # is not an answer — but do not drop it without trace either, or
            # the caller cannot tell "said nothing" from "thought hard and
            # said nothing". Hand each increment to the consumer as its own
            # typed envelope (never mixed with the content deltas below) so the
            # UI can show a live thinking line.
            reasoning = _reasoning_field(delta)
            if reasoning:
                reasoning_chars += len(reasoning)
                reasoning_accum += reasoning
                yield json.dumps({"type": "reasoning", "text": reasoning})
            if delta.content:
                for event in tag_stream.feed(delta.content):
                    if event.kind == "text":
                        content_chars += len(event.payload)
                        yield event.payload
                    elif event.kind == "reasoning":
                        reasoning_chars += len(event.payload)
                        reasoning_accum += str(event.payload)
                        yield json.dumps({"type": "reasoning",
                                          "text": event.payload})
                    elif event.kind == "tool_call":
                        tag_calls.append(event.payload)
            if delta.tool_calls:
                for tc_delta in delta.tool_calls:
                    idx = tc_delta.index
                    if idx not in tool_calls_by_index:
                        tool_calls_by_index[idx] = {"id": "", "name": "", "arguments": ""}
                    if tc_delta.id:
                        tool_calls_by_index[idx]["id"] = tc_delta.id
                    if tc_delta.function:
                        if tc_delta.function.name:
                            tool_calls_by_index[idx]["name"] = tc_delta.function.name
                        if tc_delta.function.arguments:
                            tool_calls_by_index[idx]["arguments"] += tc_delta.function.arguments
        for event in tag_stream.flush():
            if event.kind == "text":
                content_chars += len(event.payload)
                yield event.payload
            elif event.kind == "reasoning":
                reasoning_chars += len(event.payload)
                reasoning_accum += str(event.payload)
                yield json.dumps({"type": "reasoning", "text": event.payload})
            elif event.kind == "tool_call":
                tag_calls.append(event.payload)
        # Tag-markup tool calls join the native ones: an action the model
        # intended has to be executed, whichever syntax carried it.
        for index, call in enumerate(tag_calls):
            tool_calls_by_index[("tag", index)] = {
                "id": f"tag_call_{index}",
                "name": str(call.get("name") or ""),
                "arguments": json.dumps(call.get("arguments") or {},
                                        ensure_ascii=False),
            }
        # Yield accumulated tool_calls as JSON
        if tool_calls_by_index:
            calls = []
            for idx in sorted(tool_calls_by_index, key=str):
                tc = tool_calls_by_index[idx]
                try:
                    args = json.loads(tc["arguments"])
                except (ValueError, TypeError):
                    args = tc["arguments"]
                calls.append({"id": tc["id"], "name": tc["name"], "arguments": args})
            yield json.dumps({"type": "tool_calls", "tool_calls": calls})
        # Same rule as ``complete()``: reasoning is not the reply. A thinking
        # model (deepseek-flash) can stream its whole turn on the hidden-reasoning
        # channel and not a single content delta. We used to surface that
        # reasoning as the reply text delta — which is exactly how the user ends
        # up with the model's private monologue in the chat bubble. Instead we
        # emit nothing as text and flag it: a caller (the agent loop) turns the
        # empty streamed answer into its own readable notice / retry, and the
        # ``reply_from_reasoning`` marker keeps the event decidable. A tool call
        # is a legitimate empty-content turn and never flags.
        reply_from_reasoning = False
        if content_chars == 0 and not tool_calls_by_index and reasoning_accum.strip():
            reply_from_reasoning = True
            logger.warning(
                "streamed reply had no content and %d chars of reasoning; "
                "NOT using the reasoning channel as the reply (model=%s)",
                reasoning_chars, self.config.model,
            )
        # Trailing metadata envelope. The stream contract is "plain text
        # deltas plus typed JSON envelopes"; the consumer recognises the
        # ``type`` and never renders this as text.
        yield json.dumps({
            "type": "stream_meta",
            "finish_reason": finish_reason,
            "reasoning_chars": reasoning_chars,
            "reply_from_reasoning": reply_from_reasoning,
            "usage": usage,
        })

    async def close(self):
        await self._client.close()

# Register for all OpenAI-compatible providers
for name in ["openai", "openrouter", "deepseek", "dashscope", "zhipuai", "fireworks", "siliconflow"]:
    ProviderRegistry.register(name, OpenAIProvider)
