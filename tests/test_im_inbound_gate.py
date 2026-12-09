"""Inbound IM traffic: one conversation at a time, and a global cap.

The state this pins
-------------------
Every inbound WeChat / WeCom / IM message is handled by its own asyncio task
(``WeixinChannel._spawn_message_task``; one HTTP request per message on the IM
connector route) so that a turn parked on an approval cannot block the
``/approve`` that releases it.  Unbounded, that means N bots x M messages all
hit the same model quota at the same moment -- the 429 storm the user reported.

``kairos.im_gate`` adds exactly two limits and nothing else:

* **per account, serial** -- one account's turns run one at a time, in arrival
  order (two messages cannot interleave in the same conversation);
* **process-wide, bounded** -- ``KAIROS_IM_MAX_CONCURRENCY`` (default 4) turns
  run at once across every lane; beyond the per-account queue limit the newest
  message is *refused* with a readable answer (``LaneBusy``), never silently
  dropped.

What must NOT change, and is pinned here:

* a single message's reply is byte-identical to the un-gated reply (the gate
  wraps the turn; it does not rewrite it);
* an exception from the gated turn propagates as before and leaves no slot
  held;
* ``/approve`` and ``/stop`` never wait behind a turn -- they are handled
  *before* the gate, which is the whole reason the tasks are spawned.

Everything is a fake: no network, no model, no real WeChat message, no real
account store.
"""
from __future__ import annotations

import asyncio
import logging

import pytest

from kairos.im_gate import (BUSY_REPLY, DEFAULT_GLOBAL_LIMIT, InboundGate,
                            LaneBusy, get_gate, reset_gate)


# --------------------------------------------------------------------------- helpers


def _run(coro):
    return asyncio.run(coro)


class _Recorder:
    """Records (start, end, label) around a fake turn, so overlap is visible."""

    def __init__(self, *, delay: float = 0.02, fail: bool = False) -> None:
        self.events: list = []
        self.active = 0
        self.peak = 0
        self.delay = delay
        # ``fail`` fails the FIRST turn only. The test that uses it is checking
        # that the turn after the failure still gets in, so a recorder that
        # failed every turn would blow up the very thing it is verifying.
        self.fail = fail
        self._already_failed = False
        self.order: list = []

    async def turn(self, label: str) -> str:
        self.events.append(("start", label))
        self.order.append(label)
        self.active += 1
        self.peak = max(self.peak, self.active)
        try:
            await asyncio.sleep(self.delay)
            if self.fail and not self._already_failed:
                self._already_failed = True
                raise RuntimeError(f"boom {label}")
            return f"reply:{label}"
        finally:
            self.active -= 1
            self.events.append(("end", label))


def _overlap(events) -> bool:
    """True when any turn started while another had not ended."""
    active = 0
    for kind, _ in events:
        active += 1 if kind == "start" else -1
        if active > 1:
            return True
    return False


@pytest.fixture(autouse=True)
def clean_gate():
    """Every test gets its own process gate (and leaves none behind)."""
    reset_gate(InboundGate(global_limit=DEFAULT_GLOBAL_LIMIT,
                           account_queue_limit=16))
    yield
    reset_gate()


# --------------------------------------------------------------------------- serial


def test_one_account_is_strictly_serial_in_arrival_order():
    """Five messages, one account: no overlap, and the order is the sender's."""
    gate = InboundGate(global_limit=4, account_queue_limit=16)
    rec = _Recorder(delay=0.02)

    async def go():
        async def one(i):
            async with gate.inbound("acct-a", lane="weixin", chat_id="c1"):
                return await rec.turn(f"m{i}")

        return await asyncio.gather(*(one(i) for i in range(5)))

    assert _run(go()) == [f"reply:m{i}" for i in range(5)]
    assert rec.peak == 1, f"same-account turns overlapped: {rec.events}"
    assert not _overlap(rec.events), rec.events
    assert rec.order == ["m0", "m1", "m2", "m3", "m4"], rec.order


def test_two_accounts_do_run_concurrently():
    """The serial rule is per account -- not a global lock in disguise."""
    gate = InboundGate(global_limit=4, account_queue_limit=16)
    rec = _Recorder(delay=0.05)

    async def go():
        async def one(acct, label):
            async with gate.inbound(acct, lane="weixin", chat_id="c"):
                return await rec.turn(label)

        return await asyncio.gather(one("a", "a1"), one("b", "b1"))

    assert _run(go()) == ["reply:a1", "reply:b1"]
    assert rec.peak == 2, f"two accounts did not overlap: {rec.events}"


# --------------------------------------------------------------------------- cap


def test_global_cap_holds_across_accounts():
    """8 messages over 4 accounts with a cap of 2: never 3 at once, never 1."""
    gate = InboundGate(global_limit=2, account_queue_limit=16)
    rec = _Recorder(delay=0.02)

    async def go():
        async def one(acct, label):
            async with gate.inbound(acct, lane="im", chat_id="c"):
                return await rec.turn(label)

        jobs = [one(f"acct{i % 4}", f"m{i}") for i in range(8)]
        return await asyncio.gather(*jobs)

    assert _run(go()) == [f"reply:m{i}" for i in range(8)]
    assert rec.peak <= 2, f"global cap of 2 was exceeded: peak={rec.peak}"
    assert rec.peak == 2, f"the cap idled: peak={rec.peak} (expected 2)"
    assert gate.stats()["peak_running"] == 2


def test_cap_is_configurable_by_env(monkeypatch):
    monkeypatch.setenv("KAIROS_IM_MAX_CONCURRENCY", "2")
    monkeypatch.setenv("KAIROS_IM_ACCOUNT_QUEUE_LIMIT", "3")
    gate = InboundGate()
    assert gate.global_limit == 2
    assert gate.account_queue_limit == 3


def test_bad_env_falls_back_and_says_so(monkeypatch, caplog):
    monkeypatch.setenv("KAIROS_IM_MAX_CONCURRENCY", "many")
    with caplog.at_level(logging.WARNING, logger="kairos.im_gate"):
        gate = InboundGate()
    assert gate.global_limit == DEFAULT_GLOBAL_LIMIT
    assert "IM_GATE_BAD_CONFIG" in "\n".join(r.getMessage()
                                             for r in caplog.records)


# --------------------------------------------------------------------------- refuse


def test_full_account_queue_is_refused_not_queued_forever(caplog):
    """Queue limit 1: the third message is refused, and the reason is logged."""
    gate = InboundGate(global_limit=4, account_queue_limit=1)
    seen: list = []

    async def go():
        release = asyncio.Event()

        async def slow(label):
            async with gate.inbound("acct", lane="weixin", chat_id="c"):
                seen.append(label)
                await release.wait()
                return label

        async def quick(label):
            async with gate.inbound("acct", lane="weixin", chat_id="c"):
                seen.append(label)
                return label

        first = asyncio.create_task(slow("first"))     # holds the account
        await asyncio.sleep(0.02)
        second = asyncio.create_task(quick("second"))  # waits: depth 1 == limit
        await asyncio.sleep(0.02)
        with caplog.at_level(logging.WARNING, logger="kairos.im_gate"):
            with pytest.raises(LaneBusy) as err:
                await quick("third")
        release.set()
        await asyncio.gather(first, second)
        return err.value

    busy = _run(go())
    assert busy.account_id == "acct"
    assert busy.depth == 1 and busy.limit == 1, (busy.depth, busy.limit)
    assert seen == ["first", "second"], seen       # "third" never ran
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert "IM_GATE_REJECT" in text, text
    assert "reason=account-queue-full" in text, text


def test_queueing_and_running_are_logged(caplog):
    """Waiting for the account lock leaves a greppable trace."""
    gate = InboundGate(global_limit=4, account_queue_limit=16)

    async def go():
        release = asyncio.Event()

        async def slow():
            async with gate.inbound("acct", lane="im", chat_id="c"):
                await release.wait()

        first = asyncio.create_task(slow())
        await asyncio.sleep(0.02)
        second = asyncio.create_task(slow())
        await asyncio.sleep(0.02)
        release.set()
        await asyncio.gather(first, second)

    with caplog.at_level(logging.INFO, logger="kairos.im_gate"):
        _run(go())
    text = "\n".join(r.getMessage() for r in caplog.records)
    for marker in ("IM_GATE_QUEUED", "IM_GATE_RUNNING", "IM_GATE_DONE"):
        assert marker in text, (marker, text)


# --------------------------------------------------------------------------- no behaviour change


def test_single_message_reply_is_byte_identical():
    """The gate wraps the turn; the reply string is exactly what it was.

    ``reply:hello`` is the un-gated answer of this fake, character for
    character -- no prefix, no suffix, no "queued" decoration.
    """
    gate = InboundGate(global_limit=4, account_queue_limit=16)

    async def go():
        async with gate.inbound("acct", lane="weixin", chat_id="c"):
            return "reply:" + "hello"

    assert _run(go()) == "reply:hello"


def test_exception_propagates_and_releases_the_slot():
    """A failing turn must not hold the account or leak a concurrency slot."""
    gate = InboundGate(global_limit=1, account_queue_limit=16)
    rec = _Recorder(delay=0.0, fail=True)

    async def go():
        with pytest.raises(RuntimeError):
            async with gate.inbound("acct", lane="weixin", chat_id="c"):
                await rec.turn("boom")
        # The account is free again, and the single global slot is back.
        async with gate.inbound("acct", lane="weixin", chat_id="c"):
            await rec.turn("after")
        return gate.stats()

    stats = _run(go())
    assert stats["running"] == 0, stats
    assert stats["accounts"] == {}, stats     # idle accounts are dropped
    assert rec.order == ["boom", "after"]


def test_cancellation_while_queued_leaves_no_phantom_waiter():
    """Cancelling a waiter must not leave the account permanently "busy"."""
    gate = InboundGate(global_limit=4, account_queue_limit=16)

    async def go():
        release = asyncio.Event()

        async def slow():
            async with gate.inbound("acct", lane="weixin", chat_id="c"):
                await release.wait()

        first = asyncio.create_task(slow())
        await asyncio.sleep(0.02)
        second = asyncio.create_task(slow())
        await asyncio.sleep(0.02)
        second.cancel()                      # cancelled while queued
        with pytest.raises(asyncio.CancelledError):
            await second
        release.set()
        await first
        # The account can be used again: the lock was never held by the waiter.
        async with gate.inbound("acct", lane="weixin", chat_id="c"):
            pass
        return gate.stats()

    stats = _run(go())
    assert stats["running"] == 0, stats


def test_gate_survives_a_new_event_loop():
    """uvicorn reload / a second ``asyncio.run`` must not hit "different loop"."""
    gate = InboundGate(global_limit=2, account_queue_limit=4)

    async def one():
        async with gate.inbound("acct", lane="im", chat_id="c"):
            return "ok"

    assert _run(one()) == "ok"
    assert _run(one()) == "ok"       # a brand-new loop, same gate object
    assert _run(one()) == "ok"


def test_get_gate_is_process_wide():
    """One cap for every lane: three callers must see the same object."""
    assert get_gate() is get_gate()


# --------------------------------------------------------------------------- the real lane


class _FakeCoder:
    def __init__(self) -> None:
        self.calls: list = []

    async def chat(self, text: str, **kwargs) -> str:
        self.calls.append(text)
        return f"coder: {text}"


class _FakeProject:
    def __init__(self, root) -> None:
        self.id = "wxgate01"
        self.name = "微信闸门"
        self.workspace = root
        self.work_dir = str(root)
        self.coder = _FakeCoder()


class _FakeOrchestrator:
    def __init__(self, project) -> None:
        self._project = project
        self.message_bus = None
        self._db = None

    def get_project(self, project_id: str):
        return self._project if project_id == self._project.id else None

    def create_project(self, name: str, description: str, work_dir: str = ""):
        return self._project

    def list_projects(self):
        return [self._project]


class _ScriptedClient:
    """A tool-less model that answers ``llm: <last user text>`` immediately.

    The point is that the answer is produced *inside* the gated turn and comes
    back unchanged: any gate decoration, prefix or re-ordering would show up in
    the assertion.
    """

    def __init__(self) -> None:
        self.active = 0
        self.peak = 0
        self.seen: list = []

    async def complete(self, messages, tools=None):
        from kairos.llm.base import LLMResponse

        user = ""
        for m in messages:
            if getattr(m, "role", "") == "user":
                user = getattr(m, "content", "") or ""
        self.seen.append(user)
        self.active += 1
        self.peak = max(self.peak, self.active)
        try:
            await asyncio.sleep(0.02)
            return LLMResponse(content=f"llm: {user}", model="fake",
                               tool_calls=None)
        finally:
            self.active -= 1


def _weixin_dispatch(tmp_path, monkeypatch, *, client=None):
    from api.routes.weixin import make_dispatch
    from kairos.weixin_ilink import WeixinAccountStore
    from kairos.skeleton import service as svc

    store = WeixinAccountStore(tmp_path / "wx.db")
    _run(store.init())
    root = tmp_path / "ws"
    root.mkdir()
    project = _FakeProject(root)
    _run(store.bind("acct", "chat", project.id))
    client = client or _ScriptedClient()
    monkeypatch.setattr(svc, "default_tool_client", lambda: client)
    monkeypatch.setattr(svc, "load_chat_history", lambda *a, **k: [])
    return make_dispatch(_FakeOrchestrator(project), store), project, client


def test_weixin_dispatch_reply_is_unchanged_and_one_turn_at_a_time(
        tmp_path, monkeypatch):
    """Through the real ``make_dispatch``: same reply text, serial turns.

    Two messages on one account: each answer is the model's own text (no gate
    decoration) and the model never saw two same-account turns at once.
    """
    dispatch, project, client = _weixin_dispatch(tmp_path, monkeypatch)
    gate = reset_gate(InboundGate(global_limit=4, account_queue_limit=16))

    async def go():
        return await asyncio.gather(dispatch("acct", "chat", "hello"),
                                    dispatch("acct", "chat", "again"))

    assert _run(go()) == ["llm: hello", "llm: again"]
    assert client.peak == 1, "two turns of one account overlapped"
    assert gate.stats()["running"] == 0


def test_weixin_dispatch_answers_busy_when_the_queue_is_full(
        tmp_path, monkeypatch):
    """A refused message gets a readable answer, and the model is not called."""
    dispatch, project, client = _weixin_dispatch(tmp_path, monkeypatch)
    gate = reset_gate(InboundGate(global_limit=4, account_queue_limit=1))

    async def _wait_until(pred, *, limit: int = 500) -> None:
        """Poll a gate fact rather than sleeping a fixed slice."""
        for _ in range(limit):
            if pred():
                return
            await asyncio.sleep(0.001)
        raise AssertionError("the gate never reached the expected state")

    def _a_turn_is_queued() -> bool:
        return bool(gate.stats()["accounts"].get("acct", {}).get("waiting"))

    async def _hold_a_second_turn() -> None:
        """Queues behind the turn below, taking the account's one queue slot.

        The scenario used to be built from two created dispatch tasks plus two
        fixed 5 ms sleeps. That lost its race often: the second task could be
        the one refused (its setup had not reached the gate yet) and the third
        — created later but awaited directly — could then take the free slot
        and be answered. Holding the slot through the gate itself makes the
        overflow deterministic instead of timing-dependent.
        """
        async with gate.inbound("acct", lane="weixin", chat_id="chat"):
            await asyncio.sleep(0.05)

    async def go():
        # The admitted turn: held for the whole assertion, so the queue state
        # cannot change under the third message.
        async with gate.inbound("acct", lane="weixin", chat_id="chat"):
            queued = asyncio.create_task(_hold_a_second_turn())
            await _wait_until(_a_turn_is_queued)
            third = await dispatch("acct", "chat", "third")   # refused
        await queued
        return third

    assert _run(go()) == BUSY_REPLY
    # The stronger half of the contract: the refused message never reached the
    # model at all, rather than merely coming back with the busy text.
    assert client.seen == [], f"a refused message reached the model: {client.seen}"


def test_approval_commands_do_not_queue_behind_a_running_turn(
        tmp_path, monkeypatch):
    """``/status`` is answered from the command path, never through the gate.

    This is the invariant that made per-message tasks the right design in the
    first place: a turn parked on an approval must not block its release.
    """
    dispatch, project, client = _weixin_dispatch(tmp_path, monkeypatch)
    gate = reset_gate(InboundGate(global_limit=1, account_queue_limit=16))

    async def go():
        running = asyncio.create_task(dispatch("acct", "chat", "a long turn"))
        await asyncio.sleep(0.005)
        # The single global slot is taken by the running turn; /status must
        # still answer immediately (it is handled before the gate).
        status = await asyncio.wait_for(dispatch("acct", "chat", "/status"),
                                       timeout=1.0)
        await running
        return status

    status = _run(go())
    assert "wxgate01" in status, status
    assert gate.stats()["running"] == 0
