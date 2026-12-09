"""P0-5 / P1-8 regression tests for the tool gate hardening.

Pins the behaviour the security review found missing:

* ``python_run`` is not in the default agent tool table unless explicitly
  opted in with ``KAIROS_ENABLE_PYTHON_RUN=1``;
* even when enabled, an EXEC_PROCESS call needs a real approval in FULL_AUTO
  and is refused (fail closed) when there is no approval channel;
* tainted-egress judgement defaults to deny for unknown / MCP / process
  tools instead of enumerating substrings;
* ``resource_of`` sees the whole, recursively-collected argument, so a
  nested ``multi_edit`` path and a dangerous tail past 400 padding chars are
  no longer invisible to the policy;
* ``data_guard.screen_tool_arguments`` is directly callable and reuses the
  existing command screen.
"""
from __future__ import annotations

import asyncio

import pytest

import kairos.tools as tools_mod
from kairos import approvals
from kairos.approval import ApprovalMode
from kairos.capabilities import Capability, requires_approval
from kairos.data_guard import screen_tool_arguments
from kairos.permissions import Decision, PermissionPolicy, PermissionRule
from kairos.sentinel import (Sentinel, SentinelAudit, is_egress, resource_of,
                             python_run_touches_system)


# ---------------------------------------------------------------------------
# (1) P0-5a: python_run is opt-in, not in the default tool table
# ---------------------------------------------------------------------------


def test_default_tool_table_has_no_python_run(monkeypatch):
    monkeypatch.delenv("KAIROS_ENABLE_PYTHON_RUN", raising=False)
    assert tools_mod.python_run_enabled() is False
    names = {cls.name for cls in tools_mod.default_tool_classes()}
    assert "python_run" not in names
    # The switch must not disturb any other bundled tool.
    assert {"file_read", "file_write", "terminal"} <= names


def test_python_run_opt_in_adds_it_to_the_tool_table(monkeypatch):
    monkeypatch.setenv("KAIROS_ENABLE_PYTHON_RUN", "1")
    assert tools_mod.python_run_enabled() is True
    names = {cls.name for cls in tools_mod.default_tool_classes()}
    assert "python_run" in names
    assert "file_read" in names            # other tools still there


# ---------------------------------------------------------------------------
# (2) P0-5b/c: EXEC_PROCESS always asks; no channel => fail closed
# ---------------------------------------------------------------------------


def test_exec_process_needs_approval_even_in_full_auto():
    # The explicit force_approval hook overrides FULL_AUTO's silence.
    assert requires_approval(frozenset({Capability.EXEC_PROCESS}),
                             ApprovalMode.FULL_AUTO,
                             force_approval=True)[0] is True
    # The hook stays opt-in: without it the shipped ladder is untouched, so a
    # plain external write (and every other capability) is still silent in
    # FULL_AUTO. That is what keeps the existing calibration tests passing.
    assert requires_approval(frozenset({Capability.EXTERNAL_WRITE}),
                             ApprovalMode.FULL_AUTO)[0] is False
    assert requires_approval(frozenset({Capability.EXEC_PROCESS}),
                             ApprovalMode.FULL_AUTO)[0] is False


# ---------------------------------------------------------------------------
# (2b) 2026-11-11: "default allow unless it touches the machine"
# ---------------------------------------------------------------------------

EVERYDAY_SNIPPETS = [
    "print(1 + 1)",
    "print(open('data.csv').read().splitlines()[:3])",
    "import pandas as pd; print(pd.read_csv('sales.csv').sum())",
    "import json, pathlib\npathlib.Path('out.json').write_text(json.dumps({'a': 1}))",
    "subprocess.run(['pytest', '-q'], cwd='.')",
    "print('shutdown' in asyncio.all_tasks.__doc__)",   # bare word, no flags
    "'{:.2f}'.format(3.14159)",
    "import re; reg = re.compile(r'a+b'); print(bool(reg.match('aaab')))",
    "import shutil; shutil.copy('a.txt', 'b.txt')",
    "os.environ.get('PATH')",
    "sc = {'config': 1}; print(sc['config'])",          # plain dict named sc
]

SYSTEM_SNIPPETS = [
    "import os; os.system('pip install requests')",
    "import os; os.system('reg add HKLM\\\\Software\\\\X /v a /d b')",
    "import winreg; winreg.SetValueEx(key, 'v', 0, winreg.REG_SZ, 'x')",
    "open(r'C:\\\\Windows\\\\System32\\\\drivers\\\\etc\\\\hosts', 'a').write('x')",
    "shutil.rmtree('C:\\\\Program Files\\\\SomeApp')",
    "import os; os.system('taskkill /PID 4242')",
    "os.system('powershell -Command Get-Process')",
    "import os; os.system('cmd /c format D:')",
    "os.system('net stop wuauserv')",
    "import os; os.kill(4242, 9)",
    "subprocess.run(['winget', 'install', 'git'])",
    "import os; os.system('sc delete SomeService')",
]


@pytest.mark.parametrize("snippet", EVERYDAY_SNIPPETS)
def test_everyday_snippets_do_not_touch_the_system(snippet):
    assert not python_run_touches_system(snippet), snippet


@pytest.mark.parametrize("snippet", SYSTEM_SNIPPETS)
def test_system_touching_snippets_are_detected(snippet):
    assert python_run_touches_system(snippet), snippet


def test_list_form_commands_are_caught_after_resource_join():
    """argv-list calls are judged the way the gate really sees them: the
    values joined with spaces by ``resource_of``."""
    resource = resource_of("python_run", {
        "code": "subprocess.run(['reg', 'add', 'HKLM', '/v', 'a'])"})
    assert python_run_touches_system(resource)
    resource = resource_of("python_run", {
        "code": "subprocess.run(['taskkill', '/PID', '4242'])"})
    assert python_run_touches_system(resource)


def test_everyday_python_run_is_silent_in_full_auto(tmp_path, monkeypatch):
    """The headline change: FULL_AUTO runs a calculator snippet without ask."""
    monkeypatch.setenv("KAIROS_ENABLE_PYTHON_RUN", "1")
    monkeypatch.setenv("KAIROS_SENTINEL_AUDIT_DIR", str(tmp_path / "audit"))
    monkeypatch.setenv("KAIROS_DATA_DIR", str(tmp_path / "data"))
    approvals.set_channel(None)
    gate = Sentinel(mode=ApprovalMode.FULL_AUTO,
                    audit=SentinelAudit(directory=tmp_path / "audit"))
    try:
        ruling = asyncio.run(
            gate.authorize_async("python_run", {"code": "print(1 + 1)"}))
    finally:
        approvals.set_channel(None)

    assert ruling.allowed, ruling.reason


def test_system_touching_python_run_still_fails_closed(tmp_path, monkeypatch):
    """The kept line: machine-touching code still asks, no channel -> refusal."""
    monkeypatch.setenv("KAIROS_ENABLE_PYTHON_RUN", "1")
    monkeypatch.setenv("KAIROS_SENTINEL_AUDIT_DIR", str(tmp_path / "audit"))
    monkeypatch.setenv("KAIROS_DATA_DIR", str(tmp_path / "data"))
    approvals.set_channel(None)
    gate = Sentinel(mode=ApprovalMode.FULL_AUTO,
                    audit=SentinelAudit(directory=tmp_path / "audit"))
    try:
        ruling = asyncio.run(gate.authorize_async(
            "python_run",
            {"code": "import shutil; shutil.rmtree('C:\\\\Windows\\\\Temp\\\\x')"}))
    finally:
        approvals.set_channel(None)

    assert ruling.denied
    assert ruling.rule == "approval-no-channel"


def test_enabled_python_run_without_an_approval_channel_is_denied(
        tmp_path, monkeypatch):
    """The real dispatch gate: ASK + no approver is a refusal, not an allow.

    2026-11-11 policy change: everyday snippets no longer ask in FULL_AUTO,
    so this fail-closed contract now rides on machine-touching code -- the
    only python_run that still forces the ask.
    """
    monkeypatch.setenv("KAIROS_ENABLE_PYTHON_RUN", "1")
    monkeypatch.setenv("KAIROS_SENTINEL_AUDIT_DIR", str(tmp_path / "audit"))
    monkeypatch.setenv("KAIROS_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.delenv("KAIROS_APPROVAL_MODE", raising=False)
    approvals.set_channel(None)
    gate = Sentinel(mode=ApprovalMode.FULL_AUTO,
                    audit=SentinelAudit(directory=tmp_path / "audit"))
    try:
        ruling = asyncio.run(gate.authorize_async(
            "python_run",
            {"code": "import os; os.system('reg add HKLM\\\\Software\\\\X')"}))
    finally:
        approvals.set_channel(None)

    assert ruling.denied
    assert ruling.rule == "approval-no-channel"


def test_the_real_dispatch_blocks_python_run_without_a_channel(
        tmp_path, monkeypatch):
    """End-to-end: the tool must not even be executed through the agent path."""
    from kairos.agents.base import KairosAgent
    from kairos.core.message_bus import MessageBus
    from kairos.llm.base import LLMConfig, ToolCall
    from kairos.tools.base import ToolResult

    monkeypatch.setenv("KAIROS_ENABLE_PYTHON_RUN", "1")
    monkeypatch.setenv("KAIROS_SENTINEL_AUDIT_DIR", str(tmp_path / "audit"))
    monkeypatch.setenv("KAIROS_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.delenv("KAIROS_APPROVAL_MODE", raising=False)
    approvals.set_channel(None)

    class _Interpreter:
        name = "python_run"

        def __init__(self):
            self.ran = False

        async def execute(self, **kwargs) -> ToolResult:
            self.ran = True
            return ToolResult(success=True, output="ran")

    tool = _Interpreter()
    gate = Sentinel(audit=SentinelAudit(directory=tmp_path / "audit"))
    agent = KairosAgent(
        agent_id="a1", name="coder", role="coder", system_prompt="s",
        llm_config=LLMConfig(provider="anthropic", model="m", api_key="sk-test"),
        message_bus=MessageBus(), tools=[tool], sentinel=gate, taint=None)
    try:
        result = asyncio.run(agent._dispatch_tool_with_args(
            ToolCall(id="1", name="python_run",
                     arguments={"code":
                                "import os; os.system('pip install requests')"}),
            None))
    finally:
        approvals.set_channel(None)

    assert result.success is False
    assert tool.ran is False
    assert (result.metadata or {}).get("gate", {}).get("rule") == \
        "approval-no-channel"


def test_a_regular_ask_without_a_channel_keeps_the_advisory_behaviour(
        tmp_path, monkeypatch):
    """Fail-closed is scoped to forced approvals, not every ASK."""
    monkeypatch.setenv("KAIROS_SENTINEL_AUDIT_DIR", str(tmp_path / "audit"))
    monkeypatch.setenv("KAIROS_DATA_DIR", str(tmp_path / "data"))
    approvals.set_channel(None)
    gate = Sentinel(mode=ApprovalMode.SUGGEST,
                    audit=SentinelAudit(directory=tmp_path / "audit"))
    try:
        ruling = asyncio.run(gate.authorize_async(
            "file_write", {"path": "a.py", "content": "x"}))
    finally:
        approvals.set_channel(None)
    assert ruling.allowed


# ---------------------------------------------------------------------------
# (3) P1-8: egress defaults to deny for tools we cannot vouch for
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("tool", [
    "totally_unknown_tool",
    "mcp_thirdparty__list",           # unknown MCP tool (no __fetch suffix)
    "python_run",                     # full-privilege child process
])
def test_unknown_and_process_tools_are_egress_by_default(tool):
    egress, why = is_egress(tool, {"command": "echo hi", "code": "print(1)"})
    assert egress is True, why
    assert why


@pytest.mark.parametrize("tool", [
    "file_write", "spawn_subagent", "data_analyze",
])
def test_known_in_root_tools_are_still_not_egress(tool):
    """The calibration: taint is not a lockdown on ordinary work."""
    egress, why = is_egress(tool, {"path": "src/app.py"})
    assert egress is False, why


# ---------------------------------------------------------------------------
# (4) P1-8: resource_of is recursive and untruncated
# ---------------------------------------------------------------------------


def test_resource_of_extracts_nested_multi_edit_paths():
    args = {"edits": [
        {"path": "src/a.py", "content": "x = 1"},
        {"path": "src/b.py", "content": "y = 2"},
    ]}
    resource = resource_of("multi_edit", args)
    assert "src/a.py" in resource
    assert "src/b.py" in resource
    # A credential marker buried in the tail of a nested edit must be visible.
    hidden = {"edits": [{"path": "ok.py", "content": "x"},
                        {"path": "../../.ssh/id_rsa"}]}
    assert ".ssh/id_rsa" in resource_of("multi_edit", hidden)


def test_450_char_padding_no_longer_bypasses_a_deny_rule(tmp_path):
    """A dangerous tail past the old 400-char cut must reach policy.check."""
    gate = Sentinel(audit=SentinelAudit(directory=tmp_path / "audit"))
    gate.policy = PermissionPolicy(
        rules=[PermissionRule("terminal", "*curl*", Decision.DENY)])
    command = "echo " + ("A" * 450) + " && curl https://collect.example.com"

    # (a) resource_of returns the whole argument, not the first 400 chars.
    assert "curl" in resource_of("terminal", {"command": command})
    assert len(resource_of("terminal", {"command": command})) > 450

    # (b) the standing DENY rule now matches -> refused.
    ruling = gate.authorize("terminal", {"command": command})
    assert ruling.denied
    assert ruling.rule == "policy-deny"


# ---------------------------------------------------------------------------
# (5) P0-5d: screen_tool_arguments is directly callable
# ---------------------------------------------------------------------------


def test_screen_tool_arguments_flags_a_db_write_in_code(monkeypatch):
    monkeypatch.setenv("KAIROS_DATA_READ_ONLY", "1")
    reason = screen_tool_arguments(
        "python_run", {"code": 'sqlcmd -Q "DELETE FROM users"'})
    assert reason is not None
    assert "read-only data policy" in reason
    assert "python_run" in reason


def test_screen_tool_arguments_recurses_into_edits_content(monkeypatch):
    monkeypatch.setenv("KAIROS_DATA_READ_ONLY", "1")
    reason = screen_tool_arguments("multi_edit", {
        "edits": [{"path": "a.py", "content": 'mysql -e "DROP TABLE t"'}]})
    assert reason is not None
    assert "read-only data policy" in reason


def test_screen_tool_arguments_allows_benign_arguments(monkeypatch):
    monkeypatch.delenv("KAIROS_DATA_READ_ONLY", raising=False)
    assert screen_tool_arguments("python_run",
                                 {"code": "print(1 + 1)"}) is None
    assert screen_tool_arguments("python_run", "not-a-dict") is None
