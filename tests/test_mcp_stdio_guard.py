"""A bundled stdio server must survive -- quietly -- when its parent goes away.

Regression for the traceback below, reproduced by closing the parent's read end
of the server's stdout and then asking it for one more reply:

    stdout_writer -> anyio flush -> OSError: [Errno 22] Invalid argument
    ExceptionGroup: unhandled errors in a TaskGroup (1 sub-exception)

Under a windowed EXE that reached module level and PyInstaller showed a modal
"Failed to execute script" dialog, so a normal disconnect looked like a crash.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from kairos import mcp_stdio_guard as guard

REPO = Path(__file__).resolve().parents[1]


def _oserror_from(func_name: str, filename: str, errno_: int = 22) -> OSError:
    """An OSError whose traceback contains a frame named ``func_name``.

    Compiling with an explicit filename is the only way to reproduce the SDK's
    own frame without importing the private transport internals.
    """
    source = f"def {func_name}():\n    raise OSError({errno_}, 'Invalid argument')\n"
    namespace: dict = {}
    exec(compile(source, filename, "exec"), namespace)  # noqa: S102 - fixed source
    try:
        namespace[func_name]()
    except OSError as exc:
        return exc
    raise AssertionError("the helper always raises")


def test_a_wire_write_failure_is_the_peer_leaving():
    exc = _oserror_from("stdout_writer", r"C:\venv\Lib\site-packages\mcp\server\stdio.py")
    assert guard.peer_gone(exc) is True


def test_the_same_errno_from_a_tool_handler_stays_loud():
    exc = _oserror_from("handler", r"C:\repo\kairos\tools\webfetch.py")
    assert guard.peer_gone(exc) is False


@pytest.mark.parametrize("code", sorted(guard.WIRE_GONE_ERRNOS))
def test_every_wire_errno_shape_counts(code):
    exc = _oserror_from("stdout_writer", "/opt/venv/mcp/server/stdio.py", code)
    assert guard.peer_gone(exc) is True


def test_the_windows_and_posix_shapes_are_both_covered():
    # 22 is what a broken pipe actually looks like on Windows (measured against
    # the frozen build); 32 is EPIPE, which is what POSIX gives. Matching only
    # BrokenPipeError would leave the Windows case loud.
    assert 22 in guard.WIRE_GONE_ERRNOS
    assert 32 in guard.WIRE_GONE_ERRNOS


def test_a_group_of_only_disconnects_is_a_disconnect():
    first = _oserror_from("stdout_writer", "/v/mcp/server/stdio.py")
    second = _oserror_from("stdin_reader", "/v/mcp/server/stdio.py")
    assert guard.peer_gone(ExceptionGroup("bg", [first, second])) is True


def test_a_group_carrying_a_real_failure_is_not_swallowed():
    wire = _oserror_from("stdout_writer", "/v/mcp/server/stdio.py")
    real = ValueError("a tool returned nonsense")
    assert guard.peer_gone(ExceptionGroup("bg", [wire, real])) is False


def test_a_quiet_exit_when_the_peer_left(capsys):
    async def server():
        raise ExceptionGroup(
            "bg", [_oserror_from("stdout_writer", "/v/mcp/server/stdio.py")]
        )

    assert guard.run_stdio_server(server, label="test") == 0
    assert capsys.readouterr().err == ""


def test_one_stderr_line_when_something_else_broke(capsys):
    async def server():
        raise RuntimeError("the tools table could not be built")

    assert guard.run_stdio_server(server, label="kairos-code --mcp-serve git") == 1
    err = capsys.readouterr().err
    assert err.startswith("kairos-code --mcp-serve git: ")
    assert "RuntimeError" in err and "tools table" in err
    assert err.count("\n") == 1


def test_describe_walks_nested_groups_to_the_leaves():
    inner = ExceptionGroup("inner", [ValueError("a"), KeyError("b")])
    text = guard.describe(ExceptionGroup("outer", [inner, TypeError("c")]))
    for expected in ("ValueError: a", "KeyError: 'b'", "TypeError: c"):
        assert expected in text


def test_a_normal_run_returns_zero():
    async def server():
        return None

    assert guard.run_stdio_server(server, label="test") == 0


def test_describe_truncates_instead_of_flooding_stderr():
    text = guard.describe(ValueError("x" * 5000), limit=60)
    assert len(text) == 60 and text.endswith("...")


def test_the_frozen_entry_point_never_raises_at_the_bootloader(monkeypatch):
    """``_serve_bundled_mcp`` is the last line of defence under a windowed EXE."""
    import kairos_code_launcher as launcher
    import kairos.mcp_local_servers as local

    async def boom(*_args, **_kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(launcher, "_reattach_std_streams", lambda: True)
    monkeypatch.setattr(local, "_serve_async", boom)
    code = launcher._serve_bundled_mcp(
        ["kairos-code", "--mcp-serve", "git", "--root", "."]
    )
    assert code == 1  # reported on stderr, never raised


# ---------------------------------------------------------------------------
# The real thing: a child process whose parent drops the pipe.
# ---------------------------------------------------------------------------


@pytest.mark.skipif(
    os.environ.get("KAIROS_SKIP_SUBPROCESS_MCP") == "1",
    reason="subprocess MCP smoke disabled by environment",
)
def test_a_server_whose_parent_drops_the_pipe_exits_zero():
    """Spawned exactly the way ``StdioMcpClient`` does -- env and flags included.

    The minimal env plus ``CREATE_NO_WINDOW`` matters: under a plain console
    child the same write succeeds, so a test that skips these reproduces
    nothing. This shape is what failed in production.
    """
    from kairos.mcp_client import child_env
    from kairos.platform_flags import hidden_kwargs

    proc = subprocess.Popen(
        [sys.executable, "-m", "kairos.mcp_local_servers", "--server", "git",
         "--root", str(REPO)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        cwd=str(REPO), env=child_env(), **hidden_kwargs(),
    )
    try:
        assert proc.stdin and proc.stdout

        def rpc(payload: dict) -> None:
            assert proc.stdin
            proc.stdin.write((json.dumps(payload) + "\n").encode())
            proc.stdin.flush()

        rpc({"jsonrpc": "2.0", "id": 1, "method": "initialize",
             "params": {"protocolVersion": "2025-11-25", "capabilities": {},
                        "clientInfo": {"name": "t", "version": "0"}}})
        assert proc.stdout.readline().startswith(b'{"jsonrpc"')
        # A request sent before this notification is dropped instead of
        # answered, so without it nothing is ever written and the pipe never
        # breaks -- the test would pass on broken code.
        rpc({"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}})
        rpc({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
        assert proc.stdout.readline().startswith(b'{"jsonrpc"')

        # The parent vanishes mid-session: its read end of the child's stdout.
        # This is ``StdioMcpClient.close()`` -- drop the transport, then close
        # stdin -- and the reply still in flight is what used to crash.
        proc.stdout.close()
        try:
            rpc({"jsonrpc": "2.0", "id": 3, "method": "tools/list", "params": {}})
        except OSError:
            pass  # the child may already be gone; either way it must be clean
        proc.stdin.close()

        try:
            code = proc.wait(timeout=30)
        except subprocess.TimeoutExpired:
            pytest.fail("the server did not stop after its peer disappeared")
        err = proc.stderr.read() if proc.stderr else b""
        assert code == 0, err.decode("utf-8", "replace")
        assert b"ExceptionGroup" not in err
        assert b"OSError" not in err
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=10)
        for stream in (proc.stdin, proc.stderr):
            try:
                if stream:
                    stream.close()
            except Exception:  # noqa: BLE001
                pass
