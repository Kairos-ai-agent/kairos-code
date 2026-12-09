"""Persistence mixin: the durable part of an agent's chat memory.

The raw conversation lives in ``messages`` and is replayed into a fresh
agent. The *running summary* of turns that were already compacted out of
the token window used to exist only in RAM, so a backend restart made the
agent forget decisions the user could still see in the thread. This tiny
store keeps that summary next to the thread it belongs to.
"""
from __future__ import annotations

import time
from pathlib import Path
from typing import Any, Dict, Optional

from kairos.core.db_pool import connection


class AgentMemoryStoreMixin:
    db_path: Path

    def save_agent_memory(self, agent_id: str, summary: str,
                          project_id: str = "") -> None:
        """Upsert one agent's running summary. Best effort at call sites."""
        if not agent_id:
            return
        with connection(self.db_path) as conn:
            conn.execute(
                "INSERT OR REPLACE INTO agent_memory "
                "(agent_id, project_id, summary, updated_at) VALUES (?, ?, ?, ?)",
                (str(agent_id), str(project_id or ""), str(summary or ""),
                 time.time()),
            )

    def load_agent_memory(self, agent_id: str) -> Optional[Dict[str, Any]]:
        """Return the stored row, or ``None`` when this agent has none."""
        if not agent_id:
            return None
        with connection(self.db_path) as conn:
            import sqlite3

            conn.row_factory = sqlite3.Row
            row = conn.execute(
                "SELECT agent_id, project_id, summary, updated_at "
                "FROM agent_memory WHERE agent_id = ?",
                (str(agent_id),),
            ).fetchone()
            return dict(row) if row is not None else None
