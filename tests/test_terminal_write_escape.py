"""A path that does not exist yet is still a path: the write fence must see it.

``TerminalTool._escapes_cwd`` refuses argv tokens that resolve *outside* the
project directory -- but only when the resolved path **already exists**
("a dangling/absolute path arg that doesn't exist is inert").  That reasoning
holds for a read and is false for every command that *creates* its argument:

    git clone https://example.com/x.git C:\\outside\\newdir   # dst created
    git init ..\\..\\escaped                                   # repo created
    find . -fprint C:\\outside\\f.txt                          # file created
    npm install --prefix C:\\outside\\node_mod               # tree created

None of those destinations exists at validation time, so the pre-change fence
waved them through and the command wrote outside the workspace -- the exact
hole the read-scope work ("reads may widen, writes never do") was supposed to
leave closed.

What this file pins
-------------------
1. the *destination* of a write-capable command is checked whether or not it
   exists yet -- proven end to end, by a real ``git clone`` that must not
   produce a directory outside the workspace;
2. read-only heads (``ls``/``dir``/``grep``/``wc``/``pwd``/``echo``) keep their
   old behaviour: an *existing* outside path is allowed when the project's read
   scope allows it, and an outside path that does not exist is still just a
   harmless argument (a grep pattern, a file that is about to be created by
   somebody else);
3. the redirect / ``tee`` spellings cannot do it either: in the sandboxed mode
   they never reach a shell (``>`` is a refused control token, ``tee`` is not
   an allowed head), and the end-to-end tests below prove no file appears.

Everything is offline and under ``tmp_path``: ``git clone`` copies a **local**
repository, so no network is touched.
"""
from __future__ import annotations

import asyncio
import shutil
import subprocess

import pytest

from kairos.tools.terminal import TerminalTool


# --------------------------------------------------------------------------- fixtures


@pytest.fixture(autouse=True)
def no_full_access(monkeypatch):
    """Sandboxed mode: the allow-list and this fence are actually in force."""
    from kairos import access_control

    monkeypatch.delenv("KAIROS_FULL_ACCESS", raising=False)
    monkeypatch.delenv("KAIROS_ENABLE_BUILD_COMMANDS", raising=False)
    monkeypatch.setattr(access_control, "_settings_full_access", lambda: False)
    monkeypatch.setattr(
        "kairos.settings_store.get_store",
        lambda: type("S", (), {"get": staticmethod(
            lambda: type("V", (), {"fullAccess": False})())})())
    assert access_control.is_full_access() is False


@pytest.fixture
def ws(tmp_path):
    root = tmp_path / "project" / "workspace"
    root.mkdir(parents=True)
    (root / "notes.txt").write_text("hello\n", encoding="utf-8")
    return root


@pytest.fixture
def outside(tmp_path):
    d = tmp_path / "outside"
    d.mkdir()
    (d / "existing.txt").write_text("OUTSIDE\n", encoding="utf-8")
    return d


def _commit_empty(path):
    env = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com"}
    for args in (["init", "-q"], ["commit", "-q", "--allow-empty", "-m", "x"]):
        subprocess.run(["git", *args], cwd=path, check=True, env={**env},
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def _term(root, **kw):
    return TerminalTool(allowed_cwd=str(root), **kw)


def _run(term, command):
    return asyncio.run(term.execute(command=command))


def _refused(term, command) -> str:
    """The refusal reason for ``command`` -- fails the test if it ran."""
    reason = term._is_safe_command(command)
    assert reason, f"command was allowed: {command!r}"
    return reason


# --------------------------------------------------------------------------- (1) the hole


def test_git_clone_cannot_create_a_directory_outside_the_workspace(
        ws, outside, tmp_path):
    """RED before the fix: this really created ``outside/cloned``.

    ``git clone`` is on the allow-list (``clone`` is an allowed subcommand) and
    the destination did not exist, so ``_escapes_cwd`` skipped it and the clone
    ran -- writing a whole repository outside the project.  The *source* is a
    local repo inside the workspace, so the destination is the only outside
    token: without the fix, this test writes outside and fails on that.
    """
    src = inside_source_repo(ws)
    dst = outside / "cloned"
    assert not dst.exists()

    res = _run(_term(ws), f'git clone "{src}" "{dst}"')

    assert res.success is False, f"clone wrote outside the workspace: {res}"
    assert "outside the project directory" in (res.error or "").lower(), res
    assert not dst.exists(), "a directory appeared outside the workspace"


def inside_source_repo(ws):
    """A local git repo *inside* the workspace, so only the dst can escape."""
    if not shutil.which("git"):
        pytest.skip("git is not installed")
    src = ws / "src_repo"
    src.mkdir()
    _commit_empty(src)
    return src


def test_git_init_cannot_create_a_repo_outside(ws, outside):
    """Same shape, other subcommand: ``git init <dangling outside dir>``."""
    res = _run(_term(ws), f'git init "{outside / "newrepo"}"')
    assert res.success is False, res
    assert not (outside / "newrepo").exists()


def test_dangling_absolute_destination_is_refused(ws, outside):
    """The predicate level, for the spellings a model actually emits."""
    term = _term(ws)
    for command in (
        f'git clone https://example.com/x.git "{outside / "notyet"}"',
        f'git clone https://example.com/x.git "{outside}"',   # exists
        'git clone https://example.com/x.git ../../notyet',    # relative escape
        f'git init "{outside / "dangling"}"',
        f'find . -fprint "{outside / "f.txt"}"',               # -fprint writes
        f'find . -fls "{outside / "f.ls"}"',
    ):
        reason = _refused(term, command)
        assert "outside the project directory" in reason.lower(), (command, reason)


def test_build_command_prefix_cannot_install_outside(ws, outside):
    """``npm install --prefix <outside>`` writes the tree where you point it.

    Only reachable with the opt-in build commands on; that is exactly the
    configuration where the fence is the last line left.
    """
    term = _term(ws, enable_build_commands=True)
    reason = _refused(term, f'npm install --prefix "{outside / "node"}"')
    assert "outside the project directory" in reason.lower(), reason


# --------------------------------------------------------------------------- (2) no regression


def test_ordinary_inside_work_still_runs(ws):
    """The fence must not start refusing the workspace's own paths."""
    term = _term(ws)
    for command in (
        "git status",
        "git init .",
        "git clone https://github.com/example/repo.git",
        'git clone https://github.com/example/repo.git "vendor/repo"',
        "ls",
        "ls -la .",
        "pytest -q tests",
        "grep -rn hello .",
        'echo "hello world"',
        "pwd",
        "wc -l notes.txt",
    ):
        assert term._is_safe_command(command) is None, command


def test_relative_destination_inside_the_workspace_is_fine(ws):
    term = _term(ws)
    assert term._is_safe_command('git init "sub/dir/repo"') is None
    assert term._is_safe_command("git clone https://example.com/a.git sub") is None


def test_read_heads_keep_their_widened_read(ws, outside, monkeypatch):
    """``ls``/``grep`` of an existing outside path is still a read, not an escape.

    Read scope on: allowed (the reported capability the IM bot needs).
    Read scope off: refused, exactly as before.
    """
    from kairos import data_guard, read_scope
    from kairos.read_scope import ALL_ROOTS

    monkeypatch.setenv("KAIROS_DATA_DIR", str(ws.parent / "data"))
    data_guard.reset_store()
    read_scope.reset_store()
    try:
        term = _term(ws)
        reason = term._is_safe_command(f'ls "{outside}"')
        assert reason and "outside the project directory" in reason.lower()

        read_scope.set_read_scope("wxterm001", read_external=True,
                                  roots=[ALL_ROOTS])
        from kairos.data_guard import use_project

        with use_project("wxterm001"):
            assert term._is_safe_command(f'ls "{outside}"') is None
            assert term._is_safe_command(f'grep -rn x "{outside}"') is None
        # A *nonexistent* outside argument under a read head stays inert:
        # it can only be a pattern or a name, and the scope allowed the read.
        with use_project("wxterm001"):
            assert term._is_safe_command(f'grep -n "x" "{outside / "nope"}"') is None
    finally:
        data_guard.reset_store()
        read_scope.reset_store()


# --------------------------------------------------------------------------- (3) redirects


def test_redirect_and_tee_cannot_write_outside(ws, outside):
    """The shell spellings of the same write are refused before any shell.

    Sandboxed mode runs argv, no shell, and ``>`` is a control token and
    ``tee`` is not an allowed head -- pinned here because these are the forms
    people ask about, and the end-to-end proof is that no file appears.
    """
    term = _term(ws)
    dst = outside / "redirected.txt"
    for command in (
        f'ls > "{dst}"',
        f'ls >> "{dst}"',
        f'ls | tee "{dst}"',
        f'tee "{dst}"',
        f'echo hi > "{dst}"',
    ):
        _refused(term, command)
        res = _run(term, command)
        assert res.success is False, (command, res)
        assert not dst.exists(), (command, "redirect wrote outside the workspace")


def test_write_inside_via_redirect_is_still_refused_in_sandbox(ws):
    """Unchanged contract: no shell in the sandbox, even for an inside target."""
    term = _term(ws)
    _refused(term, "ls > inside.txt")
    assert not (ws / "inside.txt").exists()
