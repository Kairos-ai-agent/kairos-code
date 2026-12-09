"""The "the agent stopped the task by itself" fixes.

A failing model provider used to surface as a *silent* stop through three
holes, and these tests pin all three shut:

1. **A spent turn budget was a success.** The Coder's turn ran out of its
   600s budget mid-work, returned ``[chat timed out after 600s on turn
   7/10]``, and the durable lane wrote it as *succeeded* — the task looked
   finished with the work still open. ``kairos.turn_outcome`` now
   classifies the reply and ``_run`` gives those turns their own stop
   state (``_finish_undelivered``).
2. **An empty reply was a success.** A model that answered nothing (a
   reasoning model emitting only its reasoning channel) was recorded as
   succeeded with a "please retry" hint as the result. Same fix.
3. **The retry budget was spent for ever.** ``auto_resumed`` counted for
   the chain's whole life, so one bad afternoon spent it and every later
   drop parked the task with nothing left to try — "stopped and never
   came back". Attempts are windowed now (``retry_slots_left``), and the
   sweeper re-offers parked tasks once the window frees slots again.
"""
from __future__ import annotations

import asyncio
import time

import pytest

from kairos import chat_tasks as ct
from kairos.core.persistence import Persistence
from kairos.turn_outcome import (
    EMPTY_REPLY_MARKER, TIMEOUT_MARKER, classify_reply,
)


# --------------------------------------------------------------------- pure fns
def test_classify_reply_separates_the_three_ways_a_turn_can_end():
    assert classify_reply("研究完成，结论是 …") == "ok"
    assert classify_reply(TIMEOUT_MARKER + "600s on turn 7/10]") == "timeout"
    assert classify_reply(EMPTY_REPLY_MARKER + "模型没有产出回答") == "empty_reply"
    # A blank reply is not a delivery either: both lane returns can produce
    # one, and answering nothing is never success.
    assert classify_reply("") == "empty_reply"
    assert classify_reply("   ") == "empty_reply"
    assert classify_reply(None) == "empty_reply"


def test_retry_slots_are_windowed_not_lifetime(monkeypatch):
    """One bad afternoon must not spend the chain's retries for ever."""
    # The window is consumed inside chat_tasks_helpers._window_attempts, which
    # reads that module's own AUTO_RESUME_WINDOW_S. chat_tasks re-exports the
    # constant, so patch both the shim and the real consumer.
    from kairos import chat_tasks_helpers as ct_helpers
    monkeypatch.setattr(ct, "AUTO_RESUME_WINDOW_S", 60.0)
    monkeypatch.setattr(ct_helpers, "AUTO_RESUME_WINDOW_S", 60.0)
    now = time.time()

    assert ct.retry_slots_left({}) == 2
    assert ct.retry_slots_left({"auto_resume_log": [now, now]}) == 0
    # Both attempts are older than the window: the budget is free again.
    assert ct.retry_slots_left(
        {"auto_resume_log": [now - 120, now - 121]}) == 2
    # One in-window attempt counts; the old one does not.
    assert ct.retry_slots_left(
        {"auto_resume_log": [now - 130, now]}) == 1
    # A checkpoint written before the window existed keeps its exact old
    # verdict: the lifetime counter is all the evidence there is.
    assert ct.retry_slots_left({"auto_resumed": 2}) == 0
    assert ct.retry_slots_left({"auto_resumed": 1}) == 1


def test_retry_slots_vanish_when_auto_resume_is_off(monkeypatch):
    monkeypatch.setenv("KAIROS_CHAT_TASK_AUTO_RESUME", "0")
    assert ct.retry_slots_left({}) == 0


def test_record_auto_attempt_counts_the_window_and_the_lifetime():
    ckpt = {"reason": "network", "auto_resumed": 1}
    out = ct._record_auto_attempt(ckpt)
    assert out["auto_resumed"] == 2
    assert len(out["auto_resume_log"]) == 1
    out2 = ct._record_auto_attempt(out)
    assert out2["auto_resumed"] == 3
    assert len(out2["auto_resume_log"]) == 2
    # The original checkpoint is never mutated in place.
    assert ckpt == {"reason": "network", "auto_resumed": 1}


# ---------------------------------------------------------------------- helpers
@pytest.fixture
def env(tmp_path, monkeypatch):
    from kairos.chat_tasks import ChatTaskService, set_service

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

        def topics(self):
            return [m.topic for m in self.events]

    class FakeOrch:
        def __init__(self, db):
            self._db = db
            self.message_bus = FakeBus()

    db = Persistence(tmp_path / "chat.db")
    orch = FakeOrch(db)
    svc = ChatTaskService(orch_getter=lambda: orch)
    set_service(svc)
    monkeypatch.setenv("KAIROS_CHAT_TASK_IDLE_S", "0")
    # A retry the test does not explicitly drive must not leave a 30s
    # background sleep behind.
    monkeypatch.setattr(ct, "NETWORK_RESUME_DELAY_S", 0.01)
    monkeypatch.setattr(ct, "TIMEOUT_RESUME_DELAY_S", 0.01)
    yield svc, orch, db, monkeypatch
    set_service(None)


def run(coro):
    return asyncio.run(coro)


async def settle(task):
    try:
        await task
    except asyncio.CancelledError:
        pass


def _park(db, task_id, *, reason, project_id="p1", age_s=0.0,
          log=None, lifetime=None):
    """Write a parked task the way the failure path would."""
    now = time.time()
    ckpt: dict = {"reason": reason, "steps": [{"tool": "terminal"}]}
    if log is not None:
        ckpt["auto_resume_log"] = log
    if lifetime is not None:
        ckpt["auto_resumed"] = lifetime
    db.save_chat_task({
        "id": task_id, "project_id": project_id, "status": "paused",
        "message": "git init 并首次提交", "checkpoint": ckpt,
        "progress": {"steps": 1}, "heartbeat_at": now,
        "created_at": now - age_s,
    })


# ------------------------------------------------------- channel 1: undelivered
def test_a_spent_turn_budget_pauses_instead_of_completing(env, monkeypatch):
    svc, orch, db, mp = env
    import api.routes.projects as projects

    async def budget_spent(project_id, request):
        return {"project_id": project_id,
                "reply": TIMEOUT_MARKER + "600s on turn 7/10]",
                "mode": "chat", "artifacts": [], "outcome": "timeout"}

    monkeypatch.setattr(projects, "_chat_turn_impl", budget_spent)

    async def main():
        rec = await svc.submit("p1", "重跑 e2e 并落盘结论")
        await settle(svc._runtime[rec["id"]].task)
        row = svc.get(rec["id"])
        # NOT succeeded: the work is still open and the row says so.
        assert row["status"] == "paused"
        assert row["checkpoint"]["reason"] == "timeout"
        assert row["checkpoint"]["failure_kind"] == "timeout"
        assert ct.TOPIC_SUCCEEDED not in orch.message_bus.topics()
        assert ct.TOPIC_PAUSED in orch.message_bus.topics()
        assert TIMEOUT_MARKER in row["error"]
        paused = [m for m in orch.message_bus.events
                  if m.topic == ct.TOPIC_PAUSED][-1]
        assert "超时" in str(paused.content)
        assert "自动重试" in str(paused.content)

    run(main())


def test_an_empty_reply_fails_loudly_instead_of_completing(env, monkeypatch):
    svc, orch, db, mp = env
    import api.routes.projects as projects

    async def silent_model(project_id, request):
        return {"project_id": project_id,
                "reply": EMPTY_REPLY_MARKER + "模型没有产出回答",
                "mode": "chat", "artifacts": [], "outcome": "empty_reply"}

    monkeypatch.setattr(projects, "_chat_turn_impl", silent_model)

    async def main():
        rec = await svc.submit("p1", "分析一下这段代码")
        await settle(svc._runtime[rec["id"]].task)
        row = svc.get(rec["id"])
        # An empty reply is a configuration problem, not a delivery.
        assert row["status"] == "failed"
        assert row["checkpoint"]["failure_kind"] == "empty_reply"
        assert row["checkpoint"]["failure_action"] == "manual"
        assert ct.TOPIC_SUCCEEDED not in orch.message_bus.topics()
        assert ct.TOPIC_FAILED in orch.message_bus.topics()
        assert "模型没有返回任何内容" in " ".join(
            str(m.content) for m in orch.message_bus.events
            if m.topic == ct.TOPIC_FAILED)

    run(main())


# ---------------------------------------------------- channel 3: windowed budget
def test_a_parked_task_is_resumed_when_the_window_frees(env, monkeypatch):
    svc, orch, db, mp = env
    import api.routes.projects as projects

    async def ok_impl(project_id, request):
        return {"reply": "做完了", "outcome": "ok"}

    monkeypatch.setattr(projects, "_chat_turn_impl", ok_impl)

    async def main():
        # Parked with the budget spent in the past — outside the window.
        _park(db, "ct-parked", reason="network", lifetime=2,
              log=[time.time() - 3600, time.time() - 3601])
        revived = await svc.sweep_parked_retries()
        assert revived == ["ct-parked"]
        assert svc.get("ct-parked")["status"] == "resumed"
        kids = [r for r in svc.list("p1", limit=10)
                if r.get("parent_task_id") == "ct-parked"]
        assert kids, "the sweep never handed the task off to a fresh turn"
        await settle(svc._runtime[kids[0]["id"]].task)
        assert svc.get(kids[0]["id"])["status"] == "succeeded"

    run(main())


def test_the_sweep_leaves_everything_that_is_not_its_business(env):
    svc, orch, db, mp = env

    async def main():
        now = time.time()
        # Same-window attempts: no slot left.
        _park(db, "ct-spent", reason="network",
              log=[now, now])
        # An idle park is a decision, not an accident.
        _park(db, "ct-idle", reason="idle")
        # Yesterday's work belongs to the user's explicit 继续.
        _park(db, "ct-old", reason="network", age_s=ct.SWEEP_MAX_AGE_S + 60)
        # A legacy chain whose lifetime budget is spent.
        _park(db, "ct-legacy", reason="network", lifetime=2)
        revived = await svc.sweep_parked_retries()
        assert revived == []
        for tid in ("ct-spent", "ct-idle", "ct-old", "ct-legacy"):
            assert svc.get(tid)["status"] == "paused"

    run(main())


def test_the_sweep_skips_a_busy_project(env):
    svc, orch, db, mp = env

    async def main():
        _park(db, "ct-parked", reason="network", lifetime=2,
              log=[time.time() - 3600, time.time() - 3601])
        db.save_chat_task({
            "id": "ct-running", "project_id": "p1", "status": "running",
            "message": "别的任务在跑", "checkpoint": {}, "progress": {},
            "heartbeat_at": time.time(), "created_at": time.time(),
        })
        assert await svc.sweep_parked_retries() == []
        assert svc.get("ct-parked")["status"] == "paused"

    run(main())


def test_the_sweep_revives_one_task_per_project(env, monkeypatch):
    svc, orch, db, mp = env
    import api.routes.projects as projects

    async def ok_impl(project_id, request):
        return {"reply": "做完了", "outcome": "ok"}

    monkeypatch.setattr(projects, "_chat_turn_impl", ok_impl)

    async def main():
        old = [time.time() - 3600, time.time() - 3601]
        _park(db, "ct-a", reason="network", lifetime=2, log=old)
        _park(db, "ct-b", reason="timeout", lifetime=2, log=old)
        revived = await svc.sweep_parked_retries()
        assert revived == ["ct-a"], "two turns in one project spend twice"
        assert svc.get("ct-b")["status"] == "paused"

    run(main())


# ------------------------------------------------------- orphan RUNNING rows
def test_orphan_cancel_parks_the_row_instead_of_running_forever(env, monkeypatch):
    """A cancellation from outside the lane must not leave status=running.

    pause()/cancel() write their terminal state first, but a supervisor or a
    shutdown can cancel the coroutine directly. That used to leave a row that
    neither the watchdog nor any sweeper would ever touch again.
    """
    svc, orch, db, mp = env
    import api.routes.projects as projects

    started = asyncio.Event()

    async def never_returns(project_id, request):
        started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(projects, "_chat_turn_impl", never_returns)

    async def main():
        rec = await svc.submit("p1", "做个东西")
        tid = rec["id"]
        await asyncio.wait_for(started.wait(), 2)
        assert svc.get(tid)["status"] == "running"

        rt = svc._runtime[tid]
        rt.task.cancel()
        await settle(rt.task)
        await asyncio.sleep(0)  # let the shielded pause event publish

        fresh = svc.get(tid)
        assert fresh["status"] == "paused"
        assert fresh["checkpoint"]["reason"] == "interrupted"
        assert ct.TOPIC_PAUSED in orch.message_bus.topics()

    run(main())


def test_explicit_pause_is_not_overwritten_by_the_ensuing_cancel(env, monkeypatch):
    """pause() already decided: the CancelledError handler must stand down."""
    svc, orch, db, mp = env
    import api.routes.projects as projects

    started = asyncio.Event()

    async def never_returns(project_id, request):
        started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(projects, "_chat_turn_impl", never_returns)

    async def main():
        rec = await svc.submit("p1", "做个东西")
        tid = rec["id"]
        await asyncio.wait_for(started.wait(), 2)
        rt = svc._runtime[tid]

        await svc.pause(tid, reason="user")
        await settle(rt.task)

        fresh = svc.get(tid)
        assert fresh["status"] == "paused"
        assert fresh["checkpoint"]["reason"] == "user"

    run(main())


def test_sweep_retires_only_orphan_running_rows(env):
    """Live and freshly-heartbeaten RUNNING rows are not the sweep's business."""
    svc, orch, db, mp = env

    async def main():
        now = time.time()

        def running(tid):
            db.save_chat_task({
                "id": tid, "project_id": "p1", "status": "running",
                "message": "上一轮的活", "checkpoint": {
                    "steps": [{"tool": "file_read"}]},
                "progress": {}, "heartbeat_at": now - 3600,
                "created_at": now - 3600, "updated_at": now - 3600,
            })

        running("ct-orphan")
        running("ct-live")
        running("ct-fresh")
        svc._runtime["ct-live"] = ct._Runtime()
        db.update_chat_task("ct-fresh", heartbeat_at=now)

        assert await svc.sweep_stale_running() == ["ct-orphan"]
        orphan = svc.get("ct-orphan")
        assert orphan["status"] == "paused"
        assert orphan["checkpoint"]["reason"] == "interrupted"
        assert orphan["checkpoint"]["steps"], "the checkpoint must survive"
        assert svc.get("ct-live")["status"] == "running"
        assert svc.get("ct-fresh")["status"] == "running"

    run(main())