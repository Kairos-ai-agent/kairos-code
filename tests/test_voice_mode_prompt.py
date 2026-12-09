"""Voice mode reaches the agent, not just the settings drawer.

Two levels, because both can break independently:

* the agent appends the "answer for the ear" directive when asked, and — just
  as important — leaves the normal chat path untouched when it is not;
* the HTTP route carries the flag from the request body into ``chat()``.

A settings switch that nothing reads is the failure this file exists to catch.
"""
from __future__ import annotations

import asyncio
import contextlib
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from kairos.agents.base import KairosAgent
from kairos.context_governor import DEFAULT_KEEP_RECENT_TOOL_RESULTS
from kairos.llm.base import LLMResponse
from kairos.task_router import RouteDecision as _RouteDecision
from kairos.voice_text import VOICE_REPLY_DIRECTIVE


# ---------------------------------------------------------------------------
# The agent side
# ---------------------------------------------------------------------------


class _StubLLM:
    """Records the messages it is asked to complete. Never calls out."""

    def __init__(self):
        self.calls = []

    async def complete(self, messages, tools=None, temperature=None):
        self.calls.append(messages)
        return SimpleNamespace(content="短答。", tool_calls=[], usage={},
                               finish_reason="stop")


class _Harness(KairosAgent):
    """A KairosAgent with the heavy parts stubbed, so the chat path is walkable.

    Only the pieces ``_chat_impl`` actually touches are replaced. Everything
    under test — prompt assembly and the voice-mode append — is the real code.
    """

    #: Read-only on the real class (it derives from config); this harness has no
    #: config, so pin it.
    @property
    def _llm_timeout_s(self) -> float:
        return 5.0

    #: ``_maybe_summarize_memory`` reads this to decide whether the turn
    #: qualifies for a background summary; the harness carries no memory.
    _keep_recent = 8
    #: ``_summary_messages`` reads the running compaction summary; empty here.
    _memory_summary = ""

    def _build_chat_system_prompt(self, message: str = "") -> str:
        # The chat lane now passes the user's message in, so cross-session
        # memory recall and skill matching have something to match on.
        return "BASE PROMPT"

    def _truncate_memory(self) -> None:
        pass

    async def _maybe_summarize_memory(self, current_turn: int,
                                      force: bool = False) -> None:
        # The voice tests walk the chat path, not the memory-compaction
        # machinery; stub the whole periodic summary out.
        return None

    def _sanitize_memory(self, memory):
        return list(memory)

    def _get_tool_schemas(self):
        return []

    @contextlib.contextmanager
    def _traced_llm_call(self, messages, schemas):
        yield SimpleNamespace(set_output=lambda **kwargs: None)


class _StubBus:
    """Records what the agent published, so the reply path is observable."""

    def __init__(self):
        self.published = []

    async def publish(self, message):
        self.published.append(message)


def _agent():
    agent = _Harness.__new__(_Harness)  # skip __init__: no orchestrator here
    agent.agent_id = "test-agent"
    agent.system_prompt = "BASE PROMPT"
    agent._llm = _StubLLM()
    # The chat lane now streams (and stamps the model name on the stream
    # chunk), so it reads ``_llm_config.model`` even with the stub LLM.
    agent._llm_config = SimpleNamespace(model="fake")
    agent._memory = []
    agent._lock = asyncio.Lock()
    agent.temperature = 0.2
    agent.message_bus = _StubBus()
    agent.current_turn = 0
    agent.total_turns = 0
    agent.current_tool = None
    # _chat_impl -> _elided_memory reads this; the real __init__ sets it, and
    # this harness deliberately skips __init__.
    agent._keep_recent_tool_results = DEFAULT_KEEP_RECENT_TOOL_RESULTS
    return agent


def test_voice_mode_puts_the_directive_in_the_system_prompt():
    agent = _agent()
    asyncio.run(agent.chat("你好", voice_mode=True))
    system = agent._llm.calls[0][0]
    assert system.role == "system"
    assert system.content.startswith("BASE PROMPT")
    assert VOICE_REPLY_DIRECTIVE.strip() in system.content
    assert "Voice mode is on" in system.content


def test_ordinary_chat_is_untouched():
    """The default path must not grow a directive nobody asked for."""
    agent = _agent()
    asyncio.run(agent.chat("你好"))
    assert agent._llm.calls[0][0].content == "BASE PROMPT"


def test_the_directive_asks_for_short_speakable_prose():
    lowered = VOICE_REPLY_DIRECTIVE.lower()
    # Short, no Markdown, and the hand-off marker the filter cuts on.
    assert "details:" in lowered
    assert "markdown" in lowered
    assert "sentence" in lowered


# ---------------------------------------------------------------------------
# The route side
# ---------------------------------------------------------------------------


class _FakeCoder:
    def __init__(self):
        self.calls = []

    async def chat(self, text, *, voice_mode=False, **kwargs):
        # ``intent`` (and any future routing kwarg) rides along: the route
        # forwards the parsed intent, this stub only records what it pins.
        self.calls.append({"text": text, "voice_mode": voice_mode, **kwargs})
        return "ok"


class _FakeProject:
    def __init__(self):
        self.id = "p1"
        self.coder = _FakeCoder()
        self.runtime = SimpleNamespace(attach_errors=[])
        self.work_dir = ""


class _FakeDb:
    def save_message(self, *args, **kwargs):
        return None


class _FakeOrchestrator:
    def __init__(self, project):
        self._project = project
        self._db = _FakeDb()

    def get_project(self, project_id):
        return self._project


@pytest.fixture()
def chat_client(monkeypatch):
    from api.routes import projects as projects_routes

    # Pin the lane: these tests are about voice_mode reaching the Coder's
    # chat() (the agent side). Routing sends an undecided chat turn (a plain
    # greeting is intent=answer) to the general lane *regardless of
    # KAIROS_ROUTE_DEFAULT* — that lane's voice handling is pinned separately
    # in test_general_lane_applies_the_voice_directive.
    monkeypatch.setattr(
        "kairos.task_router.route_task",
        lambda **kwargs: _RouteDecision(route="loop", workspace_kind="repo",
                                        reason="test: pinned",
                                        signals={}, source="explicit"),
        raising=True)
    project = _FakeProject()
    # /chat now lives in projects_chat.py after the router split; patch the
    # shim AND the real handler module's _orch binding (both do
    # ``from .projects_common import _orch``), or the endpoint 404s on a
    # missing project.
    from api.routes import projects_chat
    monkeypatch.setattr(projects_routes, "_orch",
                        lambda: _FakeOrchestrator(project))
    monkeypatch.setattr(projects_chat, "_orch",
                        lambda: _FakeOrchestrator(project))
    app = FastAPI()
    app.include_router(projects_routes.router, prefix="/api/projects")
    return TestClient(app), project


def test_chat_route_forwards_voice_mode(chat_client):
    client, project = chat_client
    resp = client.post("/api/projects/p1/chat",
                       json={"message": "你好", "voice_mode": True})
    assert resp.status_code == 200
    assert project.coder.calls[-1]["voice_mode"] is True


def test_chat_route_defaults_to_off(chat_client):
    """An older client that omits the field gets the old behaviour."""
    client, project = chat_client
    resp = client.post("/api/projects/p1/chat", json={"message": "你好"})
    assert resp.status_code == 200
    assert project.coder.calls[-1]["voice_mode"] is False


def test_general_lane_applies_the_voice_directive(tmp_path, monkeypatch):
    """Voice mode must survive the routing default: an undecided chat turn
    runs on the general lane, and its system prompt (tool seam) or prompt
    (fallback seam) has to carry the directive there too — otherwise the
    settings toggle silently does nothing whenever the turn routes general.
    """
    import asyncio

    from kairos.skeleton.service import run_chat_reply

    ws = tmp_path / "ws"
    ws.mkdir()
    directive_head = VOICE_REPLY_DIRECTIVE.strip()[:40]

    class _CapturingClient:
        """Same shape as the real tool client: complete(messages, tools)."""

        def __init__(self):
            self.requests: list = []

        async def complete(self, messages, tools=None):
            self.requests.append(list(messages))
            return LLMResponse(content="好的。", model="fake")

        @property
        def last_system(self) -> str:
            for m in reversed(self.requests[-1]):
                if getattr(m, "role", "") == "system":
                    return getattr(m, "content", "") or ""
            return ""

    # Tool seam: the system prompt carries the directive.
    tool_client = _CapturingClient()
    result = asyncio.run(run_chat_reply(
        kind="repo", root=ws, message="你好", tool_client=tool_client,
        project_id="p1", voice_mode=True))
    assert result == "好的。"
    assert directive_head in tool_client.last_system

    # Fallback seam: the prompt-only generator gets it too.
    prompts = []

    async def _fake_generator(prompt: str) -> str:
        prompts.append(prompt)
        return "好的。"

    result = asyncio.run(run_chat_reply(
        kind="repo", root=ws, message="你好", generate=_fake_generator,
        project_id="p1", voice_mode=True))
    assert result == "好的。"
    assert prompts and directive_head in prompts[0]

    # And voice_mode=False leaves both seams untouched.
    off_client = _CapturingClient()
    asyncio.run(run_chat_reply(
        kind="repo", root=ws, message="你好", tool_client=off_client,
        project_id="p1", voice_mode=False))
    assert directive_head not in off_client.last_system
