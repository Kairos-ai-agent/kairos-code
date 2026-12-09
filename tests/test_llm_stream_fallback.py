"""Streaming must never make the answer worse — and must degrade cleanly.

Measured on the configured endpoint: ``complete()`` answered with clean text,
while ``stream()`` of the same model emitted its channel/tool syntax as literal
text. Turning streaming on for speed therefore *degraded* the reply, so the chat
lane now:

* holds the start of a stream until it is known to be prose
  (``kairos/llm/stream_guard.py``), and abandons a markup stream BEFORE showing
  anything;
* falls back to the non-streaming call in that case, and remembers the model, so
  later turns do not pay the failed attempt again;
* normalises the two markup shapes the providers do emit
  (``<think>`` / ``<tool_call>`` and DeepSeek's DSML invoke syntax) so a tool the
  model asked for is executed instead of being printed at the user.
"""
from __future__ import annotations

import asyncio

import pytest

from kairos.agents.roles.coder import Coder
from kairos.core.message_bus import MessageBus
from kairos.llm.base import LLMConfig, LLMResponse
from kairos.llm.stream_guard import (
    OpeningGuard,
    StreamMarkupAbort,
    reset,
    stream_allowed,
    stream_unsafe,
)
from kairos.llm.streaming import consume_stream
from kairos.llm.tag_markup import split_tags

DSML = (
    '<｜｜DSML｜｜ calls>\n'
    '<｜｜DSML｜｜ invoke name="terminal">\n'
    '<｜｜DSML｜｜ parameter name="command" string="true">pwd</｜｜DSML｜｜ parameter>\n'
    '</｜｜DSML｜｜ invoke>\n'
    '</｜｜DSML｜｜ calls>'
)


@pytest.fixture(autouse=True)
def _clean_learned_state():
    reset()
    yield
    reset()


# --- the guard --------------------------------------------------------------

def test_guard_releases_plain_prose():
    guard = OpeningGuard(key="m", limit=32)
    assert guard.feed("你好，") == ""
    released = guard.feed("我可以帮你做这些事。" * 3)
    assert released.startswith("你好，")
    assert guard.flush() == ""


def test_guard_aborts_on_markup_before_showing_it():
    guard = OpeningGuard(key="deepseek-flash", limit=64)
    with pytest.raises(StreamMarkupAbort):
        guard.feed("我先看看。\n" + DSML[:40])
    assert stream_unsafe("deepseek-flash"), (
        "the model must be remembered, or every turn pays the failed stream")


def test_allowed_streaming_respects_what_was_learned(monkeypatch):
    monkeypatch.delenv("KAIROS_CHAT_STREAM", raising=False)
    assert stream_allowed("some-chat-model") is True
    reset()
    guard = OpeningGuard(key="some-chat-model", limit=8)
    with pytest.raises(StreamMarkupAbort):
        guard.feed(DSML)
    assert stream_allowed("some-chat-model") is False
    monkeypatch.setenv("KAIROS_CHAT_STREAM", "1")
    assert stream_allowed("some-chat-model") is False, "env cannot force a known-bad stream"


# --- markup normalisation ---------------------------------------------------

def test_split_tags_moves_thinking_out_of_the_answer():
    content, reasoning, calls = split_tags("<think>用户想让我读文件</think>好的，我来读。")
    assert content == "好的，我来读。"
    assert "读文件" in reasoning
    assert calls == []


def test_split_tags_parses_a_tagged_tool_call():
    content, _reasoning, calls = split_tags(
        '马上做。<tool_call>{"name": "terminal", '
        '"arguments": {"command": "ls"}}</tool_call>')
    assert content == "马上做。"
    assert calls == [{"name": "terminal", "arguments": {"command": "ls"}}]


def test_split_tags_parses_dsml_and_leaves_no_markup():
    content, _reasoning, calls = split_tags("先看一下。\n" + DSML)
    assert "DSML" not in content and "<｜" not in content
    assert calls == [{"name": "terminal", "arguments": {"command": "pwd"}}]


def test_plain_text_is_untouched():
    assert split_tags("普通回答") == ("普通回答", "", [])


# --- consume_stream ---------------------------------------------------------

def test_consume_stream_refuses_a_markup_stream():
    """A markup stream is abandoned, so the caller can use the clean path.

    The DSML is parsed where it is *safe* to parse it (a complete response, see
    ``test_split_tags_parses_dsml_and_leaves_no_markup``); a stream cannot be
    parsed reliably, and showing half a tool call to the user is worse than one
    extra non-streaming request.
    """
    async def chunks():
        yield "先回答："
        yield DSML
        yield '{"type": "stream_meta", "finish_reason": "stop", "usage": {}}'

    async def go():
        return await consume_stream(chunks(), model="m")

    with pytest.raises(StreamMarkupAbort):
        asyncio.run(go())


# --- the agentic fallback ---------------------------------------------------

class _MarkupProvider:
    """Streams markup (like the configured endpoint); completes with clean text."""

    def __init__(self):
        self.config = LLMConfig(provider="openai", model="markup-model",
                                api_key="k", base_url="https://api.example.com/v1")
        self.stream_calls = 0
        self.complete_calls = 0

    async def complete(self, messages, tools=None, temperature=None,
                       max_tokens=None):
        self.complete_calls += 1
        return LLMResponse(content="好的，这是回答。", model="markup-model")

    async def stream(self, messages, tools=None, temperature=None,
                     max_tokens=None):
        self.stream_calls += 1
        yield "我先看看。\n" + DSML
        yield '{"type": "stream_meta", "finish_reason": "stop", "usage": {}}'

    async def close(self):
        return None


def test_chat_falls_back_to_complete_and_keeps_the_answer_clean():
    provider = _MarkupProvider()
    agent = Coder("test.coder", provider.config, MessageBus(), tools=[])
    agent._llm = provider

    reply = asyncio.run(agent.chat("你好"))
    assert reply == "好的，这是回答。"
    assert provider.stream_calls == 1 and provider.complete_calls == 1


def test_second_turn_does_not_retry_the_failed_stream():
    provider = _MarkupProvider()
    agent = Coder("test.coder", provider.config, MessageBus(), tools=[])
    agent._llm = provider

    async def twice():
        await agent.chat("你好")
        await agent.chat("再说一次")

    asyncio.run(twice())
    assert provider.stream_calls == 1, (
        "the model is known to stream markup: the second turn must not pay for "
        "another abandoned stream")
    assert provider.complete_calls == 2
