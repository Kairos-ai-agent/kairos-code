"""Registry behaviour that keeps a warm-up from becoming wasted work.

The process-count fix rests on three properties, all tested here without
spawning a real MCP server:

* a server that starts *after* an agent was wired still reaches that agent's
  tool list (``watch_tools`` / ``_publish_tools``);
* ``start_all`` is single-flight, so the lifespan warm-up and a request that
  activates the same project cannot each spawn a set of children;
* a project's deferred registry starts on first touch, exactly once.
"""
from __future__ import annotations

import asyncio
import types
from typing import Any, List

import pytest

from kairos.core.orchestrator import Orchestrator
from kairos.mcp_client import McpRegistry, McpServerConfig


class _Tool:
    """Stand-in for ``McpToolAdapter``: the registry only needs ``name``."""

    def __init__(self, name: str) -> None:
        self.name = name


def test_tools_discovered_after_wiring_reach_the_agent_list():
    registry = McpRegistry()
    agent_tools: List[Any] = []

    registry.watch_tools(agent_tools)
    assert agent_tools == [], "nothing is published before a server answers"

    tool = _Tool("mcp_git__status")
    registry._tools[tool.name] = tool
    registry._publish_tools()

    assert agent_tools == [tool]


def test_watch_publishes_tools_that_already_exist():
    registry = McpRegistry()
    tool = _Tool("mcp_time__now")
    registry._tools[tool.name] = tool

    target: List[Any] = []
    registry.watch_tools(target)

    assert target == [tool]


def test_publishing_twice_does_not_duplicate_a_tool():
    registry = McpRegistry()
    tool = _Tool("mcp_fetch__get")
    registry._tools[tool.name] = tool

    target: List[Any] = []
    registry.watch_tools(target, target)
    registry.watch_tools(target)
    registry._publish_tools()

    assert target == [tool]


def test_watch_ignores_non_list_targets():
    registry = McpRegistry()
    registry.watch_tools(None, "not-a-list")  # type: ignore[arg-type]
    assert registry._tool_targets == []


def test_start_all_is_single_flight(monkeypatch):
    registry = McpRegistry()
    passes: List[int] = []

    async def fake_servers() -> None:
        passes.append(1)
        await asyncio.sleep(0.02)

    monkeypatch.setattr(registry, "_start_all_servers", fake_servers)

    async def main() -> None:
        await asyncio.gather(
            registry.start_all(), registry.start_all(), registry.start_all())

    asyncio.run(main())

    assert len(passes) == 1, "a second caller must reuse the running pass"


def test_a_closed_registry_never_starts(monkeypatch):
    registry = McpRegistry()
    registry._closed = True
    passes: List[int] = []

    async def fake_servers() -> None:
        passes.append(1)

    monkeypatch.setattr(registry, "_start_all_servers", fake_servers)
    asyncio.run(registry.start_all())

    assert passes == []


def test_start_clears_the_deferred_flag(monkeypatch):
    registry = McpRegistry()
    registry._deferred = True

    async def fake_servers() -> None:
        return None

    monkeypatch.setattr(registry, "_start_all_servers", fake_servers)
    asyncio.run(registry.start_all())

    assert registry._deferred is False


def _bare_orchestrator() -> Orchestrator:
    """An Orchestrator without the DB load and agent wiring ``__init__`` does."""
    orchestrator = Orchestrator.__new__(Orchestrator)
    orchestrator._mcp_activating = set()
    return orchestrator


def _project(registry: McpRegistry) -> Any:
    return types.SimpleNamespace(
        id="proj-1",
        runtime=types.SimpleNamespace(mcp_registry=registry),
    )


def test_activate_does_nothing_for_a_registry_that_already_started():
    orchestrator = _bare_orchestrator()
    registry = McpRegistry()
    registry._deferred = False
    launched: List[Any] = []
    orchestrator._start_registry = lambda *a, **k: launched.append(a)

    orchestrator._activate_deferred_registry(_project(registry))

    assert launched == []


def test_activate_does_nothing_for_a_closed_registry():
    orchestrator = _bare_orchestrator()
    registry = McpRegistry()
    registry._deferred = True
    registry._closed = True
    started: List[int] = []

    async def fake_start() -> None:
        started.append(1)

    registry.start_all = fake_start  # type: ignore[method-assign]
    asyncio.run(_activate_async(orchestrator, _project(registry)))

    assert started == []


async def _activate_async(orchestrator: Orchestrator, project: Any) -> None:
    orchestrator._activate_deferred_registry(project)
    await asyncio.sleep(0)


def test_activate_starts_a_deferred_registry_once():
    orchestrator = _bare_orchestrator()
    registry = McpRegistry()
    registry._deferred = True
    started: List[int] = []

    async def fake_start() -> None:
        started.append(1)

    registry.start_all = fake_start  # type: ignore[method-assign]
    project = _project(registry)

    async def main() -> None:
        orchestrator._activate_deferred_registry(project)
        orchestrator._activate_deferred_registry(project)
        await asyncio.sleep(0.01)

    asyncio.run(main())

    assert len(started) == 1, "a burst of requests must start one set"


def test_activate_is_safe_without_a_registry():
    orchestrator = _bare_orchestrator()
    project = types.SimpleNamespace(
        id="proj-2", runtime=types.SimpleNamespace(mcp_registry=None))
    orchestrator._activate_deferred_registry(project)
    assert orchestrator._mcp_activating == set()


@pytest.mark.parametrize("pid", ["", "proj-without-runtime"])
def test_activate_survives_a_project_without_a_runtime(pid: str):
    orchestrator = _bare_orchestrator()
    project = types.SimpleNamespace(id=pid, runtime=types.SimpleNamespace())
    orchestrator._activate_deferred_registry(project)
    assert orchestrator._mcp_activating == set()


def test_a_server_that_starts_late_publishes_into_the_watched_list(monkeypatch):
    """The whole point of ``watch_tools``: no re-attach, no restart.

    ``start_all`` is what actually answers ``tools/list``, and it runs after
    the agent exists. The tool must appear in that agent's list without
    rebuilding the agent.
    """
    import kairos.mcp_client as mc

    class _FakeClient:
        def __init__(self, config: Any, budget_s: Any = None) -> None:
            self.config = config
            self._process = None

        async def start(self) -> None:
            return None

        async def list_tools(self) -> List[dict]:
            return [{"name": "ping", "description": "d",
                     "inputSchema": {"type": "object", "properties": {}}}]

        async def close(self) -> None:
            return None

    monkeypatch.setattr(
        mc, "client_for",
        lambda config, budget_s=None: _FakeClient(config, budget_s))

    registry = McpRegistry()
    registry.include_bundled = False
    registry._configs = {
        "late": McpServerConfig(name="late", command="kairos-fake", enabled=True),
    }

    agent_tools: List[Any] = []
    registry.watch_tools(agent_tools)
    assert agent_tools == []

    asyncio.run(registry.start_all())

    assert [tool.name for tool in agent_tools] == ["mcp_late__ping"]
