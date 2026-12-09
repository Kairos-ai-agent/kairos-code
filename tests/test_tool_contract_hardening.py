"""P1-1: the tool schema is the authority, not ``execute``'s Python signature.

``terminal.execute`` historically accepted ``env`` / ``stdin`` / ``stream`` /
callbacks that ``to_schema`` never advertised. The normaliser filters by the
signature, so an undeclared ``env`` reached the child and could override PATH
or LD_PRELOAD — a shadow capability the model was never granted. These tests
pin the closed schema and the two rejection boundaries.
"""
from __future__ import annotations

import pytest

from kairos.agents.agent_parts.llm import screen_model_tool_call
from kairos.tools.terminal import TerminalTool, undeclared_argument_keys


def _tool(tmp_path):
    return TerminalTool(allowed_cwd=str(tmp_path))


def test_terminal_schema_is_a_closed_safe_subset(tmp_path):
    """Only command/cwd/timeout_s are advertised, and extras are forbidden."""
    params = _tool(tmp_path).to_schema()["parameters"]
    assert set(params["properties"]) == {"command", "cwd", "timeout_s"}
    assert params["additionalProperties"] is False
    for hidden in ("env", "stdin", "stream", "on_stdout", "on_stderr",
                   "kill_process_group"):
        assert hidden not in params["properties"]


def test_undeclared_argument_keys_detects_shadow_capabilities(tmp_path):
    tool = _tool(tmp_path)
    args = {"command": "echo hi", "env": {"X": "1"}, "stdin": "data",
            "on_stdout": lambda _: None}
    assert undeclared_argument_keys(tool, args) == [
        "env", "on_stdout", "stdin"]

    assert undeclared_argument_keys(tool, {"command": "ls"}) == []
    assert undeclared_argument_keys(tool, None) == []


@pytest.mark.asyncio
async def test_terminal_rejects_a_truly_unknown_execute_argument(tmp_path):
    res = await _tool(tmp_path).execute("echo hi", totally_unknown=1)
    assert res.success is False
    assert res.metadata.get("failure_kind") == "bad_arguments"
    assert "totally_unknown" in res.error


@pytest.mark.asyncio
@pytest.mark.parametrize("name", [
    "PATH", "LD_PRELOAD", "LD_LIBRARY_PATH", "PYTHONPATH", "COMSPEC",
])
async def test_terminal_refuses_protected_environment_overrides(tmp_path, name):
    """No caller may replace process-control variables through a tool arg."""
    res = await _tool(tmp_path).execute("echo hi", env={name: "/tmp/evil"})
    assert res.success is False
    assert res.metadata.get("failure_kind") == "bad_arguments"
    assert name in res.error


@pytest.mark.asyncio
async def test_terminal_still_accepts_a_benign_env_override(tmp_path):
    """First-party callers keep their documented knobs (no protection weakened)."""
    res = await _tool(tmp_path).execute(
        "echo ok", env={"KAIROS_CONTRACT_TEST": "1"})
    assert res.success is True, res.error
    assert "KAIROS_CONTRACT_TEST" in res.metadata["env_overrides"]


def test_dispatch_screen_refuses_undeclared_model_arguments(tmp_path):
    tool = _tool(tmp_path)
    refusal = screen_model_tool_call(
        "terminal", {"command": "echo hi", "env": {}}, [tool])
    assert refusal and "env" in refusal
    assert screen_model_tool_call("terminal", {"command": "echo hi"}, [tool]) is None


def test_dispatch_screen_allows_a_repairable_alias(tmp_path):
    """The screen must not reject what the dispatcher would legitimately fix."""
    from kairos.skeleton.general_tools import general_tools

    tools = general_tools(tmp_path)
    assert screen_model_tool_call("terminal", {"cmd": "echo hi"}, tools) is None


def test_dispatch_screen_ignores_tools_without_a_schema():
    class Bare:
        name = "bare"

    assert screen_model_tool_call("bare", {"anything": 1}, [Bare()]) is None
