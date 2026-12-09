"""R42 — a chat turn must never leave the browser on "thinking" forever.

The reported failure was NOT a loop: the browser's POST timed out while
uvicorn kept the handler alive. That orphaned handler published one late
``tool.result`` (which re-lit the "thinking" row), then went silent for 35
minutes with no terminal event. Four guards now cover it:

* R1 (frontend) POST failure -> ``/chat/abort`` + orphan-event suppression;
* R2 (frontend) an idle ``liveStatus`` retires itself;
* R3 (backend) a whole-turn deadline, a terminal ``task.error`` and a
  disconnect watcher;
* R4 (backend) one wall-clock budget for ``chat()`` covering tool rounds,
  terminal timeouts and continuation segments.

This file pins the backend half (R3/R4); the frontend half lives in
``web/src/test/chatTurnGuard.test.tsx``.
"""
from __future__ import annotations

import asyncio

import pytest
from fastapi import HTTPException

# These turn-guard symbols (_run_chat_turn, _chat_turn_deadline_s, the abort
# registry, the disconnect watcher) live in projects_chat.py after the router
# split. The projects.py shim only re-exports them, so patching the shim's
# copies would not affect the running handler. Import the real module.
import api.routes.projects_chat as projects
import kairos.agents.base as agent_base
from kairos.agents.base import KairosAgent
from kairos.core.message_bus import MessageBus
from kairos.llm.base import LLMConfig, LLMResponse, ToolCall
from kairos.tools.base import ToolResult


# ---------------------------------------------------------------------------
# 1) configurable ceilings
# ---------------------------------------------------------------------------


def test_chat_turn_deadline_defaults_env_and_disable(monkeypatch):
    monkeypatch.delenv("KAIROS_CHAT_TURN_DEADLINE_S", raising=False)
    assert projects._chat_turn_deadline_s() == 300.0
    monkeypatch.setenv("KAIROS_CHAT_TURN_DEADLINE_S", "12.5")
    assert projects._chat_turn_deadline_s() == 12.5
    monkeypatch.setenv("KAIROS_CHAT_TURN_DEADLINE_S", "0")
    assert projects._chat_turn_deadline_s() is None       # explicitly unlimited
    monkeypatch.setenv("KAIROS_CHAT_TURN_DEADLINE_S", "not-a-number")
    assert projects._chat_turn_deadline_s() == 300.0      # never hang on bad input


def test_chat_total_budget_defaults_env_and_disable(monkeypatch):
    monkeypatch.delenv("KAIROS_CHAT_TOTAL_BUDGET_S", raising=False)
    assert agent_base._chat_total_budget_s() == 240.0
    monkeypatch.setenv("KAIROS_CHAT_TOTAL_BUDGET_S", "5")
    assert agent_base._chat_total_budget_s() == 5.0
    monkeypatch.setenv("KAIROS_CHAT_TOTAL_BUDGET_S", "0")
    assert agent_base._chat_total_budget_s() == 0.0       # 0 = unlimited
    monkeypatch.setenv("KAIROS_CHAT_TOTAL_BUDGET_S", "junk")
    assert agent_base._chat_total_budget_s() == 240.0


# ---------------------------------------------------------------------------
# 2) whole-turn deadline (R3)
# ---------------------------------------------------------------------------


def test_deadline_publishes_terminal_event_and_504(monkeypatch):
    """A stuck turn ends with 504 AND a terminal event the UI can clear on."""
    monkeypatch.setattr(projects, "_chat_turn_deadline_s", lambda: 0.05)
    published = []

    async def fake_timeout_event(pid, seconds):
        published.append((pid, seconds))

    monkeypatch.setattr(projects, "_publish_chat_turn_timeout",
                        fake_timeout_event)

    async def stuck():
        await asyncio.sleep(5)
        return {"reply": "too late"}

    async def run():
        with pytest.raises(HTTPException) as exc:
            await projects._run_chat_turn("p-deadline", stuck())
        assert exc.value.status_code == 504
        assert "timed out" in exc.value.detail

    asyncio.run(run())
    assert published == [("p-deadline", 0.05)]
    # The registry must never keep a finished turn alive (abort would then
    # cancel an unrelated later turn).
    assert "p-deadline" not in projects._CHAT_TURN_TASKS


def test_successful_turn_releases_the_registry(monkeypatch):
    monkeypatch.setattr(projects, "_chat_turn_deadline_s", lambda: 5.0)

    async def quick():
        return {"reply": "ok"}

    result = asyncio.run(projects._run_chat_turn("p-ok", quick()))
    assert result == {"reply": "ok"}
    assert "p-ok" not in projects._CHAT_TURN_TASKS


def test_a_stale_turn_does_not_unregister_a_newer_one(monkeypatch):
    """Two turns in one project must not fight over the abort registry."""
    monkeypatch.setattr(projects, "_chat_turn_deadline_s", lambda: 5.0)
    started = asyncio.Event()
    release = asyncio.Event()

    async def slow():
        started.set()
        await release.wait()
        return {"reply": "old"}

    async def run():
        old = asyncio.create_task(projects._run_chat_turn("p-race", slow()))
        await started.wait()
        assert old in projects._CHAT_TURN_TASKS["p-race"]
        newer = object()  # a concurrent second turn for the same project
        projects._CHAT_TURN_TASKS["p-race"].add(newer)
        release.set()
        await old
        # The finished turn removed only itself; the concurrent one is still
        # registered and still abortable.
        assert old not in projects._CHAT_TURN_TASKS["p-race"]
        assert newer in projects._CHAT_TURN_TASKS["p-race"]
        projects._CHAT_TURN_TASKS.clear()

    asyncio.run(run())


def test_abort_cancels_every_concurrent_turn(monkeypatch):
    """Stop must cancel ALL in-flight turns, not just the newest one.

    Regression: the registry held a single task per project, so a second
    turn overwrote the first and ``/chat/abort`` cancelled only the newest
    while the older turn kept running (and kept writing files).
    """
    monkeypatch.setattr(projects, "_chat_turn_deadline_s", lambda: 30.0)
    a_started = asyncio.Event()
    b_started = asyncio.Event()

    async def slow_a():
        a_started.set()
        await asyncio.sleep(30)
        return {"reply": "a"}

    async def slow_b():
        b_started.set()
        await asyncio.sleep(30)
        return {"reply": "b"}

    async def run():
        first = asyncio.create_task(projects._run_chat_turn("p-multi", slow_a()))
        await a_started.wait()
        second = asyncio.create_task(
            projects._run_chat_turn("p-multi", slow_b()))
        await b_started.wait()
        assert projects._CHAT_TURN_TASKS["p-multi"] == {first, second}

        for task in projects._CHAT_TURN_TASKS["p-multi"]:
            task.cancel()
        outcomes = []
        for task in (first, second):
            try:
                await task
                outcomes.append("completed")
            except HTTPException as exc:
                outcomes.append(exc.status_code)
        assert outcomes == [499, 499]

    asyncio.run(run())
    assert "p-multi" not in projects._CHAT_TURN_TASKS


def test_abort_cancels_the_turn_as_499(monkeypatch):
    """``/chat/abort`` cancels the registered task and reports a clean 499."""
    monkeypatch.setattr(projects, "_chat_turn_deadline_s", lambda: 30.0)

    async def stuck():
        await asyncio.sleep(30)
        return {"reply": "never"}

    async def run():
        task = asyncio.create_task(
            projects._run_chat_turn("p-abort", stuck()))
        await asyncio.sleep(0.02)
        assert task in projects._CHAT_TURN_TASKS["p-abort"]
        task.cancel()
        with pytest.raises(HTTPException) as exc:
            await task
        assert exc.value.status_code == 499

    asyncio.run(run())
    assert "p-abort" not in projects._CHAT_TURN_TASKS


# ---------------------------------------------------------------------------
# 3) disconnect watcher (R3) — needs two confirmations
# ---------------------------------------------------------------------------


class _ScriptedRequest:
    """``is_disconnected()`` answers from a script; exhaustion ends the loop."""

    def __init__(self, answers):
        self._answers = iter(answers)
        self.reads = 0

    async def is_disconnected(self):
        self.reads += 1
        try:
            return next(self._answers)
        except StopIteration:
            raise RuntimeError("script exhausted")


def _install_fast_sleep(monkeypatch):
    real_sleep = asyncio.sleep

    async def fast_sleep(_seconds):
        await real_sleep(0)

    monkeypatch.setattr(projects.asyncio, "sleep", fast_sleep)
    return real_sleep


def test_one_disconnect_reading_does_not_cancel(monkeypatch):
    """A single positive read can be a false positive after body consumption."""
    real_sleep = _install_fast_sleep(monkeypatch)
    req = _ScriptedRequest([True])

    async def run():
        holder = asyncio.create_task(asyncio.Event().wait())
        await projects._cancel_on_disconnect(holder, req)
        await real_sleep(0)
        return holder.cancelled()

    assert asyncio.run(run()) is False
    assert req.reads == 2


def test_two_disconnect_readings_cancel_the_turn(monkeypatch):
    real_sleep = _install_fast_sleep(monkeypatch)
    req = _ScriptedRequest([True, False, True, True])

    async def run():
        holder = asyncio.create_task(asyncio.Event().wait())
        await projects._cancel_on_disconnect(holder, req)
        await real_sleep(0)
        return holder.cancelled()

    assert asyncio.run(run()) is True
    # A lone reading in the middle resets the streak, hence four reads.
    assert req.reads == 4


# ---------------------------------------------------------------------------
# 4) chat() total budget (R4)
# ---------------------------------------------------------------------------


class _FakeTool:
    def __init__(self, name):
        self.name = name

    def to_schema(self):
        return {"name": self.name, "description": "",
                "parameters": {"type": "object", "properties": {}}}


class _SlowToolLLM:
    """Never converges: every reply asks for a tool and burns 120ms."""

    def __init__(self):
        self.calls = 0

    async def complete(self, messages, tools=None, **kw):
        self.calls += 1
        await asyncio.sleep(0.12)
        return LLMResponse(
            content="", model="stub", finish_reason="tool_calls", usage={},
            tool_calls=[ToolCall(id="c1", name="file_read",
                                arguments={"path": "a.py"})],
        )

    async def close(self):
        pass


class _RecordingBus:
    def __init__(self):
        self.messages = []

    async def publish(self, message):
        self.messages.append(message)


def _budget_agent(llm, bus):
    cfg = LLMConfig(provider="openai", model="stub-model", api_key="sk-test",
                    base_url="https://example.invalid/v1")
    agent = KairosAgent(
        agent_id="p1.coder", name="Coder", role="coder",
        system_prompt="ROLE PROMPT", llm_config=cfg, message_bus=MessageBus(),
        tools=[_FakeTool("file_read")],
    )
    agent._llm = llm
    agent.message_bus = bus

    async def dispatch(tc):
        return ToolResult(success=True, output="ok")

    agent._dispatch_tool = dispatch
    return agent


def test_chat_budget_exceeded_publishes_terminal_reply(monkeypatch):
    """When the clock runs out, stop tools and answer — never go silent."""
    # chat() now lives in AgentChatMixin; it reads its own module-level
    # _chat_total_budget_s binding (imported from base), so patch both.
    from kairos.agents.agent_parts import chat as chat_mixin
    monkeypatch.setattr(agent_base, "_chat_total_budget_s", lambda: 0.05)
    monkeypatch.setattr(chat_mixin, "_chat_total_budget_s", lambda: 0.05)
    llm = _SlowToolLLM()
    bus = _RecordingBus()
    agent = _budget_agent(llm, bus)

    reply = asyncio.run(agent.chat("动手"))

    assert "总时间预算" in reply
    # The 120ms tool/LLM round spent the 50ms budget; no wrap-up LLM call.
    assert llm.calls <= 2
    terminal = [m for m in bus.messages if m.topic == "agent.chat"]
    assert terminal, "a budget stop must publish a terminal agent.chat event"
    assert terminal[-1].metadata.get("reason") == "chat_total_budget"


def test_chat_budget_disabled_keeps_normal_reply(monkeypatch):
    """0 disables the ceiling: an ordinary answer is unchanged."""
    monkeypatch.setattr(agent_base, "_chat_total_budget_s", lambda: 0.0)

    class _AnswerLLM(_SlowToolLLM):
        async def complete(self, messages, tools=None, **kw):
            self.calls += 1
            return LLMResponse(content="答案是 42", model="stub",
                               finish_reason="stop", usage={})

    llm = _AnswerLLM()
    bus = _RecordingBus()
    agent = _budget_agent(llm, bus)

    reply = asyncio.run(agent.chat("你好"))

    assert reply == "答案是 42"
    assert llm.calls == 1
    assert any(m.topic == "agent.chat" and m.content == "答案是 42"
               for m in bus.messages)
