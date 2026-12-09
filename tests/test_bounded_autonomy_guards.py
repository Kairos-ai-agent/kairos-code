"""P0-4 bounded autonomy: cap wiring, max_turns enforcement, tool hard stop."""
from __future__ import annotations

import asyncio
from unittest.mock import MagicMock, patch

import pytest

from kairos.agents.agent_parts.tools import (
    TOOL_FAILURE_HARD_STOP,
    TOOL_FAILURE_NUDGE_THRESHOLD,
    ToolFailureLimitExceeded,
    _get_failure_streaks,
)


def run(coro):
    return asyncio.run(coro)


# ---------------------------------------------------------------------------
# P0-4.1 new projects keep the loop safety cap
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_new_project_does_not_get_unbounded_loop(tmp_path):
    from kairos.core.orchestrator import Orchestrator
    from kairos.llm.base import LLMConfig
    from kairos.llm.model_router import ModelRouter

    router = ModelRouter()
    provider = MagicMock()
    provider.config = LLMConfig(provider="openai", model="gpt-4o",
                                api_key="sk-test")
    router._role_mapping = {"coder": "test", "reviewer": "test"}
    router._model_configs["test"] = provider.config
    router._model_configs["default"] = provider.config
    router._provider_cache = {"test": provider}

    fake_db = MagicMock()
    fake_db.load_projects.return_value = []
    fake_db.load_messages.return_value = []
    fake_db.load_loop_rounds.return_value = []

    captured = {}

    async def fake_run_loop(session, requirement, *, unbounded=False):
        captured["unbounded"] = unbounded

    with patch("kairos.core.orchestrator.Persistence", return_value=fake_db):
        orch = Orchestrator(model_router=router, workspace_base=tmp_path)
        project = orch.create_project("new-p", "a brand new project")
        orch._is_new_project = lambda pid: True  # force the bootstrap path
        import kairos.loop.review_loop as review_loop
        with patch.object(review_loop, "run_loop", fake_run_loop):
            await orch.start_loop(project.id, "build something big")
            task = project.loop_task
            if task is not None:
                try:
                    await task  # the coroutine runs in a background Task
                except (asyncio.CancelledError, Exception):
                    pass

    assert captured.get("unbounded") is False
    # The background task may still be pending; stop it cleanly.
    task = project.loop_task
    if task is not None:
        task.cancel()
        try:
            await task
        except (asyncio.CancelledError, Exception):
            pass


# ---------------------------------------------------------------------------
# P0-4.2 autonomous max_turns is enforced, not just recorded
# ---------------------------------------------------------------------------

class _FakeCoder:
    """Coder that honours MAX_TOOL_TURNS and reports the turn it stopped on."""

    def __init__(self):
        self.MAX_TOOL_TURNS = 200  # Coder's real default
        self.current_turn = 0

    async def run(self, task):
        for turn in range(1, self.MAX_TOOL_TURNS + 1):
            self.current_turn = turn
            await asyncio.sleep(0)
        return "done"


class _FakeRegistry:
    def __init__(self):
        self.updates = []

    def update_autonomous(self, job_id, **patch):
        self.updates.append((job_id, patch))


class _FakeProject:
    def __init__(self, coder):
        self.coder = coder


class _FakeOrch:
    def __init__(self, project):
        self._project = project
        self.message_bus = MagicMock()

    def get_project(self, project_id):
        return self._project


def test_autonomous_enforces_max_turns_and_restores_cap():
    from kairos.autonomous_worker import AutonomousWorker

    coder = _FakeCoder()
    registry = _FakeRegistry()
    worker = AutonomousWorker(
        orchestrator=_FakeOrch(_FakeProject(coder)),
        long_running_registry=registry,
    )
    summary = run(worker._run_agent("p", "do it", 3, "job-1", 60))
    assert coder.current_turn == 3           # stopped at the 3rd turn
    assert coder.MAX_TOOL_TURNS == 200       # global default restored
    assert "max_turns=3" in summary
    assert any("turns_used" in p for _, p in registry.updates)


def test_autonomous_supervisor_stops_coder_that_ignores_cap():
    from kairos.autonomous_worker import AutonomousWorker

    class _RunawayCoder(_FakeCoder):
        async def run(self, task):
            while True:
                self.current_turn += 1
                await asyncio.sleep(0.01)

    coder = _RunawayCoder()
    worker = AutonomousWorker(
        orchestrator=_FakeOrch(_FakeProject(coder)),
        long_running_registry=_FakeRegistry(),
    )
    summary = run(worker._run_agent("p", "do it", 3, "job-2", 60))
    assert "stopped at max_turns=3" in summary
    assert coder.current_turn < 50  # bounded, not infinite


def test_autonomous_task_has_no_dead_instruction_kwarg():
    """AgentTask silently drops ``instruction``; it must not be passed."""
    from kairos.agents.base import AgentTask

    assert "instruction" not in AgentTask.model_fields


# ---------------------------------------------------------------------------
# P0-4.3 consecutive tool failures have a hard stop
# ---------------------------------------------------------------------------

class _StreakHost:
    """Minimal host that binds only the mixin method under test."""

    def __init__(self):
        from kairos.agents.agent_parts.tools import AgentToolMixin
        self.current_turn = 1
        self._note_tool_failure_text = (
            AgentToolMixin._note_tool_failure_text.__get__(self))


def test_tool_failure_nudge_preserved_then_hard_stop():
    host = _StreakHost()
    for i in range(1, TOOL_FAILURE_HARD_STOP):
        text = host._note_tool_failure_text("terminal", "boom")
        if i >= TOOL_FAILURE_NUDGE_THRESHOLD:
            assert "has failed" in text  # existing 1/3/5 nudge intact
    with pytest.raises(ToolFailureLimitExceeded) as exc:
        host._note_tool_failure_text("terminal", "final error")
    assert exc.value.tool_name == "terminal"
    assert exc.value.streak == TOOL_FAILURE_HARD_STOP
    assert "连续失败" in str(exc.value)


def test_failure_streak_resets_on_new_run():
    host = _StreakHost()
    for _ in range(TOOL_FAILURE_HARD_STOP - 1):
        host._note_tool_failure_text("terminal", "boom")
    host.current_turn = 1  # new run (turn dropped from a higher number)
    host._tool_failures_turn = 7
    assert _get_failure_streaks(host) == {}
    # A fresh run can fail again without inheriting the old streak.
    for _ in range(TOOL_FAILURE_HARD_STOP - 1):
        host._note_tool_failure_text("terminal", "boom")


def test_success_resets_one_tool_streak_only():
    from kairos.agents.agent_parts.tools import AgentToolMixin

    host = _StreakHost()
    host._note_tool_success = AgentToolMixin._note_tool_success.__get__(host)
    for _ in range(5):
        host._note_tool_failure_text("terminal", "boom")
        host._note_tool_failure_text("file_read", "boom")
    host._note_tool_success("terminal")
    assert _get_failure_streaks(host) == {"file_read": 5}
