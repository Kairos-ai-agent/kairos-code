"""Production wiring must inject what the chat lane reads.

The chat lane reads ``agent.project_id`` (project-grounded prompts,
R38.6.4: AGENTS.md excerpt, recent loop conclusions, known issues) and
``agent._orchestrator`` ("injected by orchestrator" per AgentChatMixin) —
but production wiring never injected either. Only tests assigned them, so
in the shipped app every chat turn answered from the role prompt alone
with no project context, and the cross-restart memory seed
(``AgentMemoryMixin._seed_memory_from_history``) could not reach the
persisted thread at all. The user felt both: "the same chat window grabs
context weakly, and reopening it breaks the context."

These tests run the REAL ``Orchestrator._make_agent`` and pin:
* the injection happens (project_id + _orchestrator);
* the chat system prompt becomes project-aware through it;
* the memory seed reaches the orchestrator's DB through it.
"""
from __future__ import annotations

from kairos.agents.base import KairosAgent
from kairos.agents.roles.coder import Coder
from kairos.core.message_bus import Message as BusMessage, MessageBus
from kairos.core.orchestrator import Orchestrator, Project
from kairos.core.persistence import Persistence
from kairos.llm.base import LLMConfig


class _Router:
    def get_provider_for_role(self, role):
        return None


class _Provider:
    config = LLMConfig(provider="openai", model="m", api_key="sk-test",
                       base_url="https://example.invalid/v1")


def _orchestrator(tmp_path) -> Orchestrator:
    return Orchestrator(model_router=_Router(),
                        workspace_base=tmp_path / "ws",
                        db=Persistence(tmp_path / "kairos.db"))


def _wired_coder(orch: Orchestrator, project: Project) -> KairosAgent:
    return orch._make_agent(
        project.id, "coder", Coder, _Provider(), [], MessageBus(), {})


def _project(orch: Orchestrator, pid: str, tmp_path) -> Project:
    project = Project(pid, "Demo", "demo project",
                      tmp_path / "ws" / pid, db=orch._db)
    (tmp_path / "ws" / pid).mkdir(parents=True, exist_ok=True)
    orch._projects[pid] = project
    return project


# ---------------------------------------------------------------------------
# a) the injection happens on the real path
# ---------------------------------------------------------------------------


def test_make_agent_injects_project_id_and_orchestrator(tmp_path):
    orch = _orchestrator(tmp_path)
    agent = _wired_coder(orch, _project(orch, "p1", tmp_path))
    assert agent.project_id == "p1"
    assert agent._orchestrator is orch


# ---------------------------------------------------------------------------
# b) the chat prompt becomes project-aware through the injection
# ---------------------------------------------------------------------------


def test_chat_prompt_is_project_aware_in_production_wiring(tmp_path):
    orch = _orchestrator(tmp_path)
    agent = _wired_coder(orch, _project(orch, "p1", tmp_path))
    prompt = agent._build_chat_system_prompt()
    # The project identity head, dead in production until the injection.
    assert "You are working as the Coder for project Demo." in prompt


# ---------------------------------------------------------------------------
# c) the memory seed reaches the DB through the injected orchestrator
# ---------------------------------------------------------------------------


def test_rewire_carries_live_chat_memory_and_summary(tmp_path):
    """An MCP/settings rewire keeps the conversation, not just the tools."""
    orch = _orchestrator(tmp_path)
    project = _project(orch, "p1", tmp_path)
    first = _wired_coder(orch, project)
    first.add_memory("earlier user turn")
    first._memory_summary = "earlier decision: use Chinese"

    second = _wired_coder(orch, project)

    assert second is not first
    assert [m.content for m in second._memory] == ["earlier user turn"]
    assert second._memory_summary == "earlier decision: use Chinese"


def test_the_seed_reaches_the_persisted_thread_after_a_restart(tmp_path):
    orch = _orchestrator(tmp_path)
    project = _project(orch, "p1", tmp_path)
    # Yesterday's conversation, persisted as entrances do.
    orch._db.save_message(BusMessage(
        sender="user", receiver="p1.coder", topic="user.chat",
        content="We agreed the config lives in settings.py", msg_type="text",
        metadata={"project_id": "p1"},
    ))
    orch._db.save_message(BusMessage(
        sender="p1.coder", receiver="user", topic="agent.chat",
        content="Understood: settings.py is the single source.",
        msg_type="text", metadata={"project_id": "p1"},
    ))
    # A brand-new agent — the exact state after reopening the app.
    agent = _wired_coder(orch, project)
    assert agent._memory == []
    agent._seed_memory_from_history("continue")
    assert [m.role for m in agent._memory] == ["user", "assistant"]
    assert agent._memory[0].content == "We agreed the config lives in settings.py"
