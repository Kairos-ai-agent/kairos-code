"""P1-8 task submission idempotency + SQL-level conditional UPDATE."""
from __future__ import annotations

import asyncio
import sqlite3
import time
from pathlib import Path

import pytest

from kairos.chat_tasks import ChatTaskService, set_service
from kairos.core.persistence import Persistence


class FakeBus:
    def __init__(self):
        self.events = []
        self._listeners = {}
        self._n = 0

    def add_listener(self, fn):
        self._n += 1
        self._listeners[self._n] = fn
        return self._n

    def remove_listener(self, token):
        self._listeners.pop(token, None)

    async def publish(self, msg):
        self.events.append(msg)
        for fn in list(self._listeners.values()):
            res = fn(msg)
            if asyncio.iscoroutine(res):
                await res


class FakeOrch:
    def __init__(self, db):
        self._db = db
        self.message_bus = FakeBus()


@pytest.fixture
def env(tmp_path, monkeypatch):
    db = Persistence(Path(tmp_path) / "chat.db")
    svc = ChatTaskService(orch_getter=lambda: FakeOrch(db))
    set_service(svc)
    monkeypatch.setenv("KAIROS_CHAT_TASK_IDLE_S", "0")
    calls = []

    async def slow_impl(project_id, request):
        calls.append(project_id)
        await asyncio.sleep(30)

    import api.routes.projects as projects
    monkeypatch.setattr(projects, "_chat_turn_impl", slow_impl)
    yield svc, db, calls
    for rt in list(svc._runtime.values()):
        if rt.task is not None and not rt.task.done():
            rt.task.cancel()
    set_service(None)


def run(coro):
    return asyncio.run(coro)


# ---------------------------------------------------------------------------
# persistence layer
# ---------------------------------------------------------------------------

def test_persistence_unique_key_and_lookup(tmp_path):
    db = Persistence(Path(tmp_path) / "chat.db")
    now = time.time()
    db.save_chat_task({
        "id": "ct-1", "project_id": "p1", "status": "queued",
        "message": "first", "client_request_id": "key-1",
        "heartbeat_at": now,
    })
    found = db.find_chat_task_by_request_id("p1", "key-1")
    assert found is not None and found["id"] == "ct-1"
    assert db.find_chat_task_by_request_id("p2", "key-1") is None
    assert db.find_chat_task_by_request_id("p1", "") is None

    # The UNIQUE INDEX rejects a second row with the same (project, key).
    with pytest.raises(sqlite3.IntegrityError):
        db.save_chat_task({
            "id": "ct-2", "project_id": "p1", "status": "queued",
            "message": "duplicate", "client_request_id": "key-1",
            "heartbeat_at": now,
        })
    # Different key in the same project, or same key in another, are fine.
    db.save_chat_task({
        "id": "ct-3", "project_id": "p1", "status": "queued",
        "message": "other", "client_request_id": "key-2", "heartbeat_at": now,
    })
    db.save_chat_task({
        "id": "ct-4", "project_id": "p2", "status": "queued",
        "message": "other project", "client_request_id": "key-1",
        "heartbeat_at": now,
    })


def test_persistence_migration_adds_column_to_legacy_db(tmp_path):
    """An old chat_tasks table gains the column without data loss."""
    path = Path(tmp_path) / "legacy.db"
    with sqlite3.connect(path) as conn:
        conn.execute(
            "CREATE TABLE chat_tasks (id TEXT PRIMARY KEY, "
            "project_id TEXT, status TEXT, message TEXT, "
            "attachments TEXT, voice_mode TEXT, result TEXT, error TEXT, "
            "checkpoint TEXT, progress TEXT, heartbeat_at REAL, "
            "created_at REAL, updated_at REAL, parent_task_id TEXT)"
        )
        conn.execute(
            "INSERT INTO chat_tasks (id, project_id, status, message) "
            "VALUES ('old-1', 'p1', 'succeeded', 'legacy work')"
        )
    db = Persistence(path)
    rec = db.load_chat_task("old-1")
    assert rec["message"] == "legacy work"
    assert rec["client_request_id"] == ""
    # New writes now go through the unique index too.
    db.save_chat_task({"id": "new-1", "project_id": "p1", "status": "queued",
                       "message": "x", "client_request_id": "k", "heartbeat_at": 0})


def test_conditional_update_rejects_stale_cas(tmp_path):
    db = Persistence(Path(tmp_path) / "chat.db")
    db.save_chat_task({"id": "ct-cas", "project_id": "p1", "status": "paused",
                       "message": "m", "heartbeat_at": 0})
    fresh = db.update_chat_task("ct-cas", expected_status="paused",
                                status="running")
    assert fresh is not None and fresh["status"] == "running"
    # A second writer still believing it is "paused" must lose the CAS.
    stale = db.update_chat_task("ct-cas", expected_status="paused",
                                status="succeeded")
    assert stale is None
    assert db.load_chat_task("ct-cas")["status"] == "running"


# ---------------------------------------------------------------------------
# service layer: duplicate submit returns the existing task, no new run
# ---------------------------------------------------------------------------

def test_duplicate_submit_returns_same_task_without_new_run(env):
    svc, db, calls = env

    async def main():
        first = await svc.submit("p1", "写代码", client_request_id="req-42")
        await asyncio.sleep(0)  # let the turn task start
        second = await svc.submit("p1", "写代码", client_request_id="req-42")
        # Snapshot while the loop is alive: _run() pops _runtime on teardown.
        return first, second, len(svc._runtime)

    first, second, runtime_size = run(main())
    assert first["id"] == second["id"]
    assert len(calls) == 1  # exactly one LLM turn was started
    assert runtime_size == 1


def test_different_keys_produce_different_tasks(env):
    svc, db, calls = env

    async def main():
        a = await svc.submit("p1", "a", client_request_id="k1")
        b = await svc.submit("p1", "b", client_request_id="k2")
        return a, b

    a, b = run(main())
    assert a["id"] != b["id"]
    assert len(calls) == 2


# ---------------------------------------------------------------------------
# API layer: body field + Idempotency-Key header
# ---------------------------------------------------------------------------

def test_api_idempotent_submit_via_body(env):
    from api.routes.chat_tasks import SubmitTaskRequest, submit_chat_task

    async def main():
        req = SubmitTaskRequest(message="写报告", client_request_id="api-key")
        one = await submit_chat_task("p1", req)
        two = await submit_chat_task("p1", req)
        return one, two

    one, two = run(main())
    assert one["accepted"] and two["accepted"]
    assert one["task"]["id"] == two["task"]["id"]


def test_api_idempotent_submit_via_header(env):
    from api.routes.chat_tasks import SubmitTaskRequest, submit_chat_task

    async def main():
        req = SubmitTaskRequest(message="写报告")
        one = await submit_chat_task("p1", req, idempotency_key="header-key")
        two = await submit_chat_task("p1", req, idempotency_key="header-key")
        return one, two

    one, two = run(main())
    assert one["task"]["id"] == two["task"]["id"]


def test_api_daily_cap_refuses_submit(env, monkeypatch):
    from fastapi import HTTPException

    from api.routes.chat_tasks import SubmitTaskRequest, submit_chat_task
    from kairos import cost

    def refuse():
        raise cost.DailyBudgetExceeded(11.0, 10.0)

    monkeypatch.setattr(cost, "enforce_daily_budget", refuse)

    async def main():
        return await submit_chat_task("p1", SubmitTaskRequest(message="x"))

    with pytest.raises(HTTPException) as exc:
        run(main())
    assert exc.value.status_code == 503
    assert "daily cost budget" in exc.value.detail
