"""Turn a provider stream into one ``LLMResponse``, while showing progress.

A stream is the only way a chat surface can say "it is working" before the
answer exists, so every lane that can stream should. But the *loop* still needs
a whole response (content + tool calls + usage + finish reason) to decide what to
do next. This module is that bridge, in one place, so the two lanes cannot drift
apart on the envelope contract:

    plain text chunk            -> answer text
    {"type": "reasoning", ...}  -> hidden reasoning (counted, never the answer)
    {"type": "tool_calls", ...} -> the turn's tool calls
    {"type": "stream_meta", ...}-> finish_reason / usage / reply_from_reasoning

``on_delta`` is called for each *visible* text chunk (async callbacks are
awaited), which is what gets published as ``stream.chunk`` for the UI.
"""
from __future__ import annotations

import inspect
import json
import logging
from typing import Any, AsyncIterator, Callable, Optional

from kairos.llm.base import LLMResponse, ToolCall

logger = logging.getLogger(__name__)


async def consume_stream(chunks: AsyncIterator[Any], *,
                         on_delta: Optional[Callable[[str], Any]] = None,
                         model: str = "") -> LLMResponse:
    """Drain ``chunks`` into an :class:`LLMResponse`, reporting each text delta.

    The hidden-reasoning channel is counted and its reply-flag preserved, but it
    never becomes ``content`` — thinking is not an answer (see the providers).
    """
    from kairos.llm.stream_guard import OpeningGuard

    guard = OpeningGuard(key=model)
    text = ""
    reasoning_chars = 0
    finish_reason = ""
    reply_from_reasoning = False
    usage: dict = {}
    calls: list = []

    async for chunk in chunks:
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
                                logger.debug(
                                    "streaming: tool arguments were not JSON; "
                                    "passing them through as text: %r", args[:80])
                        calls.append(ToolCall(
                            id=tc.get("id", ""), name=tc.get("name", ""),
                            arguments=args if args is not None else "",
                        ))
                    continue
                if kind == "stream_meta":
                    finish_reason = parsed.get("finish_reason") or finish_reason
                    reasoning_chars = int(
                        parsed.get("reasoning_chars") or reasoning_chars)
                    reply_from_reasoning = bool(
                        parsed.get("reply_from_reasoning")
                        or reply_from_reasoning)
                    if parsed.get("usage"):
                        usage = parsed["usage"]
                    continue
                if kind == "reasoning":
                    reasoning_chars = max(
                        reasoning_chars, len(parsed.get("text") or ""))
                    continue
        chunk = guard.feed(chunk)
        if not chunk:
            continue
        text += chunk
        if on_delta is not None:
            try:
                result = on_delta(chunk)
                if inspect.isawaitable(result):
                    await result
            except Exception:  # noqa: BLE001 - a UI callback must not kill the call
                logger.debug("stream delta callback failed", exc_info=True)

    tail_text = guard.flush()
    if tail_text:
        text += tail_text
        if on_delta is not None:
            try:
                result = on_delta(tail_text)
                if inspect.isawaitable(result):
                    await result
            except Exception:  # noqa: BLE001 - a UI callback must not kill the call
                logger.debug("stream delta callback failed", exc_info=True)

    return LLMResponse(
        content=text,
        model=model,
        usage=usage,
        finish_reason=finish_reason,
        tool_calls=calls or None,
        reasoning_chars=reasoning_chars,
        reply_from_reasoning=reply_from_reasoning,
    )


async def stream_supported(client: Any) -> bool:
    """Whether ``client`` offers a usable streaming entry point."""
    return callable(getattr(client, "complete_stream", None))
