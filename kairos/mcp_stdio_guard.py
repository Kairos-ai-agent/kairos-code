"""A stdio server must exit quietly when the process on the other end goes away.

The MCP SDK writes every reply through ``stdout_writer`` and flushes it. When
the parent drops its read end of that pipe -- it exits, closes the transport, or
restarts the server registry while a reply is in flight -- the flush fails and
takes the TaskGroup down with it::

    stdout_writer -> anyio flush -> OSError: [Errno 22] Invalid argument
    ExceptionGroup: unhandled errors in a TaskGroup (1 sub-exception)

Two properties make that failure worse than it sounds:

* On Windows a pipe whose read end is closed surfaces as **EINVAL (22)**, not
  ``BrokenPipeError``, so a handler that only catches EPIPE does not fire. This
  was measured, not assumed: closing the parent's read end and then asking for
  one more ``tools/list`` reproduces the traceback byte for byte.
* Under a windowed (``console=False``) EXE the exception reaches module level,
  and PyInstaller answers with a modal "Failed to execute script" dialog on the
  user's desktop -- for what is really an ordinary disconnect.

:func:`run_stdio_server` closes both holes: a classified disconnect returns 0
with no output, and anything else is reported as one stderr line the parent
already captures, so no exception ever reaches the bootloader.
"""
from __future__ import annotations

import asyncio
import errno
import logging
import sys
from typing import Any, Callable, Coroutine, Iterable, List

logger = logging.getLogger(__name__)

#: Errnos a dying peer produces. ``EINVAL``/``EBADF`` are Windows-specific
#: shapes of "the pipe is gone"; ``EPIPE``/``ESHUTDOWN`` are the POSIX ones.
WIRE_GONE_ERRNOS = frozenset(
    code for code in (
        getattr(errno, name, None)
        for name in ("EPIPE", "EINVAL", "EBADF", "ENOTCONN", "ECONNRESET", "ESHUTDOWN")
    ) if code is not None
)

#: Frames the SDK raises from when the *wire itself* fails. A tool handler that
#: happens to raise ``OSError(22)`` is a real bug and must stay loud, so the
#: errno alone is not enough -- the failure has to come from the transport.
_TRANSPORT_FRAMES = frozenset({
    "stdout_writer", "stdin_reader", "stdio_server",
})


def _raised_by_transport(exc: BaseException) -> bool:
    """True when ``exc`` originated in the stdio transport's own reader/writer."""
    tb = exc.__traceback__
    while tb is not None:
        code = tb.tb_frame.f_code
        if code.co_name in _TRANSPORT_FRAMES and code.co_filename.replace("\\", "/").endswith(
            "mcp/server/stdio.py"
        ):
            return True
        tb = tb.tb_next
    return False


def _children(exc: BaseException) -> List[BaseException]:
    kids = getattr(exc, "exceptions", None)
    return list(kids) if kids else []


def peer_gone(exc: BaseException) -> bool:
    """True when ``exc`` means "nobody is listening any more", nothing more.

    Groups count only when *every* member is a disconnect: a group that also
    carries a real failure must not be swallowed.
    """
    kids = _children(exc)
    if kids:
        return all(peer_gone(kid) for kid in kids)
    if not isinstance(exc, OSError) or exc.errno not in WIRE_GONE_ERRNOS:
        return False
    return _raised_by_transport(exc)


def _leaves(exc: BaseException) -> Iterable[BaseException]:
    kids = _children(exc)
    if not kids:
        yield exc
        return
    for kid in kids:
        yield from _leaves(kid)


def describe(exc: BaseException, limit: int = 400) -> str:
    """One line naming every leaf failure, for the parent's captured stderr."""
    text = " | ".join(f"{type(leaf).__name__}: {leaf}" for leaf in _leaves(exc))
    return text if len(text) <= limit else text[: limit - 3] + "..."


def run_stdio_server(
    factory: Callable[[], Coroutine[Any, Any, None]], *, label: str = "stdio server"
) -> int:
    """Run an MCP server coroutine and turn its exit into an exit code.

    0 -- the peer left, or the run finished normally (both are healthy).
    1 -- something else failed; one stderr line names it for the parent.
    """
    try:
        asyncio.run(factory())
    except (KeyboardInterrupt, SystemExit):
        raise
    except BaseException as exc:  # noqa: BLE001 - classified immediately below
        if peer_gone(exc):
            return 0
        try:
            sys.stderr.write(f"{label}: {describe(exc)}\n")
            sys.stderr.flush()
        except Exception as exc:  # noqa: BLE001 - a dead stderr must not re-raise
            # stderr is unbuffered-to-the-void on a windowed build that lost its
            # pipe; there is nowhere left to report, but the failure is logged
            # for the case where a console did exist.
            logger.debug("stdio server %s: could not report the failure: %s",
                         label, exc)
        return 1
    return 0
