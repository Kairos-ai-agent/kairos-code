"""Process-wide SQLite connections shared by the persistence mixins.

``sqlite3.Connection`` used as a context manager only commits / rolls back —
it never closes. The DAO methods used to open their own connection that way,
so every call leaked a connection (until GC) and paid the open cost again.
``connection()`` hands out a cached, thread-safe connection that is reused
across all DAOs pointing at the same database and is closed explicitly at
shutdown.

The context manager mirrors the old ``with sqlite3.connect(...) as conn``
semantics: commit on a clean exit, rollback + re-raise on an exception. The
connection itself is *not* closed on exit so it can be reused. A per-path
``RLock`` serialises access (the connection is opened with
``check_same_thread=False`` so cross-thread callers are safe), and nested
``connection()`` uses share a single transaction — only the outermost one
commits.
"""
from __future__ import annotations

import logging
import sqlite3
import threading
from contextlib import contextmanager
from typing import Dict, Iterator, Optional

logger = logging.getLogger(__name__)


class _PooledConnection:
    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn
        self.lock = threading.RLock()
        self.depth = 0


_registry_lock = threading.Lock()
_pool: Dict[str, _PooledConnection] = {}


def _get(db_path) -> _PooledConnection:
    key = str(db_path)
    with _registry_lock:
        entry = _pool.get(key)
        if entry is None:
            # One long-lived connection per database file. RLock serialises
            # its use, so disabling the same-thread check is safe here.
            conn = sqlite3.connect(db_path, check_same_thread=False)
            entry = _PooledConnection(conn)
            _pool[key] = entry
        return entry


@contextmanager
def connection(db_path) -> Iterator[sqlite3.Connection]:
    """Yield the shared connection for ``db_path``.

    ``row_factory`` is reset on entry and exit so a DAO that opts into
    ``sqlite3.Row`` cannot leak that state into the next caller sharing the
    same connection.
    """
    entry = _get(db_path)
    entry.lock.acquire()
    outermost = entry.depth == 0
    entry.depth += 1
    try:
        if outermost:
            entry.conn.row_factory = None
        yield entry.conn
    except BaseException:
        if outermost:
            entry.conn.rollback()
        raise
    else:
        if outermost:
            entry.conn.commit()
    finally:
        entry.depth -= 1
        if outermost:
            entry.conn.row_factory = None
        entry.lock.release()


def shutdown(db_path: Optional[object] = None) -> None:
    """Close cached connections — all of them, or just ``db_path``.

    Intended for process shutdown / tests that want a clean slate; callers
    still holding a connection should not use it afterwards.
    """
    key = None if db_path is None else str(db_path)
    with _registry_lock:
        targets = [k for k in _pool if key is None or k == key]
        for k in targets:
            entry = _pool.pop(k, None)
            if entry is None:
                continue
            try:
                entry.conn.close()
            except Exception as exc:
                logger.debug("db_pool: close failed for %s: %s", k, exc)


# Backwards-friendly alias for callers that think in terms of "close all".
close_all = shutdown

__all__ = ["connection", "shutdown", "close_all"]
