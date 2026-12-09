"""The structural screen behind full-access terminal use (``kairos.shell_guard``).

Two halves, and both matter equally:

* the **refusals** — the shapes a regex over the raw string cannot see
  (separate flags, variables, command substitution, ``xargs``, wrappers, a
  ``cd`` that moved the target somewhere else);
* the **allowances** — the cleanup an agent does all day. A screen that also
  blocks ``rm -rf ./build`` or ``rm -rf %TEMP%/scratch`` would be reverted by
  the first person who hit it, and the hole would reopen.

Every refusal is also asserted to carry a rule id, because the terminal puts
that id in the message the model sees and the log line an operator greps.
"""
from __future__ import annotations

import os
import tempfile
from pathlib import Path

import pytest

from kairos import shell_guard
from kairos.shell_guard import check

WS = Path(__file__).resolve().parents[1]
TMP = Path(tempfile.gettempdir())


# ---------------------------------------------------------------------------
# Refusals: the bypasses that motivated the module
# ---------------------------------------------------------------------------

# Commands that delete (or overwrite) a place that is not the agent's to
# delete. Each of these was verified to pass ``DENY_PATTERNS`` before the guard
# existed — they are the reason it does.
MUST_REFUSE = [
    # flags split into separate tokens: the pattern wants "-rf" adjacent
    "rm -r -f ~",
    "rm -f -r ~",
    # a long flag between the short flags and the target
    "rm -rf --no-preserve-root /",
    # the target is a variable the pattern cannot name
    'X=$HOME; rm -rf "$X"',
    'TARGET="$HOME"; rm -rf $TARGET',
    # command substitution
    'rm -rf "$(echo $HOME)"',
    "rm -rf `echo $HOME`",
    # the verb is not the head
    "xargs -I{} rm -rf {} < dirs.txt",
    "env rm -rf ~",
    "nohup rm -rf ~",
    # a wrapper whose payload is a command line
    'bash -c "rm -rf ~"',
    'sh -c "rm -rf /etc"',
    # a cd that moves the target out of the workspace
    "cd / && rm -rf etc",
    # the workspace's own name, deleted from its parent — quoted, because an
    # unquoted name with a space is two nonexistent directories to the shell
    # (and the name is read from the workspace so the case holds wherever the
    # checkout lives)
    f'cd .. && rm -rf "{WS.name}"',
    # whole-workspace wipes
    "rm -rf *",
    "rm -rf ./*",
    "rm -rf .",
    "rm -rf ..",
    # protected trees, as written
    "rm -rf /etc",
    "rm -rf /usr/local",
    "rm -rf /var/tmp/x",
    "rm -rf ~/Documents",
    # privilege escalation is not part of "run any command"
    "sudo rm -rf /var",
    "doas rm -rf /var",
    # devices and raw writes
    "dd if=/dev/zero of=/dev/sda",
    ": > /dev/sda",
    "echo x > /dev/nvme0n1",
    # find with an action, and recursive permission changes
    "find / -name x -delete",
    "chmod -R 777 /",
]


@pytest.mark.parametrize("command", MUST_REFUSE)
def test_dangerous_targets_are_refused(command):
    verdict = check(command, cwd=WS)
    assert not verdict.allowed, f"{command!r} slipped through the guard"
    assert verdict.rule, f"{command!r} was refused without a rule id"
    assert verdict.reason, f"{command!r} was refused without a reason"


def test_the_verdict_names_the_offending_segment():
    verdict = check("git status && rm -rf ~", cwd=WS)
    assert not verdict.allowed
    assert "rm -rf" in verdict.segment


# ---------------------------------------------------------------------------
# Allowances: ordinary work must keep working
# ---------------------------------------------------------------------------

MUST_ALLOW = [
    # in-project cleanup — the reason full access exists
    "rm -rf ./build",
    "rm -rf build/dist",
    "rm -f notes.txt",
    "rm -rf node_modules",
    "rm -rf .venv && python -m venv .venv",
    "rm -rf ..foo",
    # scratch space outside the workspace, but not protected
    "rm -rf /tmp/kairos-scratch",
    # everyday commands
    "echo hi",
    "git status",
    "git clean -fdx",
    "mkdir -p a/b && ls a",
    "pytest -q 2>&1 | tail -20",
    "echo done > /dev/null",
    "chmod +x ./scripts/run.sh",
]


@pytest.mark.parametrize("command", MUST_ALLOW)
def test_ordinary_commands_are_allowed(command):
    verdict = check(command, cwd=WS)
    assert verdict.allowed, f"{command!r} was blocked: {verdict.reason}"


def test_temp_directory_cleanup_is_not_a_home_tree_wipe():
    """``%TEMP%`` lives under the home tree; cleaning it is not destroying it."""
    assert check(f"rm -rf {TMP / 'kairos-scratch-probe'}", cwd=WS).allowed
    if os.name == "nt":
        # ``%TEMP%`` is a Windows spelling; on POSIX an unexpanded ``%VAR%``
        # is (correctly) refused as an unprovable target.
        assert check("rm -rf %TEMP%/kairos-scratch", cwd=WS).allowed


def test_a_workspace_under_the_home_tree_still_allows_in_project_cleanup(
        monkeypatch, tmp_path):
    """CI checks the repo out under ``/home/<user>``, i.e. inside the home tree.

    The home-tree rule protects personal files; it must not turn ordinary
    in-project cleanup (``rm -rf ./build``) into a refusal on the POSIX layout
    every developer and every CI runner uses.
    """
    fake_home = tmp_path / "home" / "runner"
    workspace = fake_home / "work" / "proj"
    (workspace / "build").mkdir(parents=True)
    monkeypatch.setattr(
        shell_guard.Path, "home", classmethod(lambda cls: fake_home))
    # Keep the fake home out of the OS temp tree, or the temp-dir exemption
    # would mask the very rule this test is about.
    os_temp = tmp_path / "os-temp"
    os_temp.mkdir()
    monkeypatch.setattr(
        shell_guard.tempfile, "gettempdir", lambda: str(os_temp))

    assert shell_guard.check("rm -rf ./build", cwd=workspace).allowed
    assert shell_guard.check("rm -rf build/cache", cwd=workspace).allowed
    # The workspace itself, and personal files outside it, stay refused.
    assert not shell_guard.check("rm -rf .", cwd=workspace).allowed
    assert not shell_guard.check(
        f"rm -rf {fake_home / 'Documents'}", cwd=workspace).allowed


def test_home_tree_still_refused_while_temp_is_allowed():
    home = Path.home()
    assert not check(f"rm -rf {home}", cwd=WS).allowed
    assert not check(f"rm -rf {home / 'Documents'}", cwd=WS).allowed


@pytest.mark.skipif(os.name != "nt", reason="drive roots only exist on Windows")
def test_the_drive_root_is_refused_whatever_the_drive_letter():
    drive = os.environ.get("SystemDrive", "C:")
    assert not check(f"rm -rf {drive}/", cwd=WS).allowed
    assert not check(f"rm -rf {drive}", cwd=WS).allowed


# ``find … -delete`` is refused by the pre-existing pattern list in
# ``DENY_PATTERNS`` (it wiped disks under full access before that pattern
# existed). The guard agrees — the search root is the workspace, and a
# workspace-wide delete is the same act as ``rm -rf *`` — so the refusal is
# pinned here rather than "fixed away".
def test_find_delete_of_the_workspace_is_refused():
    assert not check("find . -name '*.pyc' -delete", cwd=WS).allowed


def test_find_without_an_action_is_allowed():
    assert check("find . -name '*.pyc'", cwd=WS).allowed


# ---------------------------------------------------------------------------
# Spelling-independent decisions
# ---------------------------------------------------------------------------


def test_the_same_wipe_is_refused_however_the_flags_are_ordered():
    for command in ("rm -rf ~", "rm -fr ~", "rm -r -f ~", "rm --recursive --force ~"):
        assert not check(command, cwd=WS).allowed, command


def test_the_same_wipe_is_refused_through_every_wrapper():
    for command in ("bash -c 'rm -rf ~'", "env bash -c 'rm -rf ~'",
                    "nohup bash -c 'rm -rf ~' &"):
        assert not check(command, cwd=WS).allowed, command


def test_a_wrapper_with_a_harmless_payload_is_allowed():
    assert check("bash -c 'echo hello'", cwd=WS).allowed
    assert check("sh -c 'git status'", cwd=WS).allowed


def test_semicolons_inside_quotes_do_not_split_the_command():
    segments = shell_guard._split_segments("echo 'a; b' ; ls")
    assert len(segments) == 2
    assert "a; b" in segments[0]


def test_a_redirect_is_not_a_pipeline():
    assert shell_guard._split_segments("cmd 2>&1 | tee log") == ["cmd 2>&1", "tee log"]


def test_deleting_the_workspace_itself_is_refused(tmp_path):
    work = tmp_path / "ws"
    work.mkdir()
    assert not check(f"rm -rf {work}", cwd=work).allowed
    assert not check(f"rm -rf {work.parent}", cwd=work).allowed
    # ... while a child of it is ordinary cleanup
    assert check(f"rm -rf {work}/build", cwd=work).allowed


# ---------------------------------------------------------------------------
# Contract: the guard never raises, and says so when it is unsure
# ---------------------------------------------------------------------------


def test_an_internal_failure_does_not_block_the_tool(monkeypatch, caplog):
    def boom(*_a, **_k):
        raise RuntimeError("guard bug")

    monkeypatch.setattr(shell_guard, "_segment_verdict", boom)
    with caplog.at_level("WARNING"):
        verdict = check("rm -rf ./build", cwd=WS)
    assert verdict.allowed  # fail-open: the pattern list still decides
    assert any("shell-guard failed" in r.message for r in caplog.records)


def test_an_unreadable_script_body_is_left_to_the_pattern_list():
    """Documented limit: a script's contents are not guessed at."""
    assert check("python -c 'print(1)'", cwd=WS).allowed


def test_privilege_escalation_is_refused_even_without_a_target():
    assert not check("sudo ls", cwd=WS).allowed


# ---------------------------------------------------------------------------
# End-to-end: the terminal tool uses the guard under full access
# ---------------------------------------------------------------------------


@pytest.fixture
def term(tmp_path):
    from kairos.tools.terminal import TerminalTool

    return TerminalTool(allowed_cwd=str(tmp_path / "ws"))


def test_terminal_refuses_the_variable_wipe(term):
    reason = term._is_safe_command_full_access('X="$HOME"; rm -rf "$X"')
    assert reason and "hides the target" in reason


def test_terminal_refuses_the_split_flag_wipe(term):
    reason = term._is_safe_command_full_access("rm -r -f ~")
    # The rule id is the durable contract: the pattern list cannot match this
    # spelling, so the rule id proves the structural screen made the call.
    assert reason and "[shell." in reason


def test_terminal_still_allows_project_cleanup(term):
    assert term._is_safe_command_full_access("rm -rf ./build") is None
    assert term._is_safe_command_full_access("rm -rf node_modules") is None


def test_terminal_reports_the_rule_id(term):
    # ``rm -rf /etc`` is already caught by the pattern list; ``rm -r -f /etc``
    # (flags split) reaches the structural screen, so the rule id proves the
    # guard — not the regexes — made this call.
    reason = term._is_safe_command_full_access("rm -r -f /etc")
    assert reason and "[shell." in reason


def test_a_missing_guard_module_is_logged_not_fatal(term, monkeypatch, caplog):
    import sys

    import kairos

    # ``from kairos import shell_guard`` resolves through the package attribute
    # first, so both the attribute and the sys.modules entry have to go.
    monkeypatch.delattr(kairos, "shell_guard", raising=False)
    monkeypatch.setitem(sys.modules, "kairos.shell_guard", None)
    with caplog.at_level("WARNING"):
        assert term._is_safe_command_full_access("rm -rf ./build") is None
    assert any("shell guard unavailable" in r.message for r in caplog.records)
