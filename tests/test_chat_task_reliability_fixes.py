"""2026-11-12 review, batches 1+2: durable task state reliability.

Each test names the finding it guards. Uses the real SQLite persistence layer
and a fake orchestrator/bus, exactly like ``test_chat_tasks.py``, so a broken
transaction or a lost CAS shows up as a real row / real child task rather than
as a mock that happens to agree with the implementation.
"""
from __future__ import annotations

import asyncio
import json
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from kairos import chat_tasks as ct
from kairos import cost
from kairos.chat_tasks import ChatTaskService, TASK_LANE, set_service
from kairos.core.chat_task_states import (
    CANCELLED, FAILED, HUMAN_ACTION_KINDS, PAUSED, QUEUED, RESUMED, RUNNING,
    SUCCEEDED, failure_action, is_valid_transition,
)
from kairos.core.persistence import Persistence
from kairos.llm import live_calls


class FakeBus:
    def __init__(self):
        self.events = []
        self._listeners = {}
        self._counter = 0

    def add_listener(self, fn):
        self._counter += 1
        self._listeners[self._counter] = fn
        return self._counter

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
    orch = FakeOrch(db)
    svc = ChatTaskService(orch_getter=lambda: orch)
    set_service(svc)
    monkeypatch.setenv("KAIROS_CHAT_TASK_IDLE_S", "0")
    yield svc, orch, db, monkeypatch
    set_service(None)


def run(coro):
    return asyncio.run(coro)


def paused_row(db, task_id="ct-parent", **extra):
    rec = {
        "id": task_id, "project_id": "p1", "status": PAUSED,
        "message": "继续做没做完的活", "attachments": [],
        "checkpoint": {"reason": "network", "steps": [{"tool": "terminal"}]},
        "progress": {"steps": 1}, "heartbeat_at": time.time(),
        "parent_task_id": "",
    }
    rec.update(extra)
    db.save_chat_task(rec)
    return rec


# ---------------------------------------------------------------------------
# Finding #2 / #7 — persistence: one transaction, column-scoped, CAS, whitelist
# ---------------------------------------------------------------------------
def test_column_scoped_update_never_clobbers_another_writers_fields(tmp_path):
    db = Persistence(Path(tmp_path) / "chat.db")
    paused_row(db)
    db.update_chat_task("ct-parent", checkpoint={"steps": [{"tool": "file_read"}]},
                        error="")
    db.update_chat_task("ct-parent", progress={"steps": 7, "last_tool": "grep"})
    fresh = db.load_chat_task("ct-parent")
    assert fresh["checkpoint"]["steps"] == [{"tool": "file_read"}]
    assert fresh["progress"]["steps"] == 7
    assert fresh["status"] == PAUSED  # untouched columns keep their value


def test_two_threads_writing_different_columns_both_survive(tmp_path):
    """The old implementation read in one connection, then REPLACE'd the whole
    row in another — two writers each erased the other's fields."""
    db = Persistence(Path(tmp_path) / "chat.db")
    paused_row(db)

    def checkpoint_writer():
        for i in range(12):
            db.update_chat_task("ct-parent", checkpoint={"seq": i})

    def progress_writer():
        for i in range(12):
            db.update_chat_task("ct-parent", progress={"steps": i})

    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(lambda fn: fn(), [checkpoint_writer, progress_writer]))
    fresh = db.load_chat_task("ct-parent")
    assert isinstance(fresh["checkpoint"].get("seq"), int)
    assert isinstance(fresh["progress"].get("steps"), int)
    assert "seq" in fresh["checkpoint"] and "steps" in fresh["progress"]


def test_cas_refuses_the_second_claim(env):
    _, _, db, _ = env
    paused_row(db)
    first = db.update_chat_task(
        "ct-parent", status=RESUMED, expected_status=PAUSED)
    assert first is not None and first["status"] == RESUMED
    second = db.update_chat_task(
        "ct-parent", status=RESUMED, expected_status=PAUSED)
    assert second is None
    assert db.load_chat_task("ct-parent")["status"] == RESUMED


def test_illegal_transition_refuses_the_whole_write(env):
    """A stray caller must not rewrite a terminal row's other columns."""
    _, _, db, _ = env
    paused_row(db, status=SUCCEEDED)
    result = db.update_chat_task(
        "ct-parent", status=CANCELLED, error="late cancel")
    assert result is None
    assert db.load_chat_task("ct-parent")["status"] == SUCCEEDED
    assert db.load_chat_task("ct-parent")["error"] == ""


def test_state_machine_never_reopens_a_terminal_row():
    assert is_valid_transition(PAUSED, RESUMED)
    assert is_valid_transition(FAILED, RESUMED)
    assert not is_valid_transition(RESUMED, RUNNING)
    assert not is_valid_transition(SUCCEEDED, QUEUED)
    assert is_valid_transition(RUNNING, RUNNING)  # idempotent heartbeat write


def test_cancel_leaves_a_terminal_task_alone(env):
    svc, orch, db, _ = env
    paused_row(db, status=SUCCEEDED)

    async def main():
        rec = await svc.cancel("ct-parent")
        assert rec["status"] == SUCCEEDED

    run(main())
    assert db.load_chat_task("ct-parent")["status"] == SUCCEEDED
    assert not any(m.topic == ct.TOPIC_CANCELLED for m in orch.message_bus.events)


def test_two_concurrent_resumes_create_exactly_one_child(env, monkeypatch):
    svc, orch, db, _ = env
    paused_row(db)

    async def noop_turn(task_id):
        return None

    svc._run = noop_turn  # keep the child's asyncio.Task out of the DB

    async def main():
        return await asyncio.gather(
            svc.resume("ct-parent"), svc.resume("ct-parent"),
            return_exceptions=True)

    results = run(main())
    children = [r for r in results if isinstance(r, dict)]
    errors = [r for r in results if isinstance(r, BaseException)]
    assert len(children) == 1, results
    assert len(errors) == 1 and isinstance(errors[0], ValueError)
    kids = [r for r in db.list_chat_tasks("p1")
            if r.get("parent_task_id") == "ct-parent"]
    assert len(kids) == 1
    assert db.load_chat_task("ct-parent")["status"] == RESUMED


def test_failed_submit_hands_the_parent_back(env, monkeypatch):
    """A compensating write must not leave the parent stranded as RESUMED."""
    svc, _, db, _ = env
    paused_row(db)

    async def boom_submit(*args, **kwargs):
        raise RuntimeError("submit exploded")

    svc.submit = boom_submit

    async def main():
        with pytest.raises(RuntimeError):
            await svc.resume("ct-parent")

    run(main())
    assert db.load_chat_task("ct-parent")["status"] == PAUSED


# ---------------------------------------------------------------------------
# Finding #8 — full failure classification, persisted
# ---------------------------------------------------------------------------
def test_classify_failure_keeps_the_providers_real_verdict():
    assert ct.classify_failure(
        RuntimeError("Error code: 401 - invalid api key")) == "auth"
    assert ct.classify_failure(
        RuntimeError("Connection error.")) == "network"
    assert failure_action("auth") == "manual"
    assert failure_action("network") == "retry"


def test_chain_deadline_is_manual_not_a_retry():
    """A chain that spent its total budget cannot be retried into existence.

    ``chain_deadline`` was unlisted, so ``failure_action()`` said "terminal"
    and the pause fell back to kind ``timeout`` — which is *retryable*. The UI
    therefore offered a retry for the one pause that must never be retried
    (re-entering the chain expires it again immediately).
    """
    assert "chain_deadline" in HUMAN_ACTION_KINDS
    assert failure_action("chain_deadline") == "manual"
    assert failure_action("chain_deadline") != failure_action("timeout")


def test_failed_turn_persists_kind_action_and_emits_them(env, monkeypatch):
    import api.routes.projects as projects

    svc, orch, db, mp = env
    mp.setattr(ct, "auto_resume_enabled", lambda: False)

    async def boom(project_id, request):
        raise RuntimeError("Error code: 401 - invalid api key")

    mp.setattr(projects, "_chat_turn_impl", boom)

    async def main():
        rec = await svc.submit("p1", "会失败的任务")
        task = svc._runtime[rec["id"]].task
        try:
            await task
        except asyncio.CancelledError:
            pass
        return rec

    rec = run(main())
    fresh = db.load_chat_task(rec["id"])
    assert fresh["status"] == FAILED
    assert fresh["checkpoint"]["failure_kind"] == "auth"
    assert fresh["checkpoint"]["failure_action"] == "manual"
    failed_events = [m for m in orch.message_bus.events
                     if m.topic == ct.TOPIC_FAILED]
    assert failed_events
    assert failed_events[-1].metadata["failure_action"] == "manual"


# ---------------------------------------------------------------------------
# Finding #9 — the bubble must not promise a retry the scheduler refused
# ---------------------------------------------------------------------------
def test_retry_slots_and_pause_text_agree(env, monkeypatch):
    assert ct.retry_slots_left({"auto_resumed": 0}) == 2
    assert ct.retry_slots_left({"auto_resumed": 2}) == 0
    monkeypatch.setattr(ct, "auto_resume_enabled", lambda: False)
    assert ct.retry_slots_left({"auto_resumed": 0}) == 0

    assert "稍后自动重试" in ct.ChatTaskService._pause_message(
        "network", [], 2)
    exhausted = ct.ChatTaskService._pause_message("network", [], 0)
    assert "稍后自动重试" not in exhausted
    assert "可点击继续" in exhausted


# ---------------------------------------------------------------------------
# Cost accounting (user decision: accumulate and show, never auto-pause)
# ---------------------------------------------------------------------------
def test_usage_is_attributed_per_task_and_never_double_counted(monkeypatch):
    cost.clear_buffer()
    # Keep the ledger in memory only; a unit test must not append to the real
    # cost.jsonl in the data directory.
    monkeypatch.setattr(cost, "_get_log_path", lambda: None)
    token = TASK_LANE.set("ct-a")
    try:
        cost.record_entry("m", prompt_tokens=100, completion_tokens=20,
                          cost_usd=0.5)
        cost.record_entry("m", prompt_tokens=10, completion_tokens=5,
                          cost_usd=0.25)
    finally:
        TASK_LANE.reset(token)
    other = TASK_LANE.set("ct-b")
    try:
        cost.record_entry("m", prompt_tokens=999, completion_tokens=999,
                          cost_usd=9.0)
    finally:
        TASK_LANE.reset(other)

    rt = ct._Runtime(started_wall=time.time() - 60)
    rt.collect_usage("ct-a")
    assert rt.usage["calls"] == 2
    assert rt.usage["tokens"] == 135
    assert round(rt.usage["cost_usd"], 2) == 0.75
    rt.collect_usage("ct-a")  # second tick must not count them again
    assert rt.usage["calls"] == 2
    assert "0.75" in ct._usage_suffix(rt.usage)


def test_usage_crosses_a_resume_and_is_never_a_cap(env):
    svc, _, db, _ = env
    inherited = {"cost_usd": 1.25, "tokens": 4200, "calls": 3}
    paused_row(db, checkpoint={
        "reason": "network", "usage": inherited,
        "steps": [{"tool": "terminal"}]})

    async def noop_turn(task_id):
        return None

    svc._run = noop_turn

    async def main():
        return await svc.resume("ct-parent")

    child = run(main())
    assert db.load_chat_task(child["id"])["checkpoint"]["usage"] == inherited
    assert svc._runtime[child["id"]].usage["tokens"] == 4200
    # No budget ceiling: a large inherited total must not change the status.
    assert db.load_chat_task(child["id"])["status"] == QUEUED


# ---------------------------------------------------------------------------
# Finding #4 — long prefill is not a silent stream
# ---------------------------------------------------------------------------
def test_no_first_token_wait_uses_the_whole_call_budget(monkeypatch):
    row = {
        "id": 1, "provider": "openai", "model": "m", "lane": "task",
        "kind": "streaming", "task_id": "ct-a",
        "phase": live_calls.WAITING_FIRST_TOKEN,
        "elapsed_s": 200.0, "silent_s": 200.0, "phase_s": 200.0,
        "chunks": 0, "chars": 0,
    }
    monkeypatch.setattr(live_calls, "task_lane_snapshot",
                        lambda task_id=None: [dict(row)])
    # 150s stream-stall guard has long expired, but the 600s call budget has
    # not: a long prefill must NOT be paused as a network failure.
    assert live_calls.abandoned_stale(
        150.0, task_id="ct-a", first_token_budget_s=600.0) is None
    exhausted = live_calls.abandoned_stale(
        150.0, task_id="ct-a", first_token_budget_s=100.0)
    assert exhausted is not None
    assert exhausted["stall_kind"] == "no_first_token"

    streaming = dict(row, phase=live_calls.STREAMING, chunks=3)
    monkeypatch.setattr(live_calls, "task_lane_snapshot",
                        lambda task_id=None: [streaming])
    broken = live_calls.abandoned_stale(
        150.0, task_id="ct-a", first_token_budget_s=600.0)
    assert broken is not None and broken["stall_kind"] == "stream_silence"


# ---------------------------------------------------------------------------
# D-9 — journal is read back, not only written
# ---------------------------------------------------------------------------
def test_journal_replay_reconstructs_only_unclosed_calls(tmp_path):
    now = time.time()
    lines = [
        {"event": "enter", "id": 1, "task_id": "ct-a", "provider": "openai",
         "model": "m1", "wall_ts": now - 10},
        {"event": "phase", "id": 1, "phase": "waiting_first_token",
         "wall_ts": now - 9},
        {"event": "enter", "id": 2, "task_id": "ct-b", "provider": "x",
         "model": "m2", "wall_ts": now - 8},
        {"event": "close", "id": 2, "wall_ts": now - 7},
        {"event": "enter", "id": 3, "task_id": "ct-a", "provider": "openai",
         "model": "m3", "wall_ts": now - 6},
        "not json at all",
    ]
    path = tmp_path / "2026-11-12.jsonl"
    path.write_text("\n".join(
        json.dumps(x) if isinstance(x, dict) else x for x in lines),
        encoding="utf-8")
    rows = live_calls.journal_unclosed(directory=tmp_path, task_id="ct-a")
    assert len(rows) == 2
    assert rows[0]["model"] == "m3"          # newest first
    assert rows[1]["phase"] == "waiting_first_token"
    assert all(r["source"] == "journal" for r in rows)
    assert live_calls.journal_unclosed(directory=tmp_path, task_id="ct-b") == []


def test_reconcile_freezes_the_hard_kill_call_into_the_checkpoint(
        env, monkeypatch):
    svc, _, db, _ = env
    paused_row(db, status=RUNNING)
    frozen = {
        "task_id": "ct-parent", "provider": "openai", "model": "m1",
        "phase": "waiting_first_token", "wall_ts": time.time() - 30,
        "elapsed_s": 30.0, "source": "journal",
    }
    monkeypatch.setattr(live_calls, "journal_unclosed",
                        lambda **kwargs: [frozen])
    changed = svc.reconcile()
    assert changed == 1
    fresh = db.load_chat_task("ct-parent")
    assert fresh["status"] == PAUSED
    assert fresh["checkpoint"]["interrupted_call"]["model"] == "m1"
    # Read-only replay: it must not create a live (and thus watchdog-visible)
    # in-flight call in the new process.
    assert live_calls.task_lane_snapshot("ct-parent") == []
