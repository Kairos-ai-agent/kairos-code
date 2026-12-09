"""Concurrency stress for the task lane: attribution invariants under load.

The unit tests pin the ownership rules one task at a time. This file replays
the shape of the incidents the rules were written for — many durable tasks
publishing on one shared bus while a pause/cancel/resume storm lands, and a
registry of in-flight LLM calls opened by dozens of concurrent streams — and
asserts the invariants that must hold at any scale:

* every bus event is stamped with the publishing task's id (D-1) and reaches
  only that task's checkpoint;
* a checkpoint step list never contains another task's tool;
* a live-call slot belongs to exactly one task, and the stale-call lookups
  the watchdog relies on can never return another task's call (D-2);
* resuming eight parked parents at once applies the D-7 deliverable rule per
  parent, without mixing any two parents' files up.
"""
from __future__ import annotations

import asyncio
import random
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from kairos.core.message_bus import Message, MessageBus
from kairos.core.persistence import Persistence
from kairos.chat_tasks import ChatTaskService, set_service
from kairos.llm import live_calls
from kairos.task_lane import TASK_LANE, current_task_id


@pytest.fixture(autouse=True)
def _quiet_journal(monkeypatch):
    # The stress runs open/close hundreds of calls. The D-9 journal exists so
    # a real crash leaves a trace on disk — a synthetic stress run must not
    # append hundreds of lines to the operator's data dir.
    monkeypatch.setenv("KAIROS_LLM_LIVE_JOURNAL", "0")


class Orch:
    """Like the fake in test_chat_tasks.py, but with the REAL bus: the whole
    point is exercising the context → stamp → dispatch chain end to end."""

    def __init__(self, db):
        self._db = db
        self.message_bus = MessageBus()


@pytest.fixture
def env(tmp_path, monkeypatch):
    import kairos.chat_tasks as chat_tasks_module

    db = Persistence(Path(tmp_path) / "stress.db")
    orch = Orch(db)
    svc = ChatTaskService(orch_getter=lambda: orch)
    set_service(svc)
    monkeypatch.setenv("KAIROS_CHAT_TASK_IDLE_S", "0")  # no idle kill
    # Steps only reach the persisted row through the watchdog's throttled
    # flush; the real 5 s tick would never fire inside a sub-second stress
    # window, so speed it up to exercise the real flush path under load.
    monkeypatch.setattr(chat_tasks_module, "WATCHDOG_TICK_S", 0.02)
    yield svc, orch, db
    set_service(None)
    live_calls.clear()


def run(coro):
    return asyncio.run(coro)


async def _wait_status(svc, want: dict, timeout: float = 15.0) -> None:
    """Block until every id sits in one of its allowed terminal statuses."""
    deadline = time.monotonic() + timeout
    pending = dict(want)
    while pending:
        for tid in list(pending):
            row = svc.get(tid) or {}
            if row.get("status") in pending[tid]:
                pending.pop(tid, None)
        if pending:
            assert time.monotonic() < deadline, f"never settled: {sorted(pending)}"
            await asyncio.sleep(0.005)


async def _wait_runtime_drained(svc, timeout: float = 10.0) -> None:
    """The terminal status is written *before* the turn's finally removes the
    runtime entry — wait for the cleanup to actually land before asserting."""
    deadline = time.monotonic() + timeout
    while svc._runtime:
        assert time.monotonic() < deadline, \
            f"runtime never drained: {sorted(svc._runtime)}"
        await asyncio.sleep(0.01)


# ---------------------------------------------------------------------------
# 1) six long tasks share one real bus while a cancel/pause/resume storm lands
# ---------------------------------------------------------------------------

ROUNDS = 10


def test_six_long_tasks_on_one_shared_bus_never_touch_each_other(env, monkeypatch):
    svc, orch, db = env
    import api.routes.projects as projects

    rnd = random.Random(20261110)
    idx_by_tid: dict = {}
    collected: list = []
    go = asyncio.Event()

    async def collect(msg):
        # A sync collector would be offloaded to a thread; make it async so
        # the append happens on the loop, deterministic with the publishers.
        if msg.topic in ("tool.call", "tool.result"):
            collected.append(msg)

    async def stress_impl(project_id, request):
        tid = current_task_id()
        assert tid, "a durable turn always runs inside its task lane"
        idx = idx_by_tid.setdefault(tid, len(idx_by_tid))
        for r in range(ROUNDS):
            await go.wait()
            await orch.message_bus.publish(Message(
                topic="tool.call", content=f"Calling tool_{idx}_{r}({{}})"))
            await asyncio.sleep(0.005 + rnd.random() * 0.005)
            await orch.message_bus.publish(Message(
                topic="tool.result", content=f"tool_{idx}_{r}: OK"))
            await asyncio.sleep(0.005 + rnd.random() * 0.005)
        # Let the throttled watchdog flush run while the turn is still
        # RUNNING, so the persisted checkpoint carries the final ok flags —
        # the terminal write reuses the row's last flushed snapshot.
        await asyncio.sleep(0.06)
        return {"reply": "done", "artifacts": [{"path": f"out_{idx}.md"}]}

    monkeypatch.setattr(projects, "_chat_turn_impl", stress_impl)

    async def main():
        orch.message_bus.add_listener(collect)
        recs = [await svc.submit("p1", f"长任务 {i}") for i in range(6)]
        tids = [r["id"] for r in recs]
        await _wait_status(svc, {tid: {"running"} for tid in tids})
        go.set()                       # every task now interleaves on one bus
        await asyncio.sleep(0.01)      # ...and gets a few rounds in

        await svc.cancel(tids[5])                       # mid-flight cancel
        paused = await svc.pause(tids[0], reason="idle")  # mid-flight pause
        assert paused["status"] == "paused"
        child = await svc.resume(tids[0])               # hand off to a child

        want = {tid: {"succeeded"} for tid in tids[1:5]}
        want[tids[0]] = {"resumed"}
        want[tids[5]] = {"cancelled"}
        want[child["id"]] = {"succeeded"}
        await _wait_status(svc, want)
        await _wait_runtime_drained(svc)
        return tids, child["id"]

    tids, child_id = run(main())

    # Bus level: every tool event carried its publisher's own task id.
    assert collected, "the stress impl published nothing"
    for msg in collected:
        tid = (msg.metadata or {}).get("task_id")
        assert tid, f"unstamped event on the shared bus: {msg.topic} {msg.content}"
        idx = idx_by_tid.get(tid)
        assert idx is not None, f"event from an unknown task {tid!r}"
        tool = str(msg.content).split("(", 1)[0].replace("Calling ", "")
        if msg.topic == "tool.result":
            tool = tool.split(":")[0]
        assert tool.startswith(f"tool_{idx}_"), (tid, msg.content)

    # Checkpoint level: no row ever recorded a foreign tool. (Submit seeds an
    # empty `{}` checkpoint, so read steps defensively — the per-row asserts
    # below carry the real invariant.)
    by_id = {r["id"]: r for r in db.list_chat_tasks("p1", limit=50)}
    for tid, rec in by_id.items():
        idx = idx_by_tid.get(tid)
        assert idx is not None, f"row {tid} never registered a tool index"
        for step in rec["checkpoint"].get("steps", []):
            assert step["tool"].startswith(f"tool_{idx}_"), (tid, step)

    # The four untouched tasks ran to completion with every step intact.
    for tid in tids[1:5]:
        steps = by_id[tid]["checkpoint"].get("steps", [])
        assert len(steps) == ROUNDS, (tid, len(steps))
        assert all(s["ok"] is True for s in steps)

    # The cancelled one kept only its own (partial) work.
    cancelled = by_id[tids[5]]
    assert cancelled["status"] == "cancelled"
    assert len(cancelled["checkpoint"].get("steps", [])) < ROUNDS

    # The paused parent kept a partial, self-owned prefix; the child that
    # took over ran its own full round set, under its own identity.
    parent_steps = by_id[tids[0]]["checkpoint"].get("steps", [])
    assert len(parent_steps) < ROUNDS
    assert by_id[tids[0]]["status"] == "resumed"
    child_steps = by_id[child_id]["checkpoint"].get("steps", [])
    assert len(child_steps) == ROUNDS
    assert all(s["ok"] is True for s in child_steps)

    assert svc._runtime == {}, "every watchdog and listener must be cleaned up"


# ---------------------------------------------------------------------------
# 2) thirty-two concurrent streams: one registry, zero cross-task visibility
# ---------------------------------------------------------------------------

def test_thirty_two_concurrent_streams_cannot_see_each_others_calls():
    n = 32

    async def main():
        barrier = asyncio.Barrier(n)
        slots: dict = {}

        async def worker(i: int):
            tid = f"stress-{i}"
            token = TASK_LANE.set(tid)
            try:
                prov = SimpleNamespace(
                    name=f"prov-{i}", config=SimpleNamespace(model=f"m-{i}"))
                stream = live_calls.enter(prov, kind=live_calls.STREAMING)
                stream.phase(live_calls.WAITING_FIRST_TOKEN)
                whole = live_calls.enter(prov, kind=live_calls.COMPLETE)
                whole.phase(live_calls.COMPLETE)
                slots[tid] = (stream.slot, whole.slot)

                await barrier.wait()      # all 2n calls open at once
                # silent_s is rounded to centiseconds, and on Windows
                # time.monotonic() itself only ticks every ~15.6 ms — two
                # calls entered microseconds apart can carry started
                # readings a whole tick apart, and an 11 ms nap can still
                # read as 0.0. The strict ">" in complete_stale rightly
                # refuses to flag a 0.0 s call, so age every call past two
                # clock ticks before the staleness checks.
                await asyncio.sleep(0.05)

                # A task's own view: exactly its two calls, and the stale
                # lookups its watchdog will make return its own slots only.
                rows = live_calls.task_lane_snapshot(tid)
                assert {r["id"] for r in rows} == set(slots[tid])
                assert all(r["task_id"] == tid for r in rows)
                assert all(r["model"] == f"m-{i}" for r in rows)
                stale = live_calls.abandoned_stale(
                    0.0, task_id=tid, first_token_budget_s=0.0)
                assert stale is not None and stale["id"] == stream.slot
                assert stale["phase"] == live_calls.WAITING_FIRST_TOKEN
                comp = live_calls.complete_stale(0.0, task_id=tid, margin_s=0.0)
                assert comp is not None and comp["id"] == whole.slot

                await barrier.wait()      # own-view checks done everywhere

                if i == 0:
                    # The global view holds 2n rows, and the per-task filters
                    # return the RIGHT task's call — never a neighbour's.
                    assert len(live_calls.snapshot()) == 2 * n
                    for j in (1, n // 2, n - 1):
                        other = f"stress-{j}"
                        rows_j = live_calls.task_lane_snapshot(other)
                        assert {r["id"] for r in rows_j} == set(slots[other])
                        s = live_calls.abandoned_stale(
                            0.0, task_id=other, first_token_budget_s=0.0)
                        assert s["id"] == slots[other][0]
                        c = live_calls.complete_stale(
                            0.0, task_id=other, margin_s=0.0)
                        assert c["id"] == slots[other][1]
                    assert live_calls.abandoned_stale(
                        0.0, task_id="nope") is None
                    assert live_calls.complete_stale(
                        0.0, task_id="nope", margin_s=0.0) is None
                await barrier.wait()      # inspection done everywhere

                stream.note_chunk(7)
                stream.close()
                rows = live_calls.task_lane_snapshot(tid)
                assert [r["id"] for r in rows] == [whole.slot]
                whole.close()
                assert live_calls.task_lane_snapshot(tid) == []
            finally:
                TASK_LANE.reset(token)

        await asyncio.gather(*(worker(i) for i in range(n)))
        assert live_calls.active_count() == 0
        assert live_calls.snapshot() == []

    run(main())


# ---------------------------------------------------------------------------
# 3) the 11-09 incident, replayed eight times at once: resume vs deliverables
# ---------------------------------------------------------------------------

def test_resuming_eight_parked_parents_at_once_applies_d7_per_parent(
        env, monkeypatch, tmp_path):
    svc, orch, db = env
    import api.routes.projects as projects
    release = asyncio.Event()

    async def blocking_impl(project_id, request):
        await release.wait()
        return {"reply": "续跑完成"}

    monkeypatch.setattr(projects, "_chat_turn_impl", blocking_impl)
    monkeypatch.setattr(svc, "_project_root", lambda pid: tmp_path)

    def _row(tid, message, deliverables):
        return {"id": tid, "project_id": "p1", "status": "paused",
                "message": message, "attachments": [], "voice_mode": "",
                "result": "", "error": "",
                "checkpoint": {"reason": "idle", "steps": [],
                               "deliverables": deliverables},
                "progress": {"steps": 2, "last_tool": "file_write"},
                "heartbeat_at": time.time(), "created_at": time.time(),
                "updated_at": time.time(), "parent_task_id": ""}

    full_ids, part_ids = [], []
    for i in range(4):
        full_ids.append(f"ct-stress-full-{i}")
        db.save_chat_task(_row(full_ids[-1], f"全部交付 {i}",
                               [f"报告-{i}.md"]))
        (tmp_path / f"报告-{i}.md").write_text("# 完\n", encoding="utf-8")

        part_ids.append(f"ct-stress-part-{i}")
        db.save_chat_task(_row(part_ids[-1], f"部分交付 {i}",
                               [f"done-{i}.md", f"todo-{i}.md"]))
        (tmp_path / f"done-{i}.md").write_text("一半\n", encoding="utf-8")

    async def main():
        outs = await asyncio.gather(
            *[svc.resume(pid) for pid in full_ids + part_ids])
        closed, children = outs[:4], outs[4:]
        for pid, rec in zip(full_ids, closed):
            assert rec["id"] == pid, "a fully-delivered task must not spawn"
            assert rec["status"] == "succeeded"
            assert "已达成" in rec["result"]
        for pid, rec in zip(part_ids, children):
            assert rec["id"] != pid, "a partial delivery needs a child turn"
            assert rec["parent_task_id"] == pid
            assert "已确认完成的交付物" in rec["message"]
            confirmed = rec["message"].split("已确认完成的交付物")[1]
            assert f"done-{pid.rsplit('-', 1)[1]}.md" in confirmed
            assert f"todo-{pid.rsplit('-', 1)[1]}.md" not in confirmed
        # Release the four blocked children and let them finish cleanly.
        release.set()
        await _wait_status(svc, {c["id"]: {"succeeded"} for c in children})
        await _wait_runtime_drained(svc)
        assert svc._runtime == {}
        # resume() returned the freshly-submitted child rows; re-read their
        # terminal state so the caller's assert sees what actually landed.
        return closed, [svc.get(c["id"]) for c in children]

    closed, children = run(main())
    assert all(r["status"] == "succeeded" for r in closed)
    assert all(r["status"] == "succeeded" for r in children)
