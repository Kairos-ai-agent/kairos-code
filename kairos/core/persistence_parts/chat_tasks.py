"""Persistence mixin: durable chat-turn tasks (P1 task lane).

A ``chat_task`` is one user turn promoted out of the synchronous HTTP request.
It survives browser refreshes and process restarts, which is exactly what the
old ``_CHAT_TURN_TASKS`` dict (process memory, one slot per project) could
never do.

The three JSON columns are stored as TEXT and transparently decoded here so
callers only ever see plain dicts/lists.

Reliability contract (2026-11-12 review, findings #2 / #7):

* ``update_chat_task`` performs **read-modify-write inside one transaction**
  and issues a *column-scoped* ``UPDATE`` instead of re-saving the whole row
  through a second connection. Previously the watchdog's progress write and a
  pause's status write could each replace the entire row with a stale copy.
* ``expected_status=`` gives callers a compare-and-swap so two concurrent
  ``resume()`` calls cannot both hand the same parent off to a child turn.
* A status change is checked against ``chat_task_states.ALLOWED_TRANSITIONS``
  before it reaches SQL; illegal transitions are dropped (other patched
  columns still commit) and logged, never silently persisted.
"""
from __future__ import annotations

import json
import logging
import sqlite3
import time
from typing import Any, Dict, List, Optional
from pathlib import Path

from kairos.core.chat_task_states import is_valid_transition
from kairos.core.db_pool import connection

logger = logging.getLogger(__name__)

_JSON_FIELDS = ("attachments", "checkpoint", "progress")
_COLUMNS = (
    "id", "project_id", "status", "message", "attachments", "voice_mode",
    "result", "error", "checkpoint", "progress", "heartbeat_at",
    "created_at", "updated_at", "parent_task_id", "client_request_id",
)


def _decode(row: Optional[sqlite3.Row]) -> Optional[Dict[str, Any]]:
    if row is None:
        return None
    rec = dict(row)
    for field in _JSON_FIELDS:
        raw = rec.get(field)
        if isinstance(raw, str) and raw:
            try:
                rec[field] = json.loads(raw)
            except (TypeError, ValueError):
                rec[field] = {} if field != "attachments" else []
        elif not raw:
            rec[field] = {} if field != "attachments" else []
    return rec


def _sql_value(col: str, value: Any) -> Any:
    """One column's SQLite value (JSON columns are encoded exactly once)."""
    if col not in _JSON_FIELDS:
        return value
    if value is None:
        value = [] if col == "attachments" else {}
    return value if isinstance(value, str) else \
        json.dumps(value, ensure_ascii=False)


class ChatTaskStoreMixin:
    # Assigned by ``Persistence.__init__``.
    db_path: Path

    def save_chat_task(self, rec: Dict[str, Any]) -> None:
        """Insert or replace a whole task record (``INSERT OR REPLACE``)."""
        row = dict(rec)
        now = time.time()
        row.setdefault("created_at", now)
        row["updated_at"] = now
        values = tuple(
            _sql_value(col, row.get(col, "" if col != "heartbeat_at" else 0.0))
            for col in _COLUMNS)
        placeholders = ",".join("?" * len(_COLUMNS))
        with connection(self.db_path) as conn:
            if row.get("client_request_id"):
                # P1-8: a keyed submission must let the (project, key) UNIQUE
                # index raise on collision. INSERT OR REPLACE would silently
                # delete the original row and hide the duplicate instead.
                conn.execute(
                    "INSERT INTO chat_tasks (%s) VALUES (%s)"
                    % (",".join(_COLUMNS), placeholders), values)
            else:
                conn.execute(
                    "INSERT OR REPLACE INTO chat_tasks (%s) VALUES (%s)"
                    % (",".join(_COLUMNS), placeholders), values)

    def update_chat_task(self, task_id: str, *, expected_status: Optional[str] = None,
                         allow_status_override: bool = False,
                         **patch: Any) -> Optional[Dict[str, Any]]:
        """Merge ``patch`` into a task atomically, returning the fresh record.

        ``expected_status`` is a compare-and-swap guard: when the row's status
        differs the write is refused (``None``) so concurrent callers cannot
        both claim the same handoff. Only columns present in ``patch`` are
        written — a heartbeat update can no longer clobber a checkpoint saved
        by another writer a millisecond earlier.

        An illegal status transition also returns ``None`` (the whole patch is
        refused, not just the status column). ``allow_status_override`` is the
        narrow exception used by ``resume()``'s compensating rollback, which
        must be able to put a claimed parent back after a failed submit.
        """
        with connection(self.db_path) as conn:
            previous_factory = conn.row_factory
            try:
                conn.row_factory = sqlite3.Row
                current = _decode(conn.execute(
                    "SELECT * FROM chat_tasks WHERE id = ?",
                    (task_id,)).fetchone())
                if current is None:
                    return None
                if expected_status is not None and \
                        current.get("status") != expected_status:
                    logger.debug("chat task %s CAS refused: expected %s, got %s",
                                 task_id, expected_status, current.get("status"))
                    return None
                patch = dict(patch)
                requested = patch.get("status")
                if requested is not None and not allow_status_override and \
                        not is_valid_transition(
                            str(current.get("status") or ""), str(requested)):
                    # Refuse the WHOLE write. Dropping only the status column
                    # still let a stray caller rewrite a terminal row's
                    # result/checkpoint/error, which is the same corruption in
                    # slower motion.
                    logger.warning(
                        "chat task %s: illegal transition %s -> %s rejected",
                        task_id, current.get("status"), requested)
                    return None
                merged = {**current, **patch}
                merged["updated_at"] = time.time()
                # Column-scoped UPDATE: unmentioned columns keep whatever the
                # other writer just committed, no full-row replacement.
                cols = [c for c in _COLUMNS if c in patch or c == "updated_at"]
                values = [_sql_value(c, merged.get(c)) for c in cols]
                # SQL-level CAS: the Python check above narrows the race, but
                # only the WHERE clause makes it atomic across processes
                # (P2-8 / P1-8). A concurrent writer that changed the status
                # between SELECT and UPDATE makes rowcount 0 → refuse.
                where = "id = ?"
                params: List[Any] = [*values, task_id]
                if expected_status is not None:
                    where += " AND status = ?"
                    params.append(expected_status)
                cur = conn.execute(
                    "UPDATE chat_tasks SET %s WHERE %s"
                    % (", ".join("%s = ?" % c for c in cols), where),
                    tuple(params))
                if cur.rowcount != 1:
                    logger.debug("chat task %s CAS write lost (rowcount=%s)",
                                 task_id, cur.rowcount)
                    return None
                return merged
            finally:
                conn.row_factory = previous_factory

    def load_chat_task(self, task_id: str) -> Optional[Dict[str, Any]]:
        with connection(self.db_path) as conn:
            previous_factory = conn.row_factory
            try:
                conn.row_factory = sqlite3.Row
                return _decode(conn.execute(
                    "SELECT * FROM chat_tasks WHERE id = ?",
                    (task_id,)).fetchone())
            finally:
                conn.row_factory = previous_factory

    def find_chat_task_by_request_id(self, project_id: str,
                                     client_request_id: str
                                     ) -> Optional[Dict[str, Any]]:
        """P1-8: the existing task for a (project, client_request_id) pair.

        Empty keys never match: anonymous submissions must not collide.
        """
        if not client_request_id:
            return None
        with connection(self.db_path) as conn:
            previous_factory = conn.row_factory
            try:
                conn.row_factory = sqlite3.Row
                return _decode(conn.execute(
                    "SELECT * FROM chat_tasks WHERE project_id = ? "
                    "AND client_request_id = ? ORDER BY created_at DESC LIMIT 1",
                    (project_id, client_request_id)).fetchone())
            finally:
                conn.row_factory = previous_factory

    def list_chat_tasks(self, project_id: str, *, active_only: bool = False,
                        limit: int = 50) -> List[Dict[str, Any]]:
        """Newest-first task list for one project.

        ``active_only`` keeps the states the UI must offer to resume after a
        refresh: queued / running / paused / cancelled-by-idle.
        """
        sql = "SELECT * FROM chat_tasks WHERE project_id = ?"
        params: List[Any] = [project_id]
        if active_only:
            sql += " AND status IN ('queued','running','paused')"
        sql += " ORDER BY created_at DESC, id DESC LIMIT ?"
        params.append(max(1, int(limit)))
        with connection(self.db_path) as conn:
            previous_factory = conn.row_factory
            try:
                conn.row_factory = sqlite3.Row
                rows = conn.execute(sql, tuple(params)).fetchall()
            finally:
                conn.row_factory = previous_factory
        # _decode is Optional on sqlite rows that should never be None;
        # filter so the declared return type stays honest.
        return [rec for r in rows if (rec := _decode(r)) is not None]

    def list_chat_tasks_by_status(self, statuses, limit: int = 500
                                 ) -> List[Dict[str, Any]]:
        """Cross-project lookup used by startup reconciliation."""
        if not statuses:
            return []
        placeholders = ",".join("?" * len(statuses))
        sql = ("SELECT * FROM chat_tasks WHERE status IN (%s) "
               "ORDER BY created_at ASC LIMIT ?" % placeholders)
        params: List[Any] = [*statuses, max(1, int(limit))]
        with connection(self.db_path) as conn:
            previous_factory = conn.row_factory
            try:
                conn.row_factory = sqlite3.Row
                rows = conn.execute(sql, tuple(params)).fetchall()
            finally:
                conn.row_factory = previous_factory
        # _decode is Optional on sqlite rows that should never be None;
        # filter so the declared return type stays honest.
        return [rec for r in rows if (rec := _decode(r)) is not None]

    def list_chat_tasks_since(self, statuses, since: float,
                              limit: int = 20) -> List[Dict[str, Any]]:
        """Newest-first cross-project tasks retired at/after ``since``.

        Used for rows the pill lists but that are already finished — a failed
        task is still days of work. Ordered by the moment it stopped
        (``updated_at``), not by creation, because a task that ran for hours
        must not look older than a task that died in a second.
        """
        if not statuses:
            return []
        placeholders = ",".join("?" * len(statuses))
        sql = ("SELECT * FROM chat_tasks WHERE status IN (%s) "
               "AND COALESCE(updated_at, created_at, 0) >= ? "
               "ORDER BY COALESCE(updated_at, created_at, 0) DESC LIMIT ?"
               % placeholders)
        params: List[Any] = [*statuses, float(since), max(1, int(limit))]
        with connection(self.db_path) as conn:
            previous_factory = conn.row_factory
            try:
                conn.row_factory = sqlite3.Row
                rows = conn.execute(sql, tuple(params)).fetchall()
            finally:
                conn.row_factory = previous_factory
        # _decode is Optional on sqlite rows that should never be None;
        # filter so the declared return type stays honest.
        return [rec for r in rows if (rec := _decode(r)) is not None]
