"""Streaming is only worth it when the stream carries the ANSWER.

Measured on the configured endpoint: the non-streaming call answers with clean
text, while the *streamed* call of the same model emits its channel/tool syntax
as literal text —

    <｜｜DSML｜｜ invoke name="terminal">…</｜｜DSML｜｜ invoke>

— so enabling streaming for speed silently turned "好的，我来读一下" into a screen
full of markup. Speed is not an improvement if the answer gets worse.

This guard holds the first few hundred characters back until it is clear which
kind of stream this is. Markup -> the stream is abandoned *before* anything was
shown, the turn falls back to the (clean) non-streaming call, and the model is
remembered as stream-unsafe so later turns do not pay the failed attempt again.
Clean text -> the held characters are released and the stream behaves normally,
with a lag of at most ``GUARD_CHARS`` characters.
"""
from __future__ import annotations

import logging
import threading

logger = logging.getLogger(__name__)

#: How much of the start of a stream is inspected before trusting it. Long
#: enough to contain a channel tag or a tool-call opener, short enough that the
#: first visible token is not delayed perceptibly.
GUARD_CHARS = 240

#: Markers that mean "this stream is carrying syntax, not prose".
_MARKUP_MARKERS = ("<think", "</think", "<tool_call", "</tool_call", "dsml", "<｜", "｜｜")

_unsafe: dict = {}
_lock = threading.Lock()


class StreamMarkupAbort(RuntimeError):
    """The stream is emitting markup instead of answer text; use ``complete()``."""

    def __init__(self, key: str, evidence: str):
        self.key = key
        self.evidence = evidence
        super().__init__(
            f"streamed output carries channel markup ({evidence!r}); falling back "
            "to a non-streaming call for this model")


def looks_like_markup(text: str) -> bool:
    lowered = (text or "").lower()
    return any(marker in lowered for marker in _MARKUP_MARKERS)


def mark_stream_unsafe(key: str, reason: str = "") -> None:
    """Remember that ``key`` (a model name) must not be streamed in this process."""
    if not key:
        return
    with _lock:
        if key not in _unsafe:
            _unsafe[key] = reason or "markup in streamed output"
            logger.warning(
                "model %r streams channel markup instead of plain text (%s); the "
                "chat lane will use a non-streaming call for it (set "
                "KAIROS_CHAT_STREAM=0 to silence, or pick a model that streams "
                "text)", key, _unsafe[key])


def stream_unsafe(key: str) -> bool:
    with _lock:
        return bool(key) and key in _unsafe


def reset() -> None:
    """Forget what was learned (tests, or after the model is reconfigured)."""
    with _lock:
        _unsafe.clear()


def stream_allowed(model: str) -> bool:
    """Whether the chat lane should stream for ``model`` in this process.

    ``KAIROS_CHAT_STREAM=0`` is an absolute no; a model already seen emitting
    markup is a no; a reasoning model is a no (its first tokens are hidden
    thinking, so streaming buys the user nothing and risks markup).
    """
    import os

    env = (os.environ.get("KAIROS_CHAT_STREAM") or "").strip().lower()
    if env in ("0", "false", "no", "off"):
        return False
    if env in ("1", "true", "yes", "on"):
        return not stream_unsafe(model)
    if stream_unsafe(model):
        return False
    try:
        from kairos.llm.model_policy import is_reasoning_model

        if is_reasoning_model(model):
            return False
    except Exception:  # noqa: BLE001 - policy is optional
        logger.debug("stream_allowed: policy unavailable", exc_info=True)
    return True


class OpeningGuard:
    """Buffer the start of a stream; release it once it looks like prose."""

    def __init__(self, key: str = "", limit: int = GUARD_CHARS):
        self.key = key
        self.limit = max(32, int(limit))
        self._held = ""
        self._decided = False

    def feed(self, text: str) -> str:
        """Return the text that is now safe to show (``""`` while still unsure)."""
        if self._decided or not text:
            return text if self._decided else self._hold(text)
        return self._hold(text)

    def _hold(self, text: str) -> str:
        self._held += text
        if looks_like_markup(self._held):
            evidence = next((m for m in _MARKUP_MARKERS
                             if m in self._held.lower()), "markup")
            mark_stream_unsafe(self.key, evidence)
            raise StreamMarkupAbort(self.key, evidence)
        if len(self._held) >= self.limit:
            self._decided = True
            released, self._held = self._held, ""
            return released
        return ""

    def flush(self) -> str:
        """Whatever is still held when the stream ends."""
        released, self._held = self._held, ""
        self._decided = True
        return released
