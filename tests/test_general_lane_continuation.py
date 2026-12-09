"""The general lane is the DEFAULT web chat route.

A task that needs more than one budget segment used to stop halfway and hand
the user a "工具预算已用尽" note. These tests pin the bounded continuation that
replaced it, plus the two silent-failure shapes reported alongside it.
"""
from __future__ import annotations

import asyncio
from pathlib import Path

import kairos.skeleton.general_tools as gt
import kairos.skeleton.service as svc
from kairos.llm.base import LLMResponse, ToolCall
from kairos.skeleton.general_tools import general_tools, run_general_tool_loop


def _run(coro):
    return asyncio.run(coro)


def _write(path: str, body: str = "正文\n") -> ToolCall:
    return ToolCall(id="c-" + path, name="file_write",
                    arguments={"path": path, "content": body})


class _Seq:
    """Replay responses; a tool-less call is the wrap-up and is marked."""

    def __init__(self, *responses):
        self._responses = list(responses)
        self.requests: list = []

    async def complete(self, messages, tools=None):
        self.requests.append(tools)
        i = len(self.requests)
        if tools is None:
            return LLMResponse(content="WRAPUP", model="fake")
        if i <= len(self._responses):
            return self._responses[i - 1]
        return LLMResponse(content="DONE", model="fake")


def _endless(box: list):
    class _Client:
        async def complete(self, messages, tools=None):
            box.append(tools)
            if tools is None:
                return LLMResponse(content="WRAPUP", model="fake")
            return LLMResponse(
                content="", model="fake",
                tool_calls=[ToolCall(id="r", name="file_read",
                                     arguments={"path": "a.txt"})])
    return _Client()


def test_multi_step_work_survives_a_single_budget(tmp_path: Path):
    """read -> write -> write -> answer must finish on the same context."""
    (tmp_path / "a.txt").write_text("alpha", encoding="utf-8")
    client = _Seq(
        LLMResponse(content="", model="fake",
                    tool_calls=[ToolCall(id="r", name="file_read",
                                         arguments={"path": "a.txt"})]),
        LLMResponse(content="", model="fake", tool_calls=[_write("one.md")]),
        LLMResponse(content="", model="fake", tool_calls=[_write("two.md")]),
        LLMResponse(content="两份文件都写好了", model="fake"),
    )
    text = _run(run_general_tool_loop(
        client=client, tools=general_tools(tmp_path),
        system_prompt="s", message="写两份文件", max_turns=2))

    assert (tmp_path / "one.md").exists()
    assert (tmp_path / "two.md").exists()
    assert text == "两份文件都写好了"
    # Four tool rounds needed, two per budget: a continuation MUST have
    # happened, and the model converged on its own (no wrap-up call).
    assert len(client.requests) == 4
    assert all(tools is not None for tools in client.requests)


def test_extensions_are_bounded_even_for_an_endless_model(
        tmp_path: Path, monkeypatch):
    """A model that never converges still terminates after the cap."""
    (tmp_path / "a.txt").write_text("alpha", encoding="utf-8")
    monkeypatch.setattr(gt, "GENERAL_CHAT_CONTINUATIONS", 1)
    monkeypatch.setattr(gt, "GENERAL_CHAT_PRODUCTIVE_CONTINUATIONS", 0)
    monkeypatch.setattr(gt, "GENERAL_CHAT_TOTAL_BUDGET_S", 0)
    calls: list = []
    text = _run(run_general_tool_loop(
        client=_endless(calls), tools=general_tools(tmp_path),
        system_prompt="s", message="m", max_turns=2))

    # base(2) + one ordinary extension(2) = 4 tool calls, then one wrap-up.
    assert len(calls) == 5
    assert calls[-1] is None
    assert text == "WRAPUP"


def test_wall_clock_ceiling_stops_the_loop(tmp_path: Path, monkeypatch):
    """The outer clock bounds all continuations together, not per call."""
    (tmp_path / "a.txt").write_text("alpha", encoding="utf-8")
    monkeypatch.setattr(gt, "GENERAL_CHAT_TOTAL_BUDGET_S", 0.001)
    calls: list = []
    _run(run_general_tool_loop(
        client=_endless(calls), tools=general_tools(tmp_path),
        system_prompt="s", message="m", max_turns=2))

    # Two tool rounds fit before the clock fires; the closing turn is still
    # spent so the user gets a real answer instead of a silent cut.
    assert len(calls) <= 3
    assert calls[-1] is None


def test_bare_execution_request_is_not_blocked_by_ambiguous_parse(
        tmp_path: Path):
    """「给我写一份md文档」 must execute, not return a clarifying question.

    A bare ``parse_intent`` without entrance context marks this message
    ambiguous. Doing that parse in ``run_chat_reply`` was tried and reverted:
    it made the agent ask a question instead of doing the work. The fallback
    belongs only in the tool loop's execution gate.
    """
    ws = tmp_path / "ws"
    ws.mkdir()
    client = _Seq(
        LLMResponse(content="好的，我来写。", model="fake"),
        LLMResponse(content="", model="fake",
                    tool_calls=[_write("out.md")]),
        LLMResponse(content="写好了", model="fake"),
    )
    arts: list = []
    reply = _run(svc.run_chat_reply(
        kind="repo", root=ws, message="给我写一份md文档",
        tool_client=client, artifacts_out=arts))

    assert (ws / "out.md").exists()
    assert [a["path"] for a in arts] == ["out.md"]
    assert reply == "写好了"
    # The first prose-only answer was held to the work, with no frame passed.
    assert client.requests[1] is not None


def test_a_silent_model_produces_a_visible_turn(tmp_path: Path):
    """Repeated empty answers must not look like the agent ignored the user."""
    class _Stuck:
        def __init__(self):
            self.n = 0

        async def complete(self, messages, tools=None):
            self.n += 1
            if tools is None:
                return LLMResponse(content="WRAPUP", model="fake")
            return LLMResponse(content="", model="fake",
                               reply_from_reasoning=True)

    stuck = _Stuck()
    text = _run(run_general_tool_loop(
        client=stuck, tools=general_tools(tmp_path),
        system_prompt="s", message="给我文件"))

    assert "没有拿到可见结果" in text
    assert stuck.n == 1 + gt.GENERAL_CHAT_EMPTY_RECOVERIES
