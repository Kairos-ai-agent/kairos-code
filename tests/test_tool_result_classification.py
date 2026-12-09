"""Regression tests for the "n 步失败" fixes (2026-11-08).

Three separate defects used to inflate the failed-step count:

1. Malformed ``ToolCall.arguments`` reached ``execute(**args)`` and the tool
   ran on its defaults (``terminal(command="")`` -> "No command provided").
2. A ``cwd`` that no longer existed produced ``[WinError 267] 目录名称无效``
   from ``CreateProcess`` on Windows.
3. A command that RAN and exited non-zero (failing tests, grep with no match,
   ``git diff`` with changes) was reported as a broken tool.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from kairos.agents.agent_parts import tools as agent_tools
from kairos.agents.agent_parts.tools import AgentToolMixin
from kairos.llm.base import ToolCall
from kairos.tools.arg_normalize import normalize_tool_arguments
from kairos.tools.base import ToolResult, failure_kind_of
from kairos.tools.terminal import TerminalTool


# ---------------------------------------------------------------- 1. arguments


class _RecordingTool:
    """Stands in for TerminalTool: records what the dispatcher passed it."""

    name = "terminal"

    def __init__(self) -> None:
        self.seen: dict | None = None

    async def execute(self, command: str = "", cwd: str | None = None,
                      *, timeout_s=None, env=None, stdin=None, stream=False,
                      on_stdout=None, on_stderr=None) -> ToolResult:
        self.seen = {"command": command, "cwd": cwd}
        return ToolResult(success=True, output=f"ran: {command}")


def _dispatch(monkeypatch, arguments) -> tuple[ToolResult, _RecordingTool]:
    """Run the real dispatcher with a stubbed gate / taint plumbing."""
    tool = _RecordingTool()
    monkeypatch.setattr(agent_tools, "use_tracker", lambda _t: "token")
    monkeypatch.setattr(agent_tools, "release_tracker", lambda _t: None)
    monkeypatch.setattr(agent_tools, "_label_untrusted",
                        lambda _n, result, _t: result)
    fake = SimpleNamespace(
        tools=[tool],
        taint=object(),
        agent_id="test-agent",
        sentinel=SimpleNamespace(
            authorize=lambda *a, **k: SimpleNamespace(denied=False),
            observe_result=lambda *a, **k: None,
        ),
        _note_tool_success=lambda _name: None,
    )
    call = ToolCall(id="c1", name="terminal", arguments=arguments)
    result = asyncio.run(
        AgentToolMixin._dispatch_tool_with_args(fake, call, None))
    return result, tool


def test_well_formed_arguments_pass_through_unchanged():
    args = {"command": "git status", "cwd": None}
    out = normalize_tool_arguments("terminal", args)
    assert out.ok and out.args == args and out.fixes == []


@pytest.mark.parametrize("raw,expected", [
    ('{"command": "echo hi"}', "echo hi"),
    ({"arguments": "dir"}, "dir"),
    ({"args": "git status"}, "git status"),
    ({"cmd": "git status"}, "git status"),
    ({"parameter=arguments": '{"command": "git log"}'}, "git log"),
    ({"name": "terminal", "arguments": {"command": "git diff"}}, "git diff"),
])
def test_malformed_arguments_are_recovered(raw, expected):
    out = normalize_tool_arguments("terminal", raw, _RecordingTool())
    assert out.ok, out.error
    assert out.args["command"] == expected


@pytest.mark.parametrize("raw", [
    {},
    {"{}": True},
    "not json at all",
    [1, 2, 3],
])
def test_unrecoverable_arguments_fail_loudly(raw):
    out = normalize_tool_arguments("terminal", raw, _RecordingTool())
    assert not out.ok
    assert "Re-issue" in out.error or "command" in out.error


def test_empty_command_never_runs_on_defaults(monkeypatch):
    """The exact bug behind the 21 'No command provided' failures."""
    result, tool = _dispatch(monkeypatch, {"{}": True})
    assert result.success is False
    assert tool.seen is None, "a malformed call must never reach execute()"
    assert (result.metadata or {}).get("failure_kind") == "bad_arguments"


def test_wrapped_arguments_reach_the_tool_as_a_real_command(monkeypatch):
    result, tool = _dispatch(monkeypatch, {"arguments": "dir"})
    assert result.success is True
    assert tool.seen == {"command": "dir", "cwd": None}


# The shape-valid-but-empty call. ``{"command": ""}`` passed every structural
# check, short-circuited the "well-formed" branch and ran the tool on its
# default, which is exactly the "No command provided" answer this module is
# supposed to prevent. The payload is now checked, not just the shape.
@pytest.mark.parametrize("raw", [{"command": ""}, {"command": "   "}])
def test_structurally_valid_but_empty_command_is_refused(raw):
    out = normalize_tool_arguments("terminal", raw, _RecordingTool())
    assert not out.ok
    assert "requires a non-empty 'command'" in out.error


@pytest.mark.parametrize("raw", [{"command": ""}, {"command": "   "}])
def test_empty_command_never_reaches_execute(monkeypatch, raw):
    result, tool = _dispatch(monkeypatch, raw)
    assert result.success is False
    assert tool.seen is None
    assert (result.metadata or {}).get("failure_kind") == "bad_arguments"


def test_repeated_empty_calls_escalate_to_change_strategy(monkeypatch):
    """A model re-sending the same empty call must be told to stop repeating.

    ``bad_arguments`` returns before ``execute`` raises, so it used to bypass
    the per-tool streak counter: the same line came back forever.
    """
    tool = _RecordingTool()
    monkeypatch.setattr(agent_tools, "use_tracker", lambda _t: "token")
    monkeypatch.setattr(agent_tools, "release_tracker", lambda _t: None)
    monkeypatch.setattr(agent_tools, "_label_untrusted",
                        lambda _n, result, _t: result)
    fake = SimpleNamespace(
        tools=[tool],
        taint=object(),
        agent_id="test-agent",
        sentinel=SimpleNamespace(
            authorize=lambda *a, **k: SimpleNamespace(denied=False),
            observe_result=lambda *a, **k: None,
        ),
        _tool_failures={},
    )
    fake._note_tool_failure_text = (
        AgentToolMixin._note_tool_failure_text.__get__(fake))
    call = ToolCall(id="c1", name="terminal", arguments={})

    errors = []
    for _ in range(3):
        result = asyncio.run(
            AgentToolMixin._dispatch_tool_with_args(fake, call, None))
        errors.append(result.error or "")
    assert tool.seen is None
    assert "failed 3 times in a row" in errors[2]
    assert "change the command or arguments" in errors[2]


def test_tag_markup_reads_parameters_flattened_next_to_name():
    """``{"name": "terminal", "command": "dir"}`` is a real call, not an
    empty one -- reading only ``arguments`` dropped the command."""
    from kairos.llm.tag_markup import split_tags

    _, _, calls = split_tags(
        '<tool_call>{"name": "terminal", "command": "dir"}</tool_call>')
    assert calls == [{"name": "terminal", "arguments": {"command": "dir"}}]

    _, _, bare = split_tags('<tool_call>{"name": "terminal"}</tool_call>')
    assert bare == [{"name": "terminal", "arguments": {}}]


def test_general_lane_refuses_an_empty_terminal_call():
    """The chat lane shares the tools, so it must share the argument reading."""
    from kairos.skeleton.general_tools import _execute_general_tool

    tool = TerminalTool()
    call = SimpleNamespace(name="terminal", arguments={})
    result = asyncio.run(_execute_general_tool([tool], call))
    assert result.success is False
    assert "No command provided" not in (result.error or "")
    assert "requires a non-empty 'command'" in (result.error or "")
    assert (result.metadata or {}).get("failure_kind") == "bad_arguments"


# --------------------------------------------------------------- 2. cwd / 267


def test_missing_cwd_falls_back_to_project_root(tmp_path):
    tool = TerminalTool(allowed_cwd=tmp_path)
    assert not (tmp_path / "NO_SUCH_DIR").exists()
    result = asyncio.run(tool.execute(
        command="git --version", cwd=str(tmp_path / "NO_SUCH_DIR")))
    assert result.success is True
    assert (result.metadata or {}).get("cwd_fallback") is True
    assert "[cwd]" in result.output
    assert "267" not in (result.error or "")


# ------------------------------------------------------------ 3. failure_kind


def test_nonzero_exit_is_not_a_broken_tool(tmp_path):
    """`git status` outside a repo exits 128 -- the command RAN."""
    tool = TerminalTool(allowed_cwd=tmp_path)
    result = asyncio.run(tool.execute(command="git status"))
    assert result.success is False  # the Coder still needs the stderr
    assert failure_kind_of(result) == "command_nonzero"
    assert (result.metadata or {}).get("return_code") not in (None, 0)


def test_successful_run_is_ok(tmp_path):
    tool = TerminalTool(allowed_cwd=tmp_path)
    result = asyncio.run(tool.execute(command="git --version"))
    assert result.success is True
    assert failure_kind_of(result) == "ok"


def test_plain_failure_without_metadata_is_a_tool_error():
    assert failure_kind_of(ToolResult(
        success=False, output="", error="File not found")) == "tool_error"


def test_explicit_failure_kind_wins():
    assert failure_kind_of(ToolResult(
        success=False, output="", error="timeout",
        metadata={"failure_kind": "timeout"})) == "timeout"
