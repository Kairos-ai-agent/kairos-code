"""Some OpenAI-compatible gateways put channel markup INSIDE ``content``.

DeepSeek's native protocol separates the hidden-reasoning channel
(``reasoning_content``) from the answer, and Kairos relies on that: reasoning is
counted, never promoted into the reply. But the same endpoint, when asked to
**stream**, can send the raw template instead —

    <think>The user wants me to...</think>
    好的，直接执行。
    <tool_call>{"name": "terminal", "arguments": {...}}</tool_call>

— so the visible answer would contain the model's private monologue and a tool
call rendered as text. Non-streaming was clean, which is exactly why this was
invisible until the chat lane started streaming: speed went up and the answer got
worse.

This module normalises both shapes, so the invariant holds on either transport:

    <think>…</think>            -> hidden reasoning (counted, never the reply)
    <tool_call>{json}</tool_call> -> a real tool call
    everything else             -> the answer

Incremental (:class:`TagStream`) because a stream cannot rewind: deltas are held
back by a small look-behind window so a tag split across two chunks is still
recognised, and nothing is emitted before it is known to be answer text.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
import logging
from typing import Any, List, Optional, Tuple

logger = logging.getLogger(__name__)

THINK_OPEN = "<think"
THINK_CLOSE = "</think>"
TOOL_OPEN = "<tool_call"
TOOL_CLOSE = "</tool_call>"

#: How many trailing characters are held back while scanning for a tag. Must be
#: larger than the longest opening tag or a "<thi|nk>" split would leak.
LOOKBEHIND = 12

_TAG_RE = re.compile(r"<(think|tool_call)\b[^>]*>", re.IGNORECASE)

#: DeepSeek's newer DSML tool-call syntax, emitted as plain text by some
#: gateways:
#:
#:   <｜｜DSML｜｜ invoke name="terminal">
#:     <｜｜DSML｜｜ parameter name="command" string="true">pwd</｜｜DSML｜｜ parameter>
#:   </｜｜DSML｜｜ invoke>
#:
#: It carries the model's actual intent (run this command), so it is parsed into
#: a real tool call instead of being shown to the user as markup.
_DSML_INVOKE_RE = re.compile(
    r"<[^<>]*DSML[^<>]*\binvoke\b\s+name=\"([^\"]+)\"[^<>]*>(.*?)</[^<>]*\binvoke\s*>",
    re.IGNORECASE | re.DOTALL)
_DSML_PARAM_RE = re.compile(
    r"<[^<>]*DSML[^<>]*\bparameter\b\s+name=\"([^\"]+)\""
    r"(?:\s+string=\"(true|false)\")?[^<>]*>(.*?)</[^<>]*\bparameter\s*>",
    re.IGNORECASE | re.DOTALL)


def _dsml_call(name: str, body: str) -> dict:
    args: dict = {}
    for match in _DSML_PARAM_RE.finditer(body or ""):
        key, is_string, value = match.group(1), match.group(2), match.group(3)
        if (is_string or "").lower() == "true":
            args[key] = value
            continue
        try:
            args[key] = json.loads(value)
        except (json.JSONDecodeError, ValueError):
            # Not JSON: keep the raw string, which is what a `string="true"`
            # parameter looks like anyway.
            args[key] = value
    return {"name": name.strip(), "arguments": args}


def _extract_dsml(text: str) -> Tuple[str, List[dict]]:
    """``(text without DSML invoke blocks, calls)``."""
    if not text or "dsml" not in text.lower():
        return text, []
    calls: List[dict] = []

    def _replace(match):
        calls.append(_dsml_call(match.group(1), match.group(2)))
        return ""

    stripped = _DSML_INVOKE_RE.sub(_replace, text)
    # The envelope tags around the invoke blocks ("<｜｜DSML｜｜ calls>") are not
    # content either.
    stripped = re.sub(r"</?[^<>]*DSML[^<>]*>", "", stripped)
    return stripped, calls


def has_markup(text: str) -> bool:
    """True when ``text`` carries channel markup that must be normalised."""
    if not text:
        return False
    lowered = text.lower()
    return (THINK_OPEN in lowered or TOOL_OPEN in lowered
            or "dsml" in lowered or "<｜" in lowered)


def _parse_tool_body(body: str) -> Optional[dict]:
    raw = (body or "").strip()
    if not raw:
        return None
    try:
        parsed = json.loads(raw)
    except (json.JSONDecodeError, ValueError):
        logger.warning("tag_markup: a <tool_call> body was not JSON; leaving it "
                       "visible as text (dropping an intended action is worse)")
        return None
    if not isinstance(parsed, dict):
        return None
    name = parsed.get("name") or parsed.get("tool") or ""
    if "arguments" in parsed or "args" in parsed:
        args = parsed.get("arguments", parsed.get("args"))
    elif name:
        # Some gateways flatten the parameters next to "name" instead of
        # nesting them under "arguments":
        #   {"name": "terminal", "command": "dir"}
        # Reading only "arguments" turned that into {} -- an empty terminal
        # call that was then refused with "requires a non-empty 'command'",
        # even though the model had written the command. Take the leftover
        # keys as the arguments; a body with nothing but "name" still yields
        # {} and keeps its original (refused) behaviour.
        args = {k: v for k, v in parsed.items()
                if k not in ("name", "tool", "id", "type")}
    else:
        args = {}
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except (json.JSONDecodeError, ValueError):
            logger.debug("tag_markup: arguments for %r are not JSON strings; "
                         "kept as text", name)
    return {"name": str(name), "arguments": args}


def split_tags(text: str) -> Tuple[str, str, List[dict]]:
    """``(content, reasoning, tool_calls)`` for a complete text.

    A message with no markup comes back unchanged (``text, "", []``), so this is
    safe to run on every provider's output.
    """
    if not has_markup(text):
        return text, "", []
    text, dsml_calls = _extract_dsml(text)
    content_parts: List[str] = []
    reasoning_parts: List[str] = []
    calls: List[dict] = []
    pos = 0
    while pos < len(text):
        match = _TAG_RE.search(text, pos)
        if match is None:
            content_parts.append(text[pos:])
            break
        content_parts.append(text[pos:match.start()])
        kind = match.group(1).lower()
        close = THINK_CLOSE if kind == "think" else TOOL_CLOSE
        end = text.lower().find(close, match.end())
        body = text[match.end(): end if end != -1 else len(text)]
        if kind == "think":
            reasoning_parts.append(body)
        else:
            call = _parse_tool_body(body)
            if call:
                calls.append(call)
            else:
                # Unparseable tool markup is not silently dropped: it stays
                # visible as text, because losing the model's intended action is
                # worse than showing it.
                content_parts.append(body)
        pos = (end + len(close)) if end != -1 else len(text)
    return ("".join(content_parts).strip(), "".join(reasoning_parts),
            dsml_calls + calls)


@dataclass
class TagEvent:
    kind: str      # "text" | "reasoning" | "tool_call"
    # The payload's type follows ``kind``: a str for "text" and "reasoning",
    # a dict for "tool_call". It is declared ``Any`` rather than a union
    # because the two are not distinguished by a tag mypy can narrow on
    # (``kind`` is a plain ``str``), so a union would only push the same
    # cast onto every consumer.
    payload: Any


class TagStream:
    """Incremental tag splitter for a delta stream.

    ``feed(delta)`` returns the events that are now certain; ``flush()`` returns
    whatever is left when the stream ends.
    """

    def __init__(self) -> None:
        self._buffer = ""
        self._mode = "text"

    def feed(self, delta: str) -> List[TagEvent]:
        if not delta:
            return []
        self._buffer += delta
        events: List[TagEvent] = []
        while self._buffer:
            if self._mode == "text":
                match = _TAG_RE.search(self._buffer)
                if match is None:
                    if len(self._buffer) > LOOKBEHIND:
                        cut = len(self._buffer) - LOOKBEHIND
                        events.append(TagEvent("text", self._buffer[:cut]))
                        self._buffer = self._buffer[cut:]
                    break
                if match.start() > 0:
                    events.append(TagEvent("text", self._buffer[:match.start()]))
                self._mode = match.group(1).lower()
                self._buffer = self._buffer[match.end():]
                continue
            close = THINK_CLOSE if self._mode == "think" else TOOL_CLOSE
            at = self._buffer.lower().find(close)
            if at == -1:
                if self._mode == "think" and len(self._buffer) > LOOKBEHIND:
                    # Reasoning is safe to stream out (it only feeds the thinking
                    # line). A tool body is NOT: it is JSON, and half of it is
                    # useless -- so it is held until its closing tag arrives.
                    cut = len(self._buffer) - LOOKBEHIND
                    events.append(TagEvent("reasoning", self._buffer[:cut]))
                    self._buffer = self._buffer[cut:]
                break
            body = self._buffer[:at]
            if self._mode == "think":
                events.append(TagEvent("reasoning", body))
            else:
                call = _parse_tool_body(body)
                if call:
                    events.append(TagEvent("tool_call", call))
                else:
                    events.append(TagEvent("text", body))
            self._buffer = self._buffer[at + len(close):]
            self._mode = "text"
        return events

    def flush(self) -> List[TagEvent]:
        if not self._buffer:
            return []
        rest = self._buffer
        self._buffer = ""
        if self._mode == "think":
            return [TagEvent("reasoning", rest)]
        if self._mode == "tool_call":
            call = _parse_tool_body(rest)
            return [TagEvent("tool_call", call)] if call else [TagEvent("text", rest)]
        return [TagEvent("text", rest)]

    @property
    def saw_markup(self) -> bool:
        return self._mode != "text"
