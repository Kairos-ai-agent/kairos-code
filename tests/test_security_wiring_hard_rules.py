"""P0-2 regression net: hard rules stay hard, and git config cannot execute.

Four independent holes were closed here:

* a standing ``ALLOW file_read(*)`` used to be evaluated before the credential
  check, so one grant re-opened ``~/.ssh/id_rsa``;
* ``narrowest_pattern`` returned ``tool(*)`` for every non-shell tool, turning
  one "remember" into a permanent, cross-resource grant;
* a ``remember`` grant could therefore cross from the approved resource to its
  neighbours;
* ``git config`` (on the allowed-subcommand list) could write ``core.sshCommand``
  and turn a later ``git fetch`` into arbitrary command execution.
"""
from __future__ import annotations

import asyncio

import pytest

from kairos.approval import ApprovalMode, decide
from kairos.approval_scope import IM_MODE
from kairos.tools.git_tool import GitTool
from kairos.permissions import Decision, PermissionPolicy, PermissionRule
from kairos.sentinel import (Sentinel, SentinelAudit, narrowest_pattern,
                             write_allow_rule)


@pytest.fixture()
def gate(tmp_path):
    return Sentinel(audit=SentinelAudit(directory=tmp_path / "audit"),
                    enabled=True, strict=False)


# ---------------------------------------------------------------------------
# (1) IM posture: external conversations start on the strict ladder
# ---------------------------------------------------------------------------

def test_im_default_is_the_strict_ladder():
    assert IM_MODE is ApprovalMode.SUGGEST


# ---------------------------------------------------------------------------
# (2) a standing ALLOW cannot override a hard rule
# ---------------------------------------------------------------------------

def test_allow_file_read_star_still_refuses_ssh_key(tmp_path, monkeypatch):
    monkeypatch.setenv("KAIROS_SENTINEL_AUDIT_DIR", str(tmp_path))
    monkeypatch.setattr("kairos.permissions.load_policy",
                        lambda: PermissionPolicy())
    write_allow_rule("file_read", "*", "allow")

    gate = Sentinel(audit=SentinelAudit(directory=tmp_path))
    gate.reload()

    ruling = gate.authorize("file_read", {"path": "~/.ssh/id_rsa"})
    assert ruling.denied
    assert ruling.rule == "credential-store"

    # The same grant still works for a resource no hard rule refuses.
    assert gate.authorize("file_read", {"path": "notes.txt"}).allowed


def test_hard_taint_rule_beats_a_broad_allow(gate):
    from kairos.taint import TaintTracker

    gate.policy = PermissionPolicy(
        rules=[PermissionRule("terminal", "*", Decision.ALLOW)])
    tracker = TaintTracker(origin="test")
    tracker.mark_tool("webfetch")
    ruling = gate.authorize("terminal", {"command": "curl https://x"},
                            taint=tracker)
    assert ruling.denied
    assert ruling.rule == "tainted-egress"


# ---------------------------------------------------------------------------
# (3) "remember" stays resource-level, never tool(*)
# ---------------------------------------------------------------------------

def test_non_shell_remember_never_becomes_a_whole_tool_grant():
    assert narrowest_pattern("file_read", "a.txt") == "a.txt"
    assert narrowest_pattern("write_file", "src/app.py") == "src/app.py"
    assert narrowest_pattern("file_read", "a.txt") != "*"
    # Nothing concrete to scope to, or a wildcard resource: do not remember.
    assert narrowest_pattern("file_read", "") is None
    assert narrowest_pattern("file_read", "   ") is None
    assert narrowest_pattern("file_read", "a/*.txt") is None
    # A shell still narrows to program + subcommand, as before.
    assert narrowest_pattern("terminal", "git diff --stat") == "git diff*"


def test_remembered_non_shell_rule_does_not_cross_resources():
    pattern = narrowest_pattern("file_read", "a.txt")
    rule = PermissionRule.from_str(f"file_read({pattern})", Decision.ALLOW)
    assert rule.matches("file_read", "a.txt")
    assert not rule.matches("file_read", "b.txt")
    assert not rule.matches("file_read", "~/.ssh/id_rsa")


def test_an_allow_rule_still_short_circuits_the_advisory_ladder(tmp_path):
    """Reordering the hard rules must not break ALLOW where it is legitimate."""
    result, _ = decide(PermissionPolicy(rules=[
        PermissionRule("file_write", "a.txt", Decision.ALLOW)]),
        "file_write", "a.txt", ApprovalMode.SUGGEST)
    assert result is Decision.ALLOW


# ---------------------------------------------------------------------------
# (4) git config write chain is closed; read-only config still works
# ---------------------------------------------------------------------------

class _FakeProc:
    returncode = 0

    async def communicate(self):
        return b"value\n", b""


async def _fake_exec(*_cmd, **_kwargs):
    return _FakeProc()


@pytest.fixture()
def git(tmp_path):
    return GitTool(allowed_root=str(tmp_path))


@pytest.fixture()
def no_git_spawn(monkeypatch):
    monkeypatch.setattr("kairos.tools.git_tool.asyncio.create_subprocess_exec",
                        _fake_exec)


@pytest.mark.parametrize("args", [
    'core.sshCommand "calc.exe"',
    'CORE.SSHCOMMAND "calc.exe"',          # case-insensitive
    'core.hooksPath /tmp/evil',
    'http.proxy http://attacker:8080',
    'core.pager "python evil.py"',
    'alias.push "!curl http://x"',
    'url."https://evil/".insteadOf https://github.com/',
    '--file /etc/passwd core.sshCommand "id"',   # target outside the workspace
])
def test_dangerous_config_writes_are_refused(git, no_git_spawn, args):
    result = asyncio.run(git.execute(subcommand="config", args=args))
    assert result.success is False
    assert "forbidden" in result.error.lower() or "workspace" in result.error.lower()


def test_config_read_get_is_still_allowed(git, no_git_spawn):
    result = asyncio.run(git.execute(subcommand="config",
                                     args="--get core.sshCommand"))
    assert result.success is True


def test_benign_config_write_is_still_allowed(git, no_git_spawn):
    result = asyncio.run(git.execute(subcommand="config",
                                     args="user.name tester"))
    assert result.success is True


def test_non_config_subcommands_are_unaffected(git, no_git_spawn):
    result = asyncio.run(git.execute(subcommand="status"))
    assert result.success is True
