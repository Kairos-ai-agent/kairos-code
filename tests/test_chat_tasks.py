"""P1 durable chat-turn tasks: persistence, state machine, resume, reconcile.

These tests deliberately use a fake orchestrator (real SQLite + a tiny bus)
instead of the whole FastAPI app, so the state machine is exercised without
a provider, a Coder or a browser.
"""
from __future__ import annotations

import asyncio
import time
from pathlib import Path

import pytest

from kairos.core.message_bus import Message
from kairos.core.persistence import Persistence
from kairos import chat_tasks as ct
from kairos.chat_tasks import (
    ChatTaskService, TASK_LANE, build_resume_message, completed_step_count,
    get_service, set_service,
)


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
            # Mirror the real MessageBus contract: async listeners are
            # awaited, sync ones are called inline (offloaded there).
            res = fn(msg)
            if asyncio.iscoroutine(res):
                await res

    def topics(self):
        return [m.topic for m in self.events]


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
    monkeypatch.setenv("KAIROS_CHAT_TASK_IDLE_S", "0")  # disable by default
    yield svc, orch, db, monkeypatch
    set_service(None)


def run(coro):
    return asyncio.run(coro)


async def settle(task):
    """Await a task that may legitimately end cancelled (pause/cancel)."""
    try:
        await task  # not settle() — this helper must not call itself
    except asyncio.CancelledError:
        pass


# ---------------------------------------------------------------- persistence
def test_task_table_crud_and_active_filter(tmp_path):
    db = Persistence(Path(tmp_path) / "chat.db")
    now = time.time()
    db.save_chat_task({
        "id": "ct-a", "project_id": "p1", "status": "running",
        "message": "研究仓库", "attachments": ["a.md"],
        "checkpoint": {"steps": [{"tool": "terminal"}]},
        "progress": {"steps": 1}, "heartbeat_at": now,
    })
    rec = db.load_chat_task("ct-a")
    assert rec["status"] == "running"
    assert rec["attachments"] == ["a.md"]
    assert rec["checkpoint"]["steps"][0]["tool"] == "terminal"
    assert db.list_chat_tasks("p1", active_only=True)[0]["id"] == "ct-a"
    db.update_chat_task("ct-a", status="succeeded", result="done")
    assert db.load_chat_task("ct-a")["result"] == "done"
    # The checkpoint survived a partial update (read-modify-write, not clobber).
    assert db.load_chat_task("ct-a")["checkpoint"]["steps"]
    assert db.list_chat_tasks("p1", active_only=True) == []
    assert db.list_chat_tasks_by_status(["succeeded"])[0]["id"] == "ct-a"
    # Re-opening an existing DB must not lose the table (idempotent schema).
    assert Persistence(Path(tmp_path) / "chat.db").load_chat_task("ct-a")


def test_resume_message_is_actionable_and_short():
    ckpt = {
        "steps": [{"tool": "terminal", "ok": True},
                  {"tool": "file_read", "ok": True}],
        "last_tool": "file_read", "reason": "idle",
    }
    msg = build_resume_message(ckpt, "研究 8 个仓库并写报告")
    assert "继续上一轮" in msg
    assert "研究 8 个仓库" in msg
    assert "已实际完成 2 步" in msg
    assert "请勿重复" in msg
    assert "file_read" in msg
    assert "idle" in msg
    assert len(msg) < 400


def test_resume_message_does_not_count_a_failed_step_as_done():
    """Four blank terminal calls used to read as "已完成 4 步".

    ``terminal: No command provided`` does not start with "error", so the old
    text sniff marked it ok. The next turn was then told the work was done and
    not to repeat the terminal call it had never actually run.
    """
    ckpt = {
        "steps": [
            {"tool": "terminal", "ok": False,
             "result": "terminal: No command provided"},
            {"tool": "terminal", "ok": False,
             "result": "terminal: No command provided"},
            {"tool": "file_read", "ok": True, "result": "file_read: OK"},
        ],
        "last_tool": "terminal", "reason": "idle",
    }
    msg = build_resume_message(ckpt, "review 工作区")
    assert "已实际完成 1 步" in msg
    assert "（最近：file_read）" in msg
    assert "terminal 调用失败" in msg
    assert "No command provided" in msg
    assert "请先修正参数" in msg


@pytest.mark.parametrize("steps,expected", [
    ([], 0),
    (None, 0),
    ([{"tool": "a"}], 0),                     # proposed, never answered: not done
    ([{"tool": "a", "ok": None}], 0),
    ([{"tool": "a", "ok": True}], 1),
    ([{"tool": "a", "ok": False}], 0),
    ([{"tool": "a", "ok": False}, {"tool": "b", "ok": True}], 1),
])
def test_completed_step_count_ignores_failed_steps(steps, expected):
    assert completed_step_count(steps) == expected


def test_resume_message_flags_a_call_that_never_returned():
    """A call the process died inside is neither done nor failed.

    Counting it as done told the next turn not to redo work whose result
    nobody has seen; counting it as failed asked for a fix that was not
    needed. It gets its own sentence: re-run it.
    """
    ckpt = {
        "steps": [
            {"tool": "file_read", "ok": True},
            {"tool": "terminal", "ok": None},
        ],
        "reason": "cancelled",
    }
    msg = build_resume_message(ckpt, "跑测试")
    assert "已实际完成 1 步" in msg
    assert "terminal 调用没有返回结果" in msg
    assert "请重新执行" in msg
    assert "调用失败" not in msg


def test_resume_message_unwraps_nested_continuations():
    """Resuming a resumed task must not stack wrapper lines.

    The parent of a continuation is itself a continuation, so feeding its
    message straight back produced "继续上一轮未完成的任务：继续上一轮未完成的任务：
    继续任务…" and buried the user's goal a little deeper on every hop.
    """
    ckpt = {"steps": [{"tool": "terminal"}], "reason": "network"}
    once = build_resume_message(ckpt, "研究全部 skills 并优化")
    twice = build_resume_message(ckpt, once)
    thrice = build_resume_message(ckpt, twice)
    for msg in (once, twice, thrice):
        assert msg.count("继续上一轮未完成的任务：") == 1
    # The user's own words survive every hop, un-nested.
    assert "研究全部 skills 并优化" in thrice
    assert "继续上一轮未完成的任务：继续" not in thrice
    # A malformed / unrelated message is passed through untouched.
    plain = build_resume_message(ckpt, "帮我看看这个 bug")
    assert "帮我看看这个 bug" in plain


def test_idle_timeout_env(monkeypatch):
    monkeypatch.delenv("KAIROS_CHAT_TASK_IDLE_S", raising=False)
    # Derived from the per-call budget, never shorter than one model call:
    # otherwise a task sitting inside a 600s call is paused as "idle".
    assert ct.idle_timeout_s() == (ct._llm_budget_s()
                                   + ct.IDLE_AFTER_LLM_BUDGET_S)
    assert ct.idle_timeout_s() > ct._llm_budget_s()
    monkeypatch.setenv("KAIROS_CHAT_TASK_IDLE_S", "0")
    assert ct.idle_timeout_s() == 0.0
    monkeypatch.setenv("KAIROS_CHAT_TASK_IDLE_S", "junk")
    assert ct.idle_timeout_s() == (ct._llm_budget_s()
                                   + ct.IDLE_AFTER_LLM_BUDGET_S)


def test_chain_deadline_env(monkeypatch):
    monkeypatch.delenv("KAIROS_CHAT_TASK_CHAIN_DEADLINE_S", raising=False)
    assert ct.chain_deadline_s() == 12 * 3600
    monkeypatch.setenv("KAIROS_CHAT_TASK_CHAIN_DEADLINE_S", "0")
    assert ct.chain_deadline_s() == 0.0
    monkeypatch.setenv("KAIROS_CHAT_TASK_CHAIN_DEADLINE_S", "60")
    assert ct.chain_deadline_s() == 60.0
    monkeypatch.setenv("KAIROS_CHAT_TASK_CHAIN_DEADLINE_S", "junk")
    assert ct.chain_deadline_s() == 12 * 3600


def test_idle_default_follows_a_raised_budget(monkeypatch):
    """Raise the LLM budget and the watchdog window must grow with it."""
    monkeypatch.delenv("KAIROS_CHAT_TASK_IDLE_S", raising=False)
    monkeypatch.setenv("KAIROS_LLM_TOTAL_BUDGET_S", "900")
    assert ct.idle_timeout_s() == 960.0


def test_task_lane_lets_one_call_use_the_whole_budget(monkeypatch):
    """A background call may run for the budget, not the 120s cloud default.

    With only the budget widened, one slow call would still be cut at 120s,
    discarded and retried — the "it stopped halfway" symptom again.
    """
    from kairos.agents.base import KairosAgent
    from kairos.core.message_bus import MessageBus
    from kairos.llm.base import LLMConfig

    monkeypatch.delenv("KAIROS_LLM_TOTAL_BUDGET_S", raising=False)
    cfg = LLMConfig(provider="openai", model="m", api_key="k")
    agent = KairosAgent(agent_id="a1", name="coder", role="coder",
                        system_prompt="sys", llm_config=cfg,
                        message_bus=MessageBus(), tools=[])
    assert agent._llm_timeout_s == 120.0          # legacy lane: unchanged

    token = TASK_LANE.set(True)
    try:
        assert agent._llm_timeout_s == 600.0
        monkeypatch.setenv("KAIROS_LLM_TOTAL_BUDGET_S", "240")
        assert agent._llm_timeout_s == 240.0      # an explicit budget wins
    finally:
        TASK_LANE.reset(token)


def test_task_lane_still_honours_an_explicit_timeout_s():
    from kairos.agents.base import KairosAgent
    from kairos.core.message_bus import MessageBus
    from kairos.llm.base import LLMConfig

    cfg = LLMConfig(provider="openai", model="m", api_key="k", timeout_s=30)
    agent = KairosAgent(agent_id="a1", name="coder", role="coder",
                        system_prompt="sys", llm_config=cfg,
                        message_bus=MessageBus(), tools=[])
    token = TASK_LANE.set(True)
    try:
        assert agent._llm_timeout_s == 30.0
    finally:
        TASK_LANE.reset(token)


def test_task_lane_disables_coder_wall_clock_budget(monkeypatch):
    """The legacy 240s ceiling must not apply to a durable task."""
    from kairos.agents import base
    monkeypatch.delenv("KAIROS_CHAT_TOTAL_BUDGET_S", raising=False)
    assert base._chat_total_budget_s() == 240.0
    token = TASK_LANE.set(True)
    try:
        assert base._chat_total_budget_s() == 0.0
    finally:
        TASK_LANE.reset(token)
    assert base._chat_total_budget_s() == 240.0


# ---------------------------------------------------------------- state machine
def test_submit_runs_turn_and_reaches_succeeded(env, monkeypatch):
    svc, orch, db, _ = env
    import api.routes.projects as projects

    async def fake_impl(project_id, request):
        await asyncio.sleep(0)
        return {"reply": "报告写好了", "message": request.message,
                "artifacts": [{"path": "report.md"}]}

    monkeypatch.setattr(projects, "_chat_turn_impl", fake_impl)

    async def main():
        rec = await svc.submit("p1", "写一份报告", attachments=["src.md"])
        assert rec["status"] == "queued"
        task = svc._runtime[rec["id"]].task
        await settle(task)
        final = svc.get(rec["id"])
        assert final["status"] == "succeeded"
        assert final["result"] == "报告写好了"
        assert orch.message_bus.topics()[0] == ct.TOPIC_STARTED
        assert ct.TOPIC_SUCCEEDED in orch.message_bus.topics()
        assert svc._runtime == {}  # listener + watchdog cleaned up
        return rec["id"]

    run(main())


def test_pause_writes_checkpoint_from_tool_events(env, monkeypatch):
    svc, orch, db, _ = env
    import api.routes.projects as projects

    started = asyncio.Event()

    async def slow_impl(project_id, request):
        started.set()
        await asyncio.sleep(30)

    monkeypatch.setattr(projects, "_chat_turn_impl", slow_impl)

    async def main():
        rec = await svc.submit("p1", "长任务")
        task = svc._runtime[rec["id"]].task
        await started.wait()
        bus = orch.message_bus
        # D-1: events are attributed via metadata.task_id (the real bus
        # stamps this from the task-lane context; the fake is explicit).
        await bus.publish(Message(topic="tool.call",
                                  content="Calling terminal({...})",
                                  metadata={"task_id": rec["id"]}))
        await bus.publish(Message(topic="tool.result", content="terminal: OK",
                                  metadata={"task_id": rec["id"]}))
        await bus.publish(Message(topic="agent.thinking", content="still here",
                                  metadata={"task_id": rec["id"]}))
        paused = await svc.pause(rec["id"], reason="idle")
        assert paused["status"] == "paused"
        ckpt = paused["checkpoint"]
        assert ckpt["reason"] == "idle"
        assert ckpt["steps"][-1]["tool"] == "terminal"
        assert ckpt["steps"][-1]["ok"] is True
        assert ct.TOPIC_PAUSED in orch.message_bus.topics()
        await settle(task)
        assert svc.get(rec["id"])["status"] == "paused"
        return rec["id"]

    tid = run(main())
    assert svc.get(tid)["checkpoint"]["steps"]


def test_resume_creates_child_with_handoff(env, monkeypatch):
    svc, orch, db, _ = env
    import api.routes.projects as projects

    seen = []

    async def fake_impl(project_id, request):
        seen.append(request.message)
        return {"reply": "续跑完成"}

    monkeypatch.setattr(projects, "_chat_turn_impl", fake_impl)

    # A paused row as it would look after a restart: steps already recorded.
    db.save_chat_task({
        "id": "ct-parent", "project_id": "p1", "status": "paused",
        "message": "研究 8 个仓库", "attachments": [], "result": "",
        "error": "", "progress": {"steps": 3},
        "checkpoint": {"steps": [{"tool": "terminal"}, {"tool": "file_read"}],
                       "last_tool": "file_read", "reason": "restart"},
        "heartbeat_at": time.time(),
    })

    async def main():
        child = await svc.resume("ct-parent")
        assert child["parent_task_id"] == "ct-parent"
        assert child["status"] == "queued"
        assert child["id"] != "ct-parent"
        await settle(svc._runtime[child["id"]].task)
        assert "继续上一轮" in seen[-1]
        assert "研究 8 个仓库" in seen[-1]
        assert svc.get(child["id"])["status"] == "succeeded"

    run(main())


def test_failed_turn_is_resumable(env, monkeypatch):
    svc, orch, db, _ = env
    import api.routes.projects as projects

    async def boom(project_id, request):
        raise RuntimeError("provider exploded")

    monkeypatch.setattr(projects, "_chat_turn_impl", boom)

    async def main():
        rec = await svc.submit("p1", "会失败的任务")
        await settle(svc._runtime[rec["id"]].task)
        final = svc.get(rec["id"])
        assert final["status"] == "failed"
        assert "provider exploded" in final["error"]
        assert ct.TOPIC_FAILED in orch.message_bus.topics()
        child = await svc.resume(rec["id"])
        assert child["parent_task_id"] == rec["id"]
        await settle(svc._runtime[child["id"]].task)

    run(main())


def _retired_at(db, task_id: str, ts: float) -> None:
    """Backdate a row: ``save_chat_task`` always stamps ``updated_at = now``."""
    import sqlite3

    with sqlite3.connect(db.db_path) as conn:
        conn.execute("UPDATE chat_tasks SET updated_at = ? WHERE id = ?",
                     (ts, task_id))


def test_network_failure_pauses_and_retries_instead_of_failing(env, monkeypatch):
    """``Connection error.`` killed a 26-step task outright. It must not.

    The turn died in transport with an intact checkpoint, so the useful state
    is "paused, retry shortly" — not "failed", which was a verdict no one could
    act on and which threw the work away.
    """
    svc, orch, db, mp = env
    import api.routes.projects as projects
    monkeypatch.setattr(ct, "NETWORK_RESUME_DELAY_S", 0.01)
    seen = []

    async def flaky_impl(project_id, request):
        seen.append(request.message)
        if len(seen) == 1:
            raise ConnectionError("Connection error.")
        return {"reply": "接着做完了"}

    monkeypatch.setattr(projects, "_chat_turn_impl", flaky_impl)

    async def main():
        rec = await svc.submit("p1", "研究 8 个仓库")
        await settle(svc._runtime[rec["id"]].task)
        first = svc.get(rec["id"])
        assert first["status"] == "paused"
        assert first["checkpoint"]["reason"] == "network"
        assert "Connection error" in first["error"]
        assert ct.TOPIC_FAILED not in orch.message_bus.topics()
        assert ct.TOPIC_PAUSED in orch.message_bus.topics()

        for _ in range(400):
            kids = [r for r in svc.list("p1", limit=10)
                    if r.get("parent_task_id") == rec["id"]]
            if kids and svc.get(kids[0]["id"])["status"] == "succeeded":
                break
            await asyncio.sleep(0.01)
        kids = [r for r in svc.list("p1", limit=10)
                if r.get("parent_task_id") == rec["id"]]
        assert kids, "the retry never started a child turn"
        assert svc.get(kids[0]["id"])["status"] == "succeeded"
        assert "继续上一轮" in seen[-1]
        # The handoff retires the parent, or the pill keeps a phantom row.
        assert svc.get(rec["id"])["status"] == "resumed"
        assert len(seen) == 2

    run(main())


def test_a_stalled_provider_parks_the_task_with_its_own_reason(env, monkeypatch):
    """A model that goes silent must read as a stall, not as a dropped socket.

    ``LLMStreamStalled`` is a ``TimeoutError``: for retrying it is the same
    bucket as ``Connection error.``, but the user is told "模型长时间没有响应"
    rather than being sent to check their own network. The checkpoint keeps the
    finer ``failure_kind`` so the pill can say so after a restart too.
    """
    svc, orch, db, mp = env
    import api.routes.projects as projects
    from kairos.llm.retry_policy import LLMStreamStalled

    monkeypatch.setattr(ct, "NETWORK_RESUME_DELAY_S", 0.01)
    monkeypatch.setenv("KAIROS_CHAT_TASK_AUTO_RESUME", "0")
    seen = []

    async def stalling_impl(project_id, request):
        seen.append(request.message)
        raise LLMStreamStalled(120, before_first_token=False)

    monkeypatch.setattr(projects, "_chat_turn_impl", stalling_impl)

    async def main():
        rec = await svc.submit("p1", "接着画分镜")
        await settle(svc._runtime[rec["id"]].task)
        row = svc.get(rec["id"])
        assert row["status"] == "paused", "a stall is resumable, not fatal"
        assert row["checkpoint"]["reason"] == "network"
        assert row["checkpoint"]["failure_kind"] == "timeout"
        pause = [m for m in orch.message_bus.events
                 if m.topic == ct.TOPIC_PAUSED]
        assert pause and "模型长时间没有响应" in str(pause[-1].content)

    run(main())


def test_network_retry_is_capped_and_cancellable(env, monkeypatch):
    """A provider that stays down must leave a paused row, not loop forever."""
    svc, orch, db, mp = env
    monkeypatch.setattr(ct, "NETWORK_RESUME_DELAY_S", 5)
    db.save_chat_task({
        "id": "ct-flap", "project_id": "p1", "status": "paused",
        "message": "断线的任务",
        "checkpoint": {"reason": "network",
                       "auto_resumed": ct.AUTO_RESUME_MAX_ATTEMPTS},
    })

    async def main():
        # Over the cap: the timer fires, looks, and does nothing.
        svc.schedule_retry("ct-flap", delay=0)
        for _ in range(100):
            if not svc._retry_tasks:
                break
            await asyncio.sleep(0.01)
        assert svc.get("ct-flap")["status"] == "paused"

        # A pending timer is cancelled at shutdown instead of starting a turn
        # into a closed loop.
        svc.schedule_retry("ct-flap", delay=5)
        assert svc.cancel_auto_tasks() == 1
        assert not svc._retry_tasks

    run(main())


def test_network_pause_survives_auto_resume_off(env, monkeypatch):
    """The switch decides whether a timer fires — not whether work is kept."""
    svc, orch, db, mp = env
    import api.routes.projects as projects
    monkeypatch.setenv(ct.AUTO_RESUME_ENV, "0")

    async def timing_out(project_id, request):
        raise TimeoutError("timed out")

    monkeypatch.setattr(projects, "_chat_turn_impl", timing_out)

    async def main():
        rec = await svc.submit("p1", "超时的任务")
        await settle(svc._runtime[rec["id"]].task)
        row = svc.get(rec["id"])
        assert row["status"] == "paused", row
        assert row["checkpoint"]["reason"] == "network"
        assert not svc._retry_tasks, "the timer must stay off"

    run(main())


def test_open_list_includes_recent_failures_but_not_old_ones(env):
    """A dead task is reachable work; a two-day-old corpse is just noise."""
    svc, orch, db, _ = env
    now = time.time()
    db.save_chat_task({
        "id": "ct-live", "project_id": "p1", "status": "running",
        "message": "在跑的任务", "created_at": now - 60,
    })
    db.save_chat_task({
        "id": "ct-recent", "project_id": "p1", "status": "failed",
        "message": "刚断的任务", "created_at": now - 120,
        "error": "500: Connection error.",
        "checkpoint": {"reason": "failed", "steps": [{"tool": "terminal"}]},
    })
    db.save_chat_task({
        "id": "ct-old", "project_id": "p1", "status": "failed",
        "message": "前天的任务", "created_at": now - 9 * 3600,
        "checkpoint": {"reason": "failed"},
    })
    _retired_at(db, "ct-old", now - 9 * 3600)

    ids = [r["id"] for r in svc.list_open()]
    assert ids == ["ct-live", "ct-recent"], ids


def test_cancel_is_terminal_and_checkpointed(env, monkeypatch):
    svc, orch, db, _ = env
    import api.routes.projects as projects

    async def slow_impl(project_id, request):
        await asyncio.sleep(30)

    monkeypatch.setattr(projects, "_chat_turn_impl", slow_impl)

    async def main():
        rec = await svc.submit("p1", "会被取消")
        task = svc._runtime[rec["id"]].task
        await asyncio.sleep(0)
        cancelled = await svc.cancel(rec["id"])
        assert cancelled["status"] == "cancelled"
        assert cancelled["checkpoint"]["reason"] == "cancelled"
        await settle(task)
        assert svc.get(rec["id"])["status"] == "cancelled"

    run(main())


def test_reconcile_parks_orphans_after_restart(env):
    svc, orch, db, _ = env
    db.save_chat_task({
        "id": "ct-orphan", "project_id": "p1", "status": "running",
        "message": "还没做完", "checkpoint": {}, "progress": {"steps": 4},
    })
    db.save_chat_task({
        "id": "ct-done", "project_id": "p1", "status": "succeeded",
        "message": "已完成", "checkpoint": {}, "progress": {},
    })
    assert svc.reconcile() == 1
    orphan = db.load_chat_task("ct-orphan")
    assert orphan["status"] == "paused"
    assert orphan["checkpoint"]["reason"] == "restart"
    assert db.load_chat_task("ct-done")["status"] == "succeeded"


def test_idle_watchdog_pauses_only_after_no_progress(env, monkeypatch):
    svc, orch, db, mp = env
    import api.routes.projects as projects
    mp.setattr(ct, "WATCHDOG_TICK_S", 0.01)
    mp.setenv("KAIROS_CHAT_TASK_IDLE_S", "0.03")
    started = asyncio.Event()

    async def slow_impl(project_id, request):
        started.set()
        await asyncio.sleep(30)

    monkeypatch.setattr(projects, "_chat_turn_impl", slow_impl)

    async def main():
        rec = await svc.submit("p1", "卡住的任务")
        task = svc._runtime[rec["id"]].task
        await started.wait()
        # A reasoning tail is activity, but NOT substantive progress: it must
        # not keep resetting the idle clock.
        for _ in range(3):
            await orch.message_bus.publish(
                Message(topic="agent.thinking", content="…"))
            await asyncio.sleep(0.02)
        await settle(task)
        final = svc.get(rec["id"])
        assert final["status"] == "paused"
        assert final["checkpoint"]["reason"] == "idle"
        assert ct.TOPIC_PAUSED in orch.message_bus.topics()

    run(main())


def test_chain_deadline_watchdog_pauses_without_retry(env, monkeypatch):
    """A chain past its total wall-clock budget is paused, not retried.

    The deadline is wall time from the chain's first row, so a 0.5s cap
    fires mid-turn. The checkpoint (steps included) survives, the pause
    carries the ``chain_deadline`` kind with the ``manual`` action (never
    ``timeout``/``retry``), and no retry is scheduled — a retry would
    re-enter the same expired chain.
    """
    svc, orch, db, mp = env
    import api.routes.projects as projects
    mp.setattr(ct, "WATCHDOG_TICK_S", 0.01)
    mp.setenv("KAIROS_CHAT_TASK_CHAIN_DEADLINE_S", "0.5")
    started = asyncio.Event()

    async def slow_impl(project_id, request):
        started.set()
        await asyncio.sleep(30)

    monkeypatch.setattr(projects, "_chat_turn_impl", slow_impl)

    async def main():
        rec = await svc.submit("p1", "超过总时长的任务")
        task = svc._runtime[rec["id"]].task
        await started.wait()
        await orch.message_bus.publish(
            Message(topic="tool.call", content="Calling terminal({...})",
                    metadata={"task_id": rec["id"]}))
        await orch.message_bus.publish(
            Message(topic="tool.result", content="terminal: OK",
                    metadata={"task_id": rec["id"]}))
        await asyncio.sleep(0.8)  # past the 0.5s chain deadline
        await settle(task)
        final = svc.get(rec["id"])
        assert final["status"] == "paused"
        ckpt = final["checkpoint"]
        assert ckpt["reason"] == "chain_deadline"
        assert ckpt["steps"]  # the work done so far is preserved
        assert ckpt["steps"][-1]["tool"] == "terminal"
        assert ckpt["chain_started_wall"] == pytest.approx(
            rec["created_at"], abs=2.0)
        assert ckpt["failure_kind"] == "chain_deadline"
        assert ckpt["failure_action"] == "manual"
        paused = [m for m in orch.message_bus.events
                  if m.topic == ct.TOPIC_PAUSED][-1]
        assert "总时长上限" in paused.content
        assert paused.metadata["failure_kind"] == "chain_deadline"
        assert paused.metadata["retry_left"] == 0
        # No automatic retry was scheduled, and no child turn exists.
        assert svc._retry_tasks == set()
        assert len(svc.list("p1")) == 1

    run(main())


def test_chain_deadline_zero_disables(env, monkeypatch):
    """``KAIROS_CHAT_TASK_CHAIN_DEADLINE_S=0`` means no total-time cap."""
    svc, orch, db, mp = env
    import api.routes.projects as projects
    mp.setattr(ct, "WATCHDOG_TICK_S", 0.01)
    mp.setenv("KAIROS_CHAT_TASK_CHAIN_DEADLINE_S", "0")
    mp.setenv("KAIROS_CHAT_TASK_IDLE_S", "2.0")
    started = asyncio.Event()

    async def working_impl(project_id, request):
        started.set()
        for _ in range(6):
            await orch.message_bus.publish(Message(
                topic="tool.result", content="terminal: OK"))
            await asyncio.sleep(0.05)
        return {"reply": "长任务完成"}

    monkeypatch.setattr(projects, "_chat_turn_impl", working_impl)

    async def main():
        rec = await svc.submit("p1", "关掉总时长上限的长任务")
        task = svc._runtime[rec["id"]].task
        await started.wait()
        await settle(task)
        assert svc.get(rec["id"])["status"] == "succeeded"
        assert ct.TOPIC_PAUSED not in orch.message_bus.topics()

    run(main())


def test_resume_inherits_chain_start_without_resetting_clock(env, monkeypatch):
    """A resume carries the parent's chain start into the child turn.

    The clock must not restart on every hop, or a chain could run for ever
    one resume at a time. Rows written before the chain clock existed fall
    back to their ``created_at``.
    """
    svc, orch, db, _ = env
    import api.routes.projects as projects
    monkeypatch.setenv("KAIROS_CHAT_TASK_CHAIN_DEADLINE_S", "3600")

    async def fake_impl(project_id, request):
        return {"reply": "续跑完成"}

    monkeypatch.setattr(projects, "_chat_turn_impl", fake_impl)
    t0 = time.time() - 10
    db.save_chat_task({
        "id": "ct-chain-a", "project_id": "p1", "status": "paused",
        "message": "研究 8 个仓库", "attachments": [], "result": "",
        "error": "", "progress": {"steps": 2},
        "checkpoint": {"steps": [{"tool": "terminal"}, {"tool": "file_read"}],
                       "last_tool": "file_read", "reason": "idle",
                       "chain_started_wall": t0},
        "heartbeat_at": time.time(), "created_at": t0,
        "updated_at": time.time(), "parent_task_id": "",
    })
    t1 = time.time() - 20
    db.save_chat_task({
        "id": "ct-chain-b", "project_id": "p1", "status": "paused",
        "message": "研究另外 8 个仓库", "attachments": [], "result": "",
        "error": "", "progress": {"steps": 1},
        "checkpoint": {"steps": [{"tool": "terminal"}],
                       "last_tool": "terminal", "reason": "idle"},
        "heartbeat_at": time.time(), "created_at": t1,
        "updated_at": time.time(), "parent_task_id": "",
    })

    async def main():
        child_a = await svc.resume("ct-chain-a")
        assert child_a["parent_task_id"] == "ct-chain-a"
        await settle(svc._runtime[child_a["id"]].task)
        assert svc.get(child_a["id"])["checkpoint"][
            "chain_started_wall"] == pytest.approx(t0)
        child_b = await svc.resume("ct-chain-b")
        assert child_b["parent_task_id"] == "ct-chain-b"
        await settle(svc._runtime[child_b["id"]].task)
        # No chain clock on the old row: the row's birth is the chain start.
        assert svc.get(child_b["id"])["checkpoint"][
            "chain_started_wall"] == pytest.approx(t1)

    run(main())


def test_resume_refuses_expired_chain_without_starting_a_turn(env, monkeypatch):
    """Resuming a chain past its deadline pauses it instead of a new turn."""
    svc, orch, db, _ = env
    import api.routes.projects as projects
    monkeypatch.setenv("KAIROS_CHAT_TASK_CHAIN_DEADLINE_S", "5")
    seen = []

    async def fake_impl(project_id, request):
        seen.append(request.message)
        return {"reply": "不该跑到这里"}

    monkeypatch.setattr(projects, "_chat_turn_impl", fake_impl)
    t0 = time.time() - 10  # chain started 10s ago; the cap is 5s
    db.save_chat_task({
        "id": "ct-expired", "project_id": "p1", "status": "paused",
        "message": "研究 8 个仓库", "attachments": [], "result": "",
        "error": "", "progress": {"steps": 2},
        "checkpoint": {"steps": [{"tool": "terminal"}, {"tool": "file_read"}],
                       "last_tool": "file_read", "reason": "idle",
                       "chain_started_wall": t0},
        "heartbeat_at": time.time(), "created_at": t0,
        "updated_at": time.time(), "parent_task_id": "",
    })

    async def main():
        result = await svc.resume("ct-expired")
        return result

    result = run(main())
    assert result["id"] == "ct-expired"  # the parent row, not a child turn
    assert result["status"] == "paused"
    assert result["checkpoint"]["reason"] == "chain_deadline"
    assert result["checkpoint"]["failure_kind"] == "chain_deadline"
    # "manual", not "timeout"'s "retry": this pause never auto-retries.
    assert result["checkpoint"]["failure_action"] == "manual"
    assert result["checkpoint"]["steps"]  # checkpoint preserved
    assert seen == []  # no new turn was started
    assert len(svc.list("p1")) == 1  # no child row was created
    paused = [m for m in orch.message_bus.events
              if m.topic == ct.TOPIC_PAUSED][-1]
    assert "总时长上限" in paused.content


def test_progress_event_resets_idle_clock(env, monkeypatch):
    """A tool call IS progress — a healthy long task must never be retired."""
    svc, orch, db, mp = env
    import api.routes.projects as projects
    mp.setattr(ct, "WATCHDOG_TICK_S", 0.01)
    # Generous headroom: the whole simulated turn runs ~0.3s, the idle
    # budget is 2s. Under a loaded CI machine the event loop can stall
    # between publishes; a sub-100ms budget turned scheduling jitter into
    # a spurious idle pause (seen once in a full-suite run).
    mp.setenv("KAIROS_CHAT_TASK_IDLE_S", "2.0")
    started = asyncio.Event()

    async def working_impl(project_id, request):
        started.set()
        for _ in range(6):
            await orch.message_bus.publish(Message(
                topic="tool.result", content="terminal: OK"))
            await asyncio.sleep(0.05)
        return {"reply": "长任务完成"}

    monkeypatch.setattr(projects, "_chat_turn_impl", working_impl)

    async def main():
        rec = await svc.submit("p1", "健康的长任务")
        task = svc._runtime[rec["id"]].task
        await started.wait()
        await settle(task)
        assert svc.get(rec["id"])["status"] == "succeeded"
        assert ct.TOPIC_PAUSED not in orch.message_bus.topics()

    run(main())


def test_running_task_persists_its_steps_before_any_pause(env, monkeypatch):
    """A restart must still know what was done — steps go to disk while live.

    Before this, the checkpoint was only written by ``pause()``. A process
    restart therefore lost the step list, the resume prompt said "0 steps
    done", and the model re-investigated the whole workspace.
    """
    svc, orch, db, mp = env
    import api.routes.projects as projects
    mp.setattr(ct, "WATCHDOG_TICK_S", 0.01)
    started = asyncio.Event()

    async def slow_impl(project_id, request):
        started.set()
        await asyncio.sleep(30)

    monkeypatch.setattr(projects, "_chat_turn_impl", slow_impl)

    async def main():
        rec = await svc.submit("p1", "长时间任务")
        task = svc._runtime[rec["id"]].task
        await started.wait()
        await orch.message_bus.publish(
            Message(topic="tool.call", content="Calling terminal({...})",
                    metadata={"task_id": rec["id"]}))
        await orch.message_bus.publish(
            Message(topic="tool.result", content="terminal: OK",
                    metadata={"task_id": rec["id"]}))
        for _ in range(200):
            row = svc.get(rec["id"])
            if (row or {}).get("checkpoint", {}).get("steps"):
                break
            await asyncio.sleep(0.01)
        row = svc.get(rec["id"])
        assert row["status"] == "running"
        assert row["checkpoint"]["steps"][-1]["tool"] == "terminal"
        assert row["checkpoint"]["steps"][-1]["ok"] is True
        assert row["checkpoint"]["reason"] == ""  # still live, not paused
        await svc.cancel(rec["id"])
        await settle(task)

    run(main())


def test_restart_auto_resumes_the_interrupted_task(env, monkeypatch):
    """A restart is not a user decision: the task should pick itself back up."""
    svc, orch, db, mp = env
    import api.routes.projects as projects
    seen = []

    async def fake_impl(project_id, request):
        seen.append(request.message)
        return {"reply": "接着做完了"}

    monkeypatch.setattr(projects, "_chat_turn_impl", fake_impl)
    db.save_chat_task({
        "id": "ct-orphan", "project_id": "p1", "status": "running",
        "message": "研究 skills", "attachments": [], "result": "", "error": "",
        "checkpoint": {"steps": [{"tool": "terminal"}], "last_tool": "terminal",
                       "original_message": "研究 skills"},
        "progress": {"steps": 1},
    })
    assert svc.reconcile() == 1
    assert svc.get("ct-orphan")["checkpoint"]["reason"] == "restart"

    async def main():
        revived = await svc.resume_after_restart(delay=0)
        assert revived == ["ct-orphan"]
        # The attempt counter rides along, or a crash loop would resurrect the
        # same work forever.
        assert svc.get("ct-orphan")["checkpoint"]["auto_resumed"] == 1
        child = next(r for r in svc.list("p1", limit=10)
                     if r.get("parent_task_id") == "ct-orphan")
        assert child["id"] != "ct-orphan"
        for _ in range(200):
            if svc.get(child["id"])["status"] in ("succeeded", "failed"):
                break
            await asyncio.sleep(0.01)
        assert "继续上一轮" in seen[-1]
        assert "研究 skills" in seen[-1]
        assert svc.get(child["id"])["status"] == "succeeded"

    run(main())


def test_auto_resume_is_capped_and_switchable(env, monkeypatch):
    svc, orch, db, mp = env
    import api.routes.projects as projects

    async def fake_impl(project_id, request):
        return {"reply": "x"}

    monkeypatch.setattr(projects, "_chat_turn_impl", fake_impl)
    db.save_chat_task({
        "id": "ct-tired", "project_id": "p1", "status": "running",
        "message": "反复重启的任务", "attachments": [], "result": "",
        "error": "",
        "checkpoint": {"auto_resumed": ct.AUTO_RESUME_MAX_ATTEMPTS},
        "progress": {"steps": 1},
    })
    assert svc.reconcile() == 1
    assert run(svc.resume_after_restart(delay=0)) == []
    assert svc.get("ct-tired")["status"] == "paused"

    # And the whole behaviour can be turned off for an unattended machine.
    db.save_chat_task({
        "id": "ct-plain", "project_id": "p1", "status": "running",
        "message": "另一个任务", "attachments": [], "result": "", "error": "",
        "checkpoint": {}, "progress": {},
    })
    svc.reconcile()
    mp.setenv("KAIROS_CHAT_TASK_AUTO_RESUME", "0")
    assert run(svc.resume_after_restart(delay=0)) == []
    assert svc.get("ct-plain")["status"] == "paused"


def test_resume_retires_the_parent_from_the_open_list(env, monkeypatch):
    """A handed-off parent must not linger as a phantom "paused" row.

    Every resume creates a child. If the parent stayed ``paused`` it stayed in
    the pill for ever, so finished work looked like work that never finished.
    """
    svc, orch, db, mp = env
    import api.routes.projects as projects
    release = asyncio.Event()

    async def blocking_impl(project_id, request):
        await release.wait()
        return {"reply": "ok"}

    monkeypatch.setattr(projects, "_chat_turn_impl", blocking_impl)
    db.save_chat_task({
        "id": "ct-parent", "project_id": "p1", "status": "paused",
        "message": "改写整个模块", "attachments": [], "result": "",
        "error": "",
        "checkpoint": {"steps": [{"tool": "terminal"}], "reason": "restart"},
        "progress": {"steps": 1},
    })

    async def main():
        child = await svc.resume("ct-parent")
        assert svc.get("ct-parent")["status"] == "resumed"
        open_ids = [r["id"] for r in svc.list_open()]
        assert "ct-parent" not in open_ids
        assert child["id"] in open_ids
        release.set()
        await settle(svc._runtime[child["id"]].task)
        assert svc.get(child["id"])["status"] == "succeeded"

    run(main())


def test_reconcile_offers_previously_parked_restart_tasks(env, monkeypatch):
    """A row parked by an earlier boot is still "resuming automatically".

    The pill promises that for every restart-parked row, so boot has to keep
    offering them — otherwise an upgrade leaves the old row waiting for ever.
    """
    svc, orch, db, mp = env
    import api.routes.projects as projects

    async def fake_impl(project_id, request):
        return {"reply": "ok"}

    monkeypatch.setattr(projects, "_chat_turn_impl", fake_impl)
    db.save_chat_task({
        "id": "ct-old", "project_id": "p1", "status": "paused",
        "message": "昨天被打断的活", "attachments": [], "result": "",
        "error": "",
        "checkpoint": {"steps": [{"tool": "terminal"}], "reason": "restart",
                       "auto_resumed": 0},
        "progress": {"steps": 1}, "updated_at": time.time(),
    })

    async def main():
        assert svc.reconcile() == 0  # nothing new to park
        assert "ct-old" in svc._orphans
        assert await svc.resume_after_restart(delay=0) == ["ct-old"]
        child = next(r for r in svc.list("p1", limit=10)
                     if r.get("parent_task_id") == "ct-old")
        for _ in range(200):
            if svc.get(child["id"])["status"] in ("succeeded", "failed"):
                break
            await asyncio.sleep(0.01)
        assert svc.get(child["id"])["status"] == "succeeded"

    run(main())


def test_a_parent_that_was_already_continued_is_not_revived(env):
    """An old paused parent with a child is history — never re-run its work."""
    svc, orch, db, mp = env
    db.save_chat_task({
        "id": "ct-parent", "project_id": "p1", "status": "paused",
        "message": "旧任务", "attachments": [], "result": "", "error": "",
        "checkpoint": {"steps": [{"tool": "terminal"}], "reason": "restart"},
        "progress": {"steps": 1}, "updated_at": time.time(),
    })
    db.save_chat_task({
        "id": "ct-child", "project_id": "p1", "status": "succeeded",
        "message": "继续上一轮…", "attachments": [], "result": "done",
        "error": "", "checkpoint": {}, "progress": {},
        "parent_task_id": "ct-parent",
    })
    assert svc.reconcile() == 0
    assert svc.get("ct-parent")["status"] == "resumed"
    assert "ct-parent" not in svc._orphans
    assert run(svc.resume_after_restart(delay=0)) == []


# ---------------------------------------------------------------- REST surface
def test_rest_routes_create_pause_resume(env, monkeypatch):
    svc, orch, db, _ = env
    import api.routes.projects as projects

    async def slow_impl(project_id, request):
        await asyncio.sleep(30)

    monkeypatch.setattr(projects, "_chat_turn_impl", slow_impl)

    async def main():
        from api.routes.chat_tasks import (
            submit_chat_task, pause_chat_task, resume_chat_task,
            list_chat_tasks, SubmitTaskRequest,
        )
        created = await submit_chat_task(
            "p1", SubmitTaskRequest(message="写报告", attachments=["a.md"]))
        tid = created["task"]["id"]
        first_task = svc._runtime[tid].task
        assert created["accepted"] is True
        assert created["task"]["status"] == "queued"
        paused = await pause_chat_task("p1", tid, reason="user")
        assert paused["task"]["status"] == "paused"
        active = await list_chat_tasks("p1", active_only=True)
        assert any(t["id"] == tid for t in active["tasks"])
        resumed = await resume_chat_task("p1", tid)
        child_id = resumed["task"]["id"]
        child_task = svc._runtime[child_id].task
        assert resumed["task"]["parent_task_id"] == tid
        assert child_id != tid
        # Cancel both so no orphan task lingers after the test.
        await svc.cancel(tid)
        await svc.cancel(child_id)
        await settle(first_task)
        await settle(child_task)

    run(main())


def test_http_task_endpoints_are_wired(env, monkeypatch):
    """Real FastAPI routing (not just direct function calls)."""
    svc, orch, db, _ = env
    from fastapi.testclient import TestClient
    from api.app import app

    async def fake_submit(project_id, message, *, attachments=None,
                           voice_mode=False, parent_task_id="",
                           resume_attempts=0, resume_log=None,
                           inherited_usage=None, client_request_id="",
                           chain_started_wall=None):
        # chain_started_wall is passed by resume() on the handoff; the stub
        # accepts it so the HTTP wiring test stays aligned with submit()'s
        # production signature.
        rec = {
            "id": "ct-http" if not parent_task_id else "ct-http-child",
            "project_id": project_id, "status": "queued", "message": message,
            "attachments": list(attachments or []), "voice_mode": "",
            "result": "", "error": "", "checkpoint": {}, "progress": {},
            "heartbeat_at": time.time(), "parent_task_id": parent_task_id,
        }
        db.save_chat_task(rec)
        return rec

    monkeypatch.setattr(svc, "submit", fake_submit)
    # No ``with``: skipping lifespan keeps this test away from the real
    # orchestrator / startup reconciliation.
    client = TestClient(app)

    created = client.post("/api/projects/p1/chat/tasks",
                          json={"message": "写报告", "attachments": []})
    assert created.status_code == 202, created.text
    tid = created.json()["task"]["id"]
    assert tid == "ct-http"

    listed = client.get("/api/projects/p1/chat/tasks?active_only=true")
    assert listed.status_code == 200
    assert any(t["id"] == tid for t in listed.json()["tasks"])

    paused = client.post(f"/api/projects/p1/chat/tasks/{tid}/pause?reason=user")
    assert paused.status_code == 200
    assert paused.json()["task"]["status"] == "paused"

    resumed = client.post(f"/api/projects/p1/chat/tasks/{tid}/resume")
    assert resumed.status_code == 200
    assert resumed.json()["task"]["parent_task_id"] == tid

    cancelled = client.post(f"/api/projects/p1/chat/tasks/{tid}/cancel")
    assert cancelled.status_code == 200
    # Finding #7: resume() now claims the handoff with a CAS, so this parent
    # is already terminal (resumed). Cancel must not resurrect it.
    assert cancelled.json()["task"]["status"] == "resumed"

    # Cross-project list behind the chat header pill. It must follow the same
    # contract as the pill's ×: handed-off work disappears, still-queued work
    # (the resume above created a child) stays, and every row carries the
    # project label the popover renders.
    #
    # Paused work stays too. It is not finished — it is waiting on the user —
    # and the pill is the only surface left that can offer "continue" for it.
    child_paused = client.post(
        "/api/projects/p1/chat/tasks/ct-http-child/pause?reason=idle")
    assert child_paused.status_code == 200
    assert child_paused.json()["task"]["status"] == "paused"

    running = client.get("/api/chat/tasks")
    assert running.status_code == 200, running.text
    rows = running.json()["tasks"]
    ids = [t["id"] for t in rows]
    assert "ct-http" not in ids, "a cancelled task is still reported as running"
    assert "ct-http-child" in ids, "a queued/paused task is missing from the pill"
    assert all("project_name" in t for t in rows)
    assert any(t["status"] == "paused" for t in rows), (
        "a paused task would become unresumable if the pill hid it"
    )
    assert all(t["status"] in ("queued", "running", "paused") for t in rows)
    # The pill tells "waiting for restart recovery" apart from "waiting for
    # you": this one was paused for idling, so no automatic revival is coming.
    assert all("auto_resume_pending" in t for t in rows)
    paused_row = next(t for t in rows if t["id"] == "ct-http-child")
    assert paused_row["auto_resume_pending"] is False

    missing = client.get("/api/projects/p1/chat/tasks/nope")
    assert missing.status_code == 404
    empty = client.post("/api/projects/p1/chat/tasks", json={"message": "  "})
    assert empty.status_code == 400


def test_get_service_is_a_process_singleton(env):
    svc, _, _, _ = env
    assert get_service() is svc


def test_pause_message_reads_as_prose_not_a_status_token():
    assert "idle" not in ct.ChatTaskService._pause_message("idle", [])
    assert "长时间没有进展" in ct.ChatTaskService._pause_message("idle", [])
    assert "长期" not in ct.ChatTaskService._pause_message("user", [])


def test_a_silent_model_call_is_paused_as_retryable_network(env, monkeypatch):
    """「正在思考」for eleven minutes is a provider that will never answer.

    While a call hangs no bus event can arrive, so the idle clock is the only
    thing that ever moves — and it runs for the whole LLM budget (11 min at
    600s). The live registry lets the watchdog name the cause in ~2 minutes,
    record what it was waiting on, and classify it as retryable ("network")
    instead of the unactionable "idle".
    """
    from types import SimpleNamespace

    from kairos.llm import live_calls

    svc, orch, db, mp = env
    import api.routes.projects as projects
    mp.setattr(ct, "WATCHDOG_TICK_S", 0.01)
    # Idle must NOT be the decider: it is set far longer than this test runs.
    mp.setenv("KAIROS_CHAT_TASK_IDLE_S", "60")
    mp.setattr(ct, "model_silence_guard_s", lambda: 0.02)
    # Finding #4: a no-first-token call now uses the *total call budget*, not
    # the streaming silence threshold. Shorten that budget for these tests so
    # they still exercise the watchdog's pause path in milliseconds.
    mp.setattr(ct, "_complete_budget_s", lambda: 0.02)
    # No retry timer: this test is about the pause decision, and a 30s retry
    # would outlive the event loop it was created on.
    monkeypatch.setattr(ct, "auto_resume_enabled", lambda: False)
    started = asyncio.Event()
    provider = SimpleNamespace(
        name="openai", config=SimpleNamespace(model="step-5-preview"))

    async def hanging_impl(project_id, request):
        call = live_calls.enter(provider, kind=live_calls.STREAMING)
        call.phase(live_calls.WAITING_FIRST_TOKEN)
        started.set()
        try:
            await asyncio.sleep(30)
        finally:
            call.close()
        return {"reply": "never"}

    monkeypatch.setattr(projects, "_chat_turn_impl", hanging_impl)

    async def main():
        rec = await svc.submit("p1", "等模型的任务")
        task = svc._runtime[rec["id"]].task
        await started.wait()
        await asyncio.sleep(0.15)   # past the (patched) silence guard
        await settle(task)

        final = svc.get(rec["id"])
        assert final["status"] == "paused"
        assert final["checkpoint"]["reason"] == "network"
        # The pause carries the evidence, so "卡在哪" is answerable after the
        # turn is gone (the registry is empty by then).
        live = final["checkpoint"]["live"]
        assert live["model"] == "step-5-preview"
        assert live["phase"] == live_calls.WAITING_FIRST_TOKEN

        paused = [m for m in orch.message_bus.events
                  if m.topic == ct.TOPIC_PAUSED][-1]
        assert "step-5-preview" in paused.content
        assert "没有返回" in paused.content
        live_calls.clear()

    run(main())


# ---------------------------------------------------------------------------
# D-7: deliverables are the completion criterion a resume() must respect
# ---------------------------------------------------------------------------

def test_harvest_deliverables_unions_declaration_and_artifacts(tmp_path):
    (tmp_path / ".kairos-deliverables.txt").write_text(
        "# comment\n\n报告.md\n脚本.py\n", encoding="utf-8")
    result = {"artifacts": [{"path": "报告.md"}, {"path": "extra.csv"},
                            {"path": ""}]}
    got = ct.harvest_deliverables(result, tmp_path)
    # declaration first (the model's claim), then measured artifacts not in it
    assert got == ["报告.md", "脚本.py", "extra.csv"]
    # no declaration file and no result -> nothing, never a guess
    assert ct.harvest_deliverables(None, tmp_path / "nope") == []
    assert ct.harvest_deliverables(None, None) == []


def test_missing_deliverables_judges_real_files_only(tmp_path):
    (tmp_path / "done.md").write_text("内容", encoding="utf-8")
    (tmp_path / "empty.md").write_text("", encoding="utf-8")
    deliverables = ["done.md", "empty.md", "absent.md",
                    str(tmp_path / "done.md"), "../escape.md"]
    missing = ct.missing_deliverables(deliverables, tmp_path)
    # an existing non-empty file is delivered; empty/absent/escaping are not
    assert "done.md" not in missing
    assert "empty.md" in missing and "absent.md" in missing
    assert "../escape.md" in missing
    # absolute path inside the workspace resolves and counts as delivered
    assert str(tmp_path / "done.md") not in missing
    # unresolvable root: nothing verifiable -> everything missing (no
    # false "already done" from a root the service could not resolve)
    assert ct.missing_deliverables(["done.md"], None) == ["done.md"]


def test_resume_with_all_deliverables_present_succeeds_without_a_turn(
        env, monkeypatch, tmp_path):
    """The 11-09 loop: a finished task kept being resumed for ever.

    With the deliverable list in the checkpoint and every file on disk,
    resume() must close the task as succeeded instead of starting a child.
    """
    svc, orch, db, _ = env
    (tmp_path / "报告.md").write_text("# 报告\n", encoding="utf-8")
    rec = {"id": "ct-d7a", "project_id": "p1", "status": "paused",
           "message": "写报告", "attachments": [], "voice_mode": "",
           "result": "", "error": "",
           "checkpoint": {"reason": "idle", "steps": [],
                          "deliverables": ["报告.md"]},
           "progress": {"steps": 1, "last_tool": "file_write"},
           "heartbeat_at": time.time(), "created_at": time.time(),
           "updated_at": time.time(), "parent_task_id": ""}
    db.save_chat_task(rec)
    monkeypatch.setattr(svc, "_project_root", lambda pid: tmp_path)

    async def main():
        child = await svc.resume("ct-d7a")
        return child

    child = run(main())
    assert child["id"] == "ct-d7a"          # the parent row, not a child turn
    assert child["status"] == "succeeded"
    assert "报告.md" in child["result"]
    assert "已达成" in child["result"]


def test_resume_with_missing_deliverables_starts_a_child_and_names_progress(
        env, monkeypatch, tmp_path):
    """Partial delivery: the child turn is told what is already on disk."""
    svc, orch, db, monkey = env
    import api.routes.projects as projects
    started = asyncio.Event()

    async def slow_impl(project_id, request):
        started.set()
        await asyncio.sleep(30)

    monkeypatch.setattr(projects, "_chat_turn_impl", slow_impl)
    (tmp_path / "part.md").write_text("一半", encoding="utf-8")
    rec = {"id": "ct-d7b", "project_id": "p1", "status": "paused",
           "message": "写报告", "attachments": [], "voice_mode": "",
           "result": "", "error": "",
           "checkpoint": {"reason": "idle", "steps": [],
                          "deliverables": ["part.md", "rest.md"]},
           "progress": {"steps": 1, "last_tool": "file_write"},
           "heartbeat_at": time.time(), "created_at": time.time(),
           "updated_at": time.time(), "parent_task_id": ""}
    db.save_chat_task(rec)
    monkeypatch.setattr(svc, "_project_root", lambda pid: tmp_path)

    async def main():
        child = await svc.resume("ct-d7b")
        await started.wait()
        await svc.cancel(child["id"])
        return child

    child = run(main())
    assert child["id"] != "ct-d7b"          # a real child turn was started
    assert child["parent_task_id"] == "ct-d7b"
    # the continuation names what is already on disk so it is not regenerated
    assert "已确认完成的交付物" in child["message"]
    assert "part.md" in child["message"]
    assert "rest.md" not in child["message"].split("已确认完成的交付物")[1]


def test_idle_pause_is_an_auto_retry_reason_but_budget_is_not():
    """Regression 2026-11-24: '跑一点就停，出报告让用户继续' came from the
    idle watchdog pausing with no scheduler behind it. Idle (like network and
    timeout) is a transport/quiet hiccup and must auto-resume on the same
    windowed budget; budget_exceeded and tool_failure_limit deliberately stay
    human-decision pauses with the 继续 affordance.
    """
    assert "idle" in ct.AUTO_RETRY_REASONS
    assert "network" in ct.AUTO_RETRY_REASONS
    assert "timeout" in ct.AUTO_RETRY_REASONS
    assert "budget_exceeded" not in ct.AUTO_RETRY_REASONS
    assert "tool_failure_limit" not in ct.AUTO_RETRY_REASONS

    # The pause message promises an automatic retry for idle, and does NOT
    # promise one for a budget cap.
    idle_msg = ct.ChatTaskService._pause_message("idle", [], retry_left=2)
    assert "自动重试" in idle_msg
    budget_msg = ct.ChatTaskService._pause_message("budget_exceeded", [],
                                                   retry_left=2)
    assert "自动重试" not in budget_msg
    assert "可点击继续" in budget_msg
