"""The Feishu background chat turn (``api/routes/feishu._run_chat_in_background``).

This used to be a stub that published a ``user_input`` bus message — a
*notification* topic the forwarder mirrors to the bound group — so the only
thing a Feishu ``/chat`` ever produced was the user's own prompt echoed back,
while no agent turn ran at all. It now runs the same routed turn the Web UI
runs (``_chat_turn_impl``) and pushes the reply. These tests pin that wiring:
turn → push, failure → failure message, no bot → no crash.
"""
from __future__ import annotations

import asyncio

import pytest

import api.routes.feishu as feishu
import api.routes.projects as projects


class _StubBot:
    """Records everything the routes try to send."""

    def __init__(self):
        self.sent: list[str] = []

    async def send(self, text: str, chat_id=None, msg_type: str = "text"):
        self.sent.append(text)
        return {"ok": True}


@pytest.fixture
def bot(monkeypatch):
    stub = _StubBot()
    monkeypatch.setattr(feishu, "_bot", stub)
    return stub


def test_a_successful_turn_pushes_the_reply(bot, monkeypatch):
    async def turn(project_id, request):
        assert project_id == "p1"
        assert request.message == "hello"
        return {"project_id": project_id, "reply": "  the answer  ",
                "mode": "chat"}

    monkeypatch.setattr(projects, "_chat_turn_impl", turn)
    asyncio.run(feishu._run_chat_in_background("p1", "hello"))
    assert bot.sent == ["[Kairos] the answer"]


def test_an_empty_reply_is_still_pushed(bot, monkeypatch):
    async def turn(project_id, request):
        return {"project_id": project_id, "reply": "   "}

    monkeypatch.setattr(projects, "_chat_turn_impl", turn)
    asyncio.run(feishu._run_chat_in_background("p1", "hello"))
    assert bot.sent == ["[Kairos] (no reply)"]


def test_a_failed_turn_pushes_the_failure_instead_of_losing_it(bot, monkeypatch):
    async def turn(project_id, request):
        raise RuntimeError("model down")

    monkeypatch.setattr(projects, "_chat_turn_impl", turn)
    asyncio.run(feishu._run_chat_in_background("p1", "hello"))
    # Only the exception *type* is pushed to an external channel: the message
    # may contain local paths, provider URLs or credentials (P1-7).
    assert bot.sent == ["[Kairos] chat failed: RuntimeError"]
    assert "model down" not in bot.sent[0]


def test_a_missing_bot_degrades_to_a_log(bot, monkeypatch, caplog):
    """A turn that finishes with the bot never wired must not raise."""
    async def turn(project_id, request):
        return {"reply": "hello"}

    monkeypatch.setattr(projects, "_chat_turn_impl", turn)
    monkeypatch.setattr(feishu, "_bot", None)
    with caplog.at_level("INFO"):
        asyncio.run(feishu._run_chat_in_background("p1", "hello"))
    assert any("push skipped" in r.message for r in caplog.records)


def test_a_failing_push_does_not_propagate(bot, monkeypatch):
    """A push error must be logged, not thrown into the background task."""

    async def broken_send(text, chat_id=None, msg_type: str = "text"):
        raise RuntimeError("feishu api down")

    async def turn(project_id, request):
        return {"reply": "hello"}

    bot.send = broken_send  # type: ignore[method-assign]
    monkeypatch.setattr(projects, "_chat_turn_impl", turn)
    asyncio.run(feishu._run_chat_in_background("p1", "hello"))  # must not raise
