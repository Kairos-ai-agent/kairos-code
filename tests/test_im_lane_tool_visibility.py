"""The IM / WeChat lane must *show its work*: ``tool.call`` / ``tool.result``.

Why this file exists
--------------------
A WeChat project's ``messages`` rows, measured on the running product, held
**0** ``tool.call`` and **0** ``tool.result`` rows while the desktop loop's
projects held 250/250 and 175/175 -- even though the WeChat turn had really
written its deliverable (``erp-market-report.xlsx``; ``a8476c51`` read
``D:/sg_erp/...`` with ``file_read`` and ran a command with ``terminal``).
The work happened and told nobody, so "微信车道的工具能不能用" was
unanswerable from the store and a working agent looked like a model that only
talks. Two paths were literally silent:

* ``kairos/skeleton/general_tools.py:run_general_tool_loop`` -- the lane every
  non-coding IM message lands on. It executed each tool and appended the
  result to the model transcript, and published **nothing** (it had no bus).
* ``kairos/agents/base.py:_chat_impl`` -- the Coder's *chat* path (the IM
  dispatch's other exit). Its comment said "Execute tools silently in chat
  mode" and that was literal; the *task* loop (``run``) published both topics.

Both now publish, and both entrances (the WeChat channel and the web chat
route) thread a bus through. These tests pin that, plus the two contracts the
fix had to leave alone: the loop still works with no bus, and the lane's
full-access semantics (Q2) are unchanged -- ``fullAccess`` is a single
*global* switch that lifts the project fence for the IM lane's own tools, and
the disk-destroy / credential red lines still hold underneath it.
"""
from __future__ import annotations

import asyncio
import inspect
import re
from pathlib import Path

import pytest

import kairos.skeleton.service as svc
from kairos import access_control
from kairos.llm.base import LLMConfig, LLMResponse, ToolCall

REPO = Path(__file__).resolve().parents[1]


def _run(coro):
    return asyncio.run(coro)


# --------------------------------------------------------------------------- fakes

class _RecordingBus:
    """A bus that only records, so a publish is observable without a consumer."""

    def __init__(self) -> None:
        self.messages: list = []

    async def publish(self, message) -> None:
        self.messages.append(message)

    def topics(self) -> list:
        return [m.topic for m in self.messages]

    def of(self, topic: str) -> list:
        return [m for m in self.messages if m.topic == topic]


class _ScriptedClient:
    """A tool-capable model client: replay ``calls``, then answer."""

    def __init__(self, *calls, answer: str = "已完成"):
        self._calls = list(calls)
        self.answer = answer
        self.turns = 0

    async def complete(self, messages, tools=None):
        self.turns += 1
        if self._calls:
            name, args = self._calls.pop(0)
            return LLMResponse(content="", model="fake", tool_calls=[
                ToolCall(id=f"c{self.turns}", name=name, arguments=args)])
        return LLMResponse(content=self.answer, model="fake", tool_calls=None)


class _ScriptedLLM:
    """The provider seam a real agent is driven with (``complete``/``stream``)."""

    config = LLMConfig(provider="openai", model="fake", api_key="sk-test")

    def __init__(self, *calls, answer: str = "done"):
        self._calls = list(calls)
        self.answer = answer
        self.turns = 0

    async def complete(self, messages, tools=None, temperature=None):
        self.turns += 1
        if self._calls:
            name, args = self._calls.pop(0)
            return LLMResponse(content="", model="fake", tool_calls=[
                ToolCall(id=f"c{self.turns}", name=name, arguments=args)])
        return LLMResponse(content=self.answer, model="fake", tool_calls=None)

    async def stream(self, messages, tools=None, **kw):
        """Faithful stream: a scripted tool call travels as the same envelope the
        real provider emits, then the answer text. (The chat lane streams, so a
        double that only ever yields text would silently hide tool use.)"""
        import json as _json

        self.turns += 1
        if self._calls:
            name, args = self._calls.pop(0)
            yield _json.dumps({"type": "tool_calls", "tool_calls": [
                {"id": f"c{self.turns}", "name": name, "arguments": args}]})
            yield _json.dumps({"type": "stream_meta", "finish_reason": "tool_calls",
                               "usage": {}})
            return
        if self.answer:
            yield self.answer
        yield _json.dumps({"type": "stream_meta", "finish_reason": "stop",
                           "usage": {}})

    async def close(self):
        pass


def _write(path: str, content: str):
    return ("file_write", {"path": path, "content": content})


# ---------------------------------------------------------------------------
# 1. The general lane's loop announces each tool call and its result
# ---------------------------------------------------------------------------


def test_the_general_loop_publishes_the_tool_call_and_its_result(tmp_path):
    from kairos.skeleton.general_tools import general_tools, run_general_tool_loop

    bus = _RecordingBus()
    _run(run_general_tool_loop(
        client=_ScriptedClient(_write("note.md", "hi\n")),
        tools=general_tools(tmp_path),
        system_prompt="s", message="写一个 note.md",
        bus=bus, project_id="im1", source="weixin",
    ))

    assert bus.topics() == ["tool.call", "tool.result"], bus.topics()
    call, result = bus.messages
    assert "file_write" in call.content
    assert call.metadata["tool"] == "file_write"
    assert call.metadata["project_id"] == "im1"
    assert call.metadata["source"] == "weixin"
    assert result.metadata["success"] is True
    assert result.content.startswith("file_write: OK")
    # The work itself is unchanged: the file is really there.
    assert (tmp_path / "note.md").read_text(encoding="utf-8") == "hi\n"


def test_the_general_loop_still_works_with_no_bus(tmp_path):
    """The bus is telemetry: a caller that passes none keeps today's behaviour."""
    from kairos.skeleton.general_tools import general_tools, run_general_tool_loop

    reply = _run(run_general_tool_loop(
        client=_ScriptedClient(_write("x.md", "y\n"), answer="ok"),
        tools=general_tools(tmp_path),
        system_prompt="s", message="写一个 x.md",
    ))
    assert reply == "ok"
    assert (tmp_path / "x.md").exists()


def test_a_failed_tool_is_reported_as_a_failure_not_a_success(tmp_path):
    """The result line must not claim OK when the tool refused."""
    from kairos.skeleton.general_tools import general_tools, run_general_tool_loop

    bus = _RecordingBus()
    _run(run_general_tool_loop(
        client=_ScriptedClient(("file_read", {"path": "does-not-exist.txt"}),
                               answer="done"),
        tools=general_tools(tmp_path),
        system_prompt="s", message="读一下",
        bus=bus, project_id="im1",
    ))
    assert bus.topics() == ["tool.call", "tool.result"]
    assert bus.of("tool.result")[0].metadata["success"] is False


def test_a_multi_round_turn_calls_tools_every_round(tmp_path):
    """The lane must keep calling tools across rounds, like the desktop loop."""
    from kairos.skeleton.general_tools import general_tools, run_general_tool_loop

    bus = _RecordingBus()
    reply = _run(run_general_tool_loop(
        client=_ScriptedClient(_write("one.md", "1\n"), _write("two.md", "2\n"),
                               ("file_read", {"path": "one.md"}), answer="三件都做了"),
        tools=general_tools(tmp_path),
        system_prompt="s", message="做三件事",
        bus=bus, project_id="im1", source="weixin",
    ))
    assert reply == "三件都做了"
    assert bus.topics().count("tool.call") == 3, bus.topics()
    assert bus.topics().count("tool.result") == 3
    assert [m.metadata["turn"] for m in bus.of("tool.call")] == [1, 2, 3]
    assert (tmp_path / "one.md").exists() and (tmp_path / "two.md").exists()


def test_the_real_tool_output_is_what_the_model_answers_with(tmp_path):
    """The tool's result is fed back and quoted -- not invented.

    The lane's contract is "do the work and say what actually happened", so a
    tool result must reach the model's next turn verbatim.
    """
    from kairos.skeleton.general_tools import general_tools, run_general_tool_loop

    (tmp_path / "note.md").write_text("hello-from-disk\n", encoding="utf-8")

    class _EchoingClient:
        def __init__(self):
            self.turns = 0

        async def complete(self, messages, tools=None):
            self.turns += 1
            if self.turns == 1:
                return LLMResponse(content="", model="fake", tool_calls=[
                    ToolCall(id="1", name="file_read", arguments={"path": "note.md"})])
            seen = [m for m in messages if getattr(m, "role", "") == "tool"]
            assert seen, "the tool result never reached the model"
            return LLMResponse(content="文件内容是 " + seen[-1].content.strip(),
                               model="fake", tool_calls=None)

    reply = _run(run_general_tool_loop(
        client=_EchoingClient(), tools=general_tools(tmp_path),
        system_prompt="s", message="读一下 note.md"))
    assert "hello-from-disk" in reply, reply


def test_run_chat_reply_threads_the_bus_and_the_source(tmp_path):
    from kairos.skeleton.general_tools import general_tools  # noqa: F401 (contract)
    bus = _RecordingBus()
    reply = _run(svc.run_chat_reply(
        kind="repo", root=tmp_path, message="写一个 a.md", history=[],
        tool_client=_ScriptedClient(_write("a.md", "z\n"), answer="好了"),
        artifacts_out=[], project_id="im1", bus=bus, source="weixin",
    ))
    assert reply == "好了"
    assert bus.topics() == ["tool.call", "tool.result"], bus.topics()
    assert bus.of("tool.call")[0].metadata["project_id"] == "im1"
    assert bus.of("tool.call")[0].metadata["source"] == "weixin"


# ---------------------------------------------------------------------------
# 2. The real WeChat entrance -- api/routes/weixin.py -> run_chat_reply
# ---------------------------------------------------------------------------


class _FakeCoder:
    def __init__(self) -> None:
        self.calls: list = []

    async def chat(self, text: str, **kwargs) -> str:
        self.calls.append(text)
        return f"coder: {text}"


class _FakeProject:
    def __init__(self, root: Path) -> None:
        self.id = "wxprobe"
        self.name = "微信探针"
        self.workspace = root
        self.work_dir = str(root)
        self.coder = _FakeCoder()


class _FakeOrchestrator:
    def __init__(self, project: _FakeProject, bus) -> None:
        self._project = project
        self.message_bus = bus
        self._db = None            # no history write in this test

    def get_project(self, project_id: str):
        return self._project if project_id == self._project.id else None

    def create_project(self, name: str, description: str, work_dir: str = ""):
        return self._project

    def list_projects(self):
        return [self._project]


def test_the_weixin_lane_announces_its_tools_on_the_bus(tmp_path, monkeypatch):
    """End to end through the channel's own dispatch: a plain message that
    makes the model act must leave tool.call/tool.result on the bus."""
    from api.routes.weixin import make_dispatch
    from kairos.weixin_ilink import WeixinAccountStore

    store = WeixinAccountStore(tmp_path / "wx.db")
    _run(store.init())
    root = tmp_path / "ws"
    root.mkdir()
    project = _FakeProject(root)
    _run(store.bind("acct", "chat", project.id))
    bus = _RecordingBus()
    dispatch = make_dispatch(_FakeOrchestrator(project, bus), store)

    monkeypatch.setattr(svc, "default_tool_client",
                        lambda: _ScriptedClient(_write("wx.md", "from wechat\n")))
    monkeypatch.setattr(svc, "load_chat_history", lambda *a, **k: [])

    reply = _run(dispatch("acct", "chat", "随便聊聊天气吧"))

    assert reply, "the lane produced no reply"
    assert (root / "wx.md").exists(), "the tool really ran"
    assert "tool.call" in bus.topics() and "tool.result" in bus.topics(), (
        "the WeChat lane executed a tool and told nobody -- this is the exact "
        "regression the fix exists for:\n" + repr(bus.topics()))
    call = bus.of("tool.call")[0]
    assert call.metadata["project_id"] == project.id
    assert call.metadata["source"] == "weixin"
    # The reply itself is still published exactly once (no double bubble).
    assert len(bus.of("agent.chat")) == 1


def test_the_im_entrance_threads_a_bus_into_the_lane():
    """Source guard: the fix cannot be quietly dropped from the entrance."""
    src = (REPO / "api" / "routes" / "weixin.py").read_text(encoding="utf-8")
    # Short-token hardening added ``last_reply_was_clarify`` after
    # project_id; the guard must match a comma too, not only a closing paren.
    call = re.search(r"run_chat_reply\(.*?project_id=project\.id(?=[,)])",
                     src, re.S)
    assert call, "the WeChat general-lane call moved; update this guard"
    assert "bus=bus" in call.group(0), (
        "the WeChat lane stopped handing the general lane a bus, so its tool "
        "calls go back to being invisible")
    assert 'source="weixin"' in call.group(0)


def test_the_web_chat_entrance_threads_a_bus_too():
    # The web /chat entrance moved to projects_chat.py after the router split.
    src = (REPO / "api" / "routes" / "projects_chat.py").read_text(encoding="utf-8")
    call = re.search(r"run_chat_reply\(.*?\n\s*\)", src, re.S)
    assert call, "the web general-lane call moved; update this guard"
    assert "bus=bus" in call.group(0)
    assert 'source="web"' in call.group(0)


def test_the_new_lane_kwargs_stay_optional():
    for fn in (svc.run_chat_reply,):
        params = inspect.signature(fn).parameters
        for old in ("kind", "root", "message", "generate", "max_context_chars",
                    "tool_client", "project_id", "artifacts_out"):
            assert old in params, f"run_chat_reply lost {old!r}"
        assert params["bus"].default is None
        assert params["source"].default == ""

    from kairos.skeleton.general_tools import run_general_tool_loop
    params = inspect.signature(run_general_tool_loop).parameters
    for old in ("client", "tools", "system_prompt", "message", "max_turns"):
        assert old in params, f"run_general_tool_loop lost {old!r}"
    assert params["bus"].default is None
    assert params["project_id"].default == ""
    assert params["source"].default == ""


# ---------------------------------------------------------------------------
# 3. The Coder's chat path (the IM dispatch's other exit) is no longer silent
# ---------------------------------------------------------------------------


def test_the_coder_chat_path_publishes_its_tool_calls(tmp_path):
    """``_chat_impl`` used to run tools with no bus event at all."""
    from kairos.agents.roles.coder import Coder
    from kairos.core.message_bus import MessageBus
    from kairos.tools.file_edit import FileEditTool

    published: list = []
    real_publish = MessageBus.publish

    async def spy(self, message, *a, **k):
        published.append(message)
        return await real_publish(self, message, *a, **k)

    bus = MessageBus()
    agent = Coder(agent_id="im1.coder", llm_config=_ScriptedLLM.config,
                  message_bus=bus,
                  tools=[FileEditTool(allowed_root=tmp_path)])
    agent._llm = _ScriptedLLM(_write("c.md", "q\n"))

    # Patch the class *after* construction so the spy cannot miss anything.
    MessageBus.publish = spy
    try:
        reply = _run(agent.chat("写一个 c.md"))
    finally:
        MessageBus.publish = real_publish

    topics = [m.topic for m in published]
    assert topics.count("tool.call") == 1, topics
    assert topics.count("tool.result") == 1, topics
    assert reply == "done"
    assert (tmp_path / "c.md").exists()
    call = next(m for m in published if m.topic == "tool.call")
    assert call.metadata["tool"] == "file_write"
    assert call.metadata["source"] == "chat"
    # The sender keeps the ``<project>.coder`` shape the store keys on, so the
    # row lands under the right project in ``messages``.
    assert call.sender == "im1.coder"


# ---------------------------------------------------------------------------
# 4. Q2 -- full access on this lane: global switch, fence lifted, red lines kept
# ---------------------------------------------------------------------------


def _outside_read_write(root: Path, outside_dir: Path):
    """Read a file outside ``root`` and write one, through the lane's tools."""
    from kairos.skeleton.general_tools import general_tools

    by = {t.name: t for t in general_tools(root)}
    secret = outside_dir / "outside_secret.txt"
    secret.write_text("OUTSIDE-DATA\n", encoding="utf-8")
    target = outside_dir / "outside_written.txt"

    async def go():
        read = await by["file_read"].execute(path=str(secret))
        write = await by["file_write"].execute(path=str(target), content="W\n")
        return read, write

    return _run(go()), target


def test_full_access_lifts_the_im_lanes_fence(tmp_path, monkeypatch):
    """``fullAccess`` is the *one* global switch, and it is literal for this lane."""
    root = tmp_path / "imws"
    root.mkdir()
    outside = tmp_path / "elsewhere"
    outside.mkdir()

    monkeypatch.setenv("KAIROS_FULL_ACCESS", "1")
    assert access_control.is_full_access() is True
    (read, write), target = _outside_read_write(root, outside)
    assert read.success and read.output.strip() == "OUTSIDE-DATA", read.error
    assert write.success and target.exists(), write.error


def test_without_full_access_the_im_lane_stays_in_its_workspace(
        tmp_path, monkeypatch):
    monkeypatch.delenv("KAIROS_FULL_ACCESS", raising=False)
    monkeypatch.setattr(access_control, "_settings_full_access", lambda: False)
    monkeypatch.setattr(
        "kairos.settings_store.get_store",
        lambda: type("S", (), {"get": staticmethod(
            lambda: type("V", (), {"fullAccess": False})())})())
    assert access_control.is_full_access() is False

    root = tmp_path / "imws"
    root.mkdir()
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    (read, write), target = _outside_read_write(root, outside)
    assert read.success is False
    assert "outside" in (read.error or "").lower()
    assert write.success is False
    assert not target.exists()


def test_the_full_access_switch_is_not_per_project(tmp_path, monkeypatch):
    """The store tier alone turns it on -- there is no per-project variant for
    the IM lane to fall outside of (the two WeChat accounts' difference was
    build age, not scope)."""
    monkeypatch.delenv("KAIROS_FULL_ACCESS", raising=False)
    monkeypatch.setattr(access_control, "_settings_full_access", lambda: False)
    monkeypatch.setattr(
        "kairos.settings_store.get_store",
        lambda: type("S", (), {"get": staticmethod(
            lambda: type("V", (), {"fullAccess": True})())})())
    assert access_control.is_full_access() is True

    root = tmp_path / "imws"
    root.mkdir()
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    (read, _write), _target = _outside_read_write(root, outside)
    assert read.success is True


def test_full_access_keeps_the_disk_destroy_red_line(tmp_path, monkeypatch):
    """Full access lifts the allowlist -- NOT the whole-disk-destroy deny."""
    from kairos.tools.terminal import TerminalTool

    monkeypatch.setenv("KAIROS_FULL_ACCESS", "1")
    tool = TerminalTool(allowed_cwd=tmp_path)
    for command in ("format C:", "mkfs.ext4 /dev/sda1", "diskpart"):
        assert tool._is_safe_command(command) is not None, command
    # ...while an ordinary command really is allowed (the switch is not inert).
    assert tool._is_safe_command("echo hello") is None


def test_full_access_keeps_the_credential_outbound_gate(tmp_path, monkeypatch):
    """The WeChat outbound gate must still refuse credentials under full access."""
    from kairos.weixin_ilink import select_sendable_paths

    monkeypatch.setenv("KAIROS_FULL_ACCESS", "1")
    root = tmp_path / "ws"
    (root / ".ssh").mkdir(parents=True)
    (root / ".ssh" / "id_rsa").write_text("PRIVATE\n", encoding="utf-8")
    (root / ".aws").mkdir()
    (root / ".aws" / "credentials").write_text("[x]\n", encoding="utf-8")
    (root / "report.md").write_text("# ok\n", encoding="utf-8")

    picked = select_sendable_paths(
        [root / ".ssh" / "id_rsa", root / ".aws" / "credentials"],
        [root])
    assert picked == [], picked
    assert select_sendable_paths([root / "report.md"], [root]) == [root / "report.md"]


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(pytest.main([__file__, "-q"]))
