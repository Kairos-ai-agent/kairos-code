"""Regression tests for the 2026-12-06 general-agent review fixes."""
from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

from fastapi.testclient import TestClient

import api.deps as api_deps
from api.app import app
from api.routes import projects as projects_routes
from kairos.core.message_bus import MessageBus
from kairos.core.persistence import Persistence
from kairos.intent import parse_intent
from kairos.llm.base import LLMResponse, ToolCall
import kairos.skeleton.general_tools as gt
import kairos.skeleton.service as svc
from kairos.skeleton.general_tools import general_tools, run_general_tool_loop


def _run(coro):
    return asyncio.run(coro)


class _SeqClient:
    def __init__(self, *responses):
        self._responses = list(responses)
        self.requests: list = []

    async def complete(self, messages, tools=None):
        self.requests.append((list(messages), tools))
        i = len(self.requests)
        if tools is None:
            return LLMResponse(content="WRAPUP", model="fake")
        if i <= len(self._responses):
            return self._responses[i - 1]
        return LLMResponse(content="DONE", model="fake")


def test_re_editing_same_file_counts_as_productive_progress(
        tmp_path: Path, monkeypatch):
    """Segment 2 re-editing the same file must draw from productive continuations."""
    target = tmp_path / "report.md"
    target.write_text("v0", encoding="utf-8")
    monkeypatch.setattr(gt, "GENERAL_CHAT_CONTINUATIONS", 0)
    monkeypatch.setattr(gt, "GENERAL_CHAT_PRODUCTIVE_CONTINUATIONS", 2)
    monkeypatch.setattr(gt, "GENERAL_CHAT_TOTAL_BUDGET_S", 0)

    c1 = ToolCall(id="w1", name="file_write",
                  arguments={"path": "report.md", "content": "v1"})
    c2 = ToolCall(id="w2", name="file_write",
                  arguments={"path": "report.md", "content": "v2"})
    client = _SeqClient(
        LLMResponse(content="", model="fake", tool_calls=[c1]),
        LLMResponse(content="", model="fake", tool_calls=[c2]),
        LLMResponse(content="已更新完成", model="fake"),
    )
    text = _run(run_general_tool_loop(
        client=client, tools=general_tools(tmp_path),
        system_prompt="s", message="更新 report.md", max_turns=1))

    assert target.read_text(encoding="utf-8") == "v2"
    assert text == "已更新完成"
    assert len(client.requests) == 3


def test_answer_intent_with_markdown_fence_is_not_falsely_nudged(tmp_path: Path):
    """A pure Q&A reply containing ``` must not trigger the unexecuted-draft nudge."""
    (tmp_path / "a.txt").write_text("hi", encoding="utf-8")
    intent = parse_intent("这个格式是什么意思？")
    assert intent.act == "answer"

    client = _SeqClient(
        LLMResponse(content="示例结构如下：\n\n```text\nalpha -> beta\n```", model="fake"),
    )
    text = _run(run_general_tool_loop(
        client=client, tools=general_tools(tmp_path),
        system_prompt="s", message="这个格式是什么意思？", intent=intent))

    assert "alpha -> beta" in text
    assert len(client.requests) == 1


def test_tool_chat_prompt_enforces_antigravity_no_code_style(tmp_path: Path):
    """General lane prompt carries Antigravity non-code guidance while keeping invariants."""
    ws = tmp_path / "ws"
    ws.mkdir()
    captured: list = []

    class _Cap:
        async def complete(self, messages, tools=None):
            captured.append(list(messages))
            return LLMResponse(content="已完成检查，结论如下。", model="fake")

    reply = _run(svc.run_chat_reply(
        kind="repo", root=ws, message="你好", tool_client=_Cap()))
    assert reply == "已完成检查，结论如下。"
    sys_prompt = captured[0][0].content
    assert sys_prompt.startswith("You are answering the user's message conversationally")
    assert "ANTIGRAVITY STYLE" in sys_prompt
    assert "NEVER paste raw source code blocks" in sys_prompt
    assert "Kairos Code" in sys_prompt


def test_general_lane_bus_message_persists_outcome(tmp_path: Path, monkeypatch):
    """agent.chat metadata persisted on the bus must include outcome for refresh gating."""
    ws = tmp_path / "ws"
    ws.mkdir()
    db = Persistence(tmp_path / "kairos.db")
    proj = SimpleNamespace(
        id="p-out", work_dir=str(ws), workspace=ws,
        loop_task=None, loop_session=None, coder=None, metadata={},
    )
    bus = MessageBus()
    published: list = []
    bus.add_listener(lambda m: published.append(m))

    class _Orch:
        _db = db
        message_bus = bus

        def get_project(self, pid):
            return proj if pid == "p-out" else None

    monkeypatch.setattr(projects_routes, "_orch", lambda: _Orch())
    monkeypatch.setattr(api_deps, "orchestrator", _Orch())

    async def _empty_reply(**kwargs):
        return ""

    monkeypatch.setattr(svc, "run_chat_reply", _empty_reply)

    client = TestClient(app)
    r = client.post("/api/projects/p-out/chat", json={"message": "你好"})
    assert r.status_code == 200
    body = r.json()
    assert body["outcome"] == "empty_reply"
    chat_msgs = [m for m in published if m.topic == "agent.chat"]
    assert chat_msgs and chat_msgs[-1].metadata.get("outcome") == "empty_reply"
