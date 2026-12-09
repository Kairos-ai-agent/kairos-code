"""Inbound IM traffic: one conversation at a time, and a cap on the rest.

The problem this module exists for
----------------------------------
Every inbound WeChat / WeCom / IM message is handed to its own asyncio task
(``WeixinChannel._spawn_message_task``, one HTTP request per message on the IM
connector route) so that a turn parked waiting for an approval cannot block the
``/approve`` that would release it.  That was the right call for
*responsiveness* and it has a cost nobody bounded: N bots × M concurrent
messages all hit the same model quota at the same moment.  The user sees the
provider answer ``429`` (or the local model serialise itself into a queue of
dozens) while the UI shows several turns "running" for one person.

Two limits, and only two
------------------------
* **per account, serial** -- messages for one account are processed one at a
  time, in arrival order.  One person talking to their bot gets *their*
  messages in the order they sent them; two messages cannot interleave in the
  same conversation's history.
* **process-wide, bounded** -- at most ``KAIROS_IM_MAX_CONCURRENCY`` inbound
  turns run at once across every lane and account (default 4).  Waiters queue;
  beyond ``KAIROS_IM_ACCOUNT_QUEUE_LIMIT`` waiting messages for one account the
  newest is *refused* with a readable "busy" answer instead of piling up
  forever (a phone that retries is better served than one waiting 90 s).

What it deliberately does not do
--------------------------------
It does not touch the reply text, the lane routing, the project binding or the
message history: the turn inside the gate is the exact coroutine it was before
(``tests/test_im_inbound_gate.py::test_single_message_reply_is_byte_identical``
pins that).  It does not retry, drop or reorder anything on its own, and it
never swallows an exception from the gated work -- ``asyncio.CancelledError``
and every other exception propagate exactly as they used to.

Everything that waits or is refused is logged (``IM_GATE_QUEUED`` /
``IM_GATE_RUNNING`` / ``IM_GATE_DONE`` / ``IM_GATE_REJECT``), because "why is my
bot not answering" must be answerable from the log.

Event-loop safety
-----------------
``asyncio.Semaphore`` / ``Lock`` bind to the loop that first uses them.  The
gate therefore rebuilds its primitives when it sees a different running loop --
uvicorn's reload, and every pytest test that calls ``asyncio.run``, would
otherwise fail with "attached to a different loop".  Rebuilding cannot leak a
slot: the old loop's waiters died with it.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import time
from typing import AsyncIterator, Dict, Optional

logger = logging.getLogger("kairos.im_gate")

#: How many inbound turns may run at once, process-wide.
ENV_GLOBAL_LIMIT = "KAIROS_IM_MAX_CONCURRENCY"
DEFAULT_GLOBAL_LIMIT = 4

#: How many messages for one account may wait behind the running one before
#: the newest is refused.  ``0`` means "never refuse, just queue".
ENV_ACCOUNT_QUEUE_LIMIT = "KAIROS_IM_ACCOUNT_QUEUE_LIMIT"
DEFAULT_ACCOUNT_QUEUE_LIMIT = 16


def _env_int(name: str, default: int, minimum: int = 1) -> int:
    """An int from the environment, or ``default``.  Bad input is logged."""
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except (TypeError, ValueError):
        logger.warning("IM_GATE_BAD_CONFIG %s=%r is not an integer; using %d",
                       name, raw, default)
        return default
    if value < minimum:
        logger.warning("IM_GATE_BAD_CONFIG %s=%r is below %d; using %d",
                       name, raw, minimum, default)
        return default
    return value


class LaneBusy(RuntimeError):
    """The account's inbound queue is full: this message was refused.

    Carries the numbers the caller needs for its own log/answer, so a caller
    never has to guess why it was turned away.
    """

    def __init__(self, account_id: str, *, lane: str = "",
                 depth: int = 0, limit: int = 0) -> None:
        self.account_id = account_id
        self.lane = lane
        self.depth = depth
        self.limit = limit
        super().__init__(
            f"inbound queue full for account {account_id!r}"
            f" (lane={lane or '-'} depth={depth} limit={limit})")


class _AccountSlot:
    """One account's serial turnstile."""

    __slots__ = ("lock", "waiting", "admitted")

    def __init__(self) -> None:
        self.lock = asyncio.Lock()
        self.waiting = 0      # queued behind the holder
        self.admitted = 0     # holding the account lock (0 or 1 in practice)


class InboundGate:
    """Per-account serial execution + a process-wide concurrency cap."""

    def __init__(self, global_limit: Optional[int] = None,
                 account_queue_limit: Optional[int] = None) -> None:
        self._global_limit = (int(global_limit) if global_limit is not None
                              else _env_int(ENV_GLOBAL_LIMIT,
                                            DEFAULT_GLOBAL_LIMIT))
        if account_queue_limit is None:
            # 0 is a legal value here ("queue forever"), so it is not clamped.
            raw_limit = os.environ.get(
                ENV_ACCOUNT_QUEUE_LIMIT, "").strip()
            account_queue_limit = (int(raw_limit)
                                   if raw_limit.isdigit()
                                   else DEFAULT_ACCOUNT_QUEUE_LIMIT)
        self._queue_limit = max(0, int(account_queue_limit))
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._sem: Optional[asyncio.Semaphore] = None
        self._accounts: Dict[str, _AccountSlot] = {}
        self._running = 0
        self._peak = 0

    # -- introspection ---------------------------------------------------

    @property
    def global_limit(self) -> int:
        return self._global_limit

    @property
    def account_queue_limit(self) -> int:
        return self._queue_limit

    def stats(self) -> dict:
        """A cheap snapshot for a status endpoint / a test.

        ``running`` is the number of turns actually inside the gated body --
        the quantity ``global_limit`` constrains.  ``accounts`` reports, per
        account, who holds the lock and who is queued behind it.
        """
        return {
            "global_limit": self._global_limit,
            "account_queue_limit": self._queue_limit,
            "running": self._running,
            "peak_running": self._peak,
            "accounts": {k: {"admitted": v.admitted, "waiting": v.waiting}
                         for k, v in self._accounts.items()
                         if v.admitted or v.waiting},
        }

    # -- internals -------------------------------------------------------

    def _ensure_loop(self) -> asyncio.Semaphore:
        """(Re)build the primitives when the running loop changed.

        Returns the process-wide semaphore so the caller does not have to
        reason about whether it was already built.
        """
        loop = asyncio.get_running_loop()
        if loop is self._loop and self._sem is not None:
            return self._sem
        if self._loop is not None:
            logger.info("IM_GATE_LOOP_RESET old=%r new=%r (a new event loop; "
                        "per-account locks and the concurrency cap are "
                        "rebuilt)", self._loop, loop)
        self._loop = loop
        self._sem = asyncio.Semaphore(self._global_limit)
        self._accounts = {}
        self._running = 0
        return self._sem

    def _account(self, account_id: str) -> _AccountSlot:
        slot = self._accounts.get(account_id)
        if slot is None:
            slot = _AccountSlot()
            self._accounts[account_id] = slot
        return slot

    # -- the gate --------------------------------------------------------

    @contextlib.asynccontextmanager
    async def inbound(self, account_id: str, *, lane: str = "",
                      chat_id: str = "") -> AsyncIterator[None]:
        """Run the body as this account's one-at-a-time inbound turn.

        Raises :class:`LaneBusy` *before* running anything when the account's
        queue is full -- the caller answers "busy" and the message is not
        half-processed.
        """
        sem = self._ensure_loop()
        account = (account_id or "").strip() or "-"
        slot = self._account(account)

        queued_ahead = slot.waiting
        busy_ahead = slot.waiting + slot.admitted
        if self._queue_limit and queued_ahead >= self._queue_limit:
            logger.warning(
                "IM_GATE_REJECT lane=%s account=%s chat=%s depth=%d limit=%d "
                "reason=account-queue-full", lane or "-", account,
                chat_id or "-", queued_ahead, self._queue_limit)
            raise LaneBusy(account, lane=lane, depth=queued_ahead,
                           limit=self._queue_limit)

        slot.waiting += 1
        if busy_ahead:
            logger.info("IM_GATE_QUEUED lane=%s account=%s chat=%s depth=%d "
                        "(ahead=%d running + %d waiting)", lane or "-", account,
                        chat_id or "-", busy_ahead, slot.admitted, queued_ahead)
        started = time.monotonic()
        acquired = False
        try:
            async with slot.lock:           # per account: strictly serial
                slot.waiting -= 1
                acquired = True
                slot.admitted += 1
                try:
                    async with sem:   # process-wide cap
                        # Counted *after* the permit: this is the number of
                        # turns actually talking to the model, which is the
                        # quantity the cap constrains.
                        self._running += 1
                        self._peak = max(self._peak, self._running)
                        logger.info(
                            "IM_GATE_RUNNING lane=%s account=%s chat=%s "
                            "running=%d/%d waited_ms=%d", lane or "-", account,
                            chat_id or "-", self._running, self._global_limit,
                            int((time.monotonic() - started) * 1000))
                        try:
                            yield
                        finally:
                            self._running -= 1
                finally:
                    slot.admitted -= 1
                    logger.info(
                        "IM_GATE_DONE lane=%s account=%s chat=%s elapsed_ms=%d",
                        lane or "-", account, chat_id or "-",
                        int((time.monotonic() - started) * 1000))
        finally:
            if not acquired:
                # Cancelled while queued: never leave a phantom waiter behind,
                # and never leave a slot "held" by a dead task.
                slot.waiting -= 1
                logger.info("IM_GATE_CANCELLED_WHILE_QUEUED lane=%s account=%s "
                            "chat=%s", lane or "-", account, chat_id or "-")
            # Drop idle accounts so the dict cannot grow with every stranger
            # who ever messaged the bot.
            if not slot.admitted and not slot.waiting:
                self._accounts.pop(account, None)


_gate: Optional[InboundGate] = None


def get_gate() -> InboundGate:
    """The process-wide gate (one cap, one set of per-account locks)."""
    global _gate
    if _gate is None:
        _gate = InboundGate()
        logger.info("IM_GATE_CONFIGURED max_concurrency=%d queue_limit=%d",
                    _gate.global_limit, _gate.account_queue_limit)
    return _gate


def reset_gate(gate: Optional[InboundGate] = None) -> InboundGate:
    """Replace the process gate (tests / a config reload).  Returns the new one."""
    global _gate
    _gate = gate if gate is not None else InboundGate()
    return _gate


#: The answer a caller sends when its account queue is full.  Deliberately
#: short, non-committal and not an error trace: the human on the other end
#: needs to know the message was not processed *and* that retrying helps.
BUSY_REPLY = "消息太多，正在按顺序处理，请稍后再发一次。"


__all__ = [
    "BUSY_REPLY",
    "DEFAULT_ACCOUNT_QUEUE_LIMIT",
    "DEFAULT_GLOBAL_LIMIT",
    "ENV_ACCOUNT_QUEUE_LIMIT",
    "ENV_GLOBAL_LIMIT",
    "InboundGate",
    "LaneBusy",
    "get_gate",
    "reset_gate",
]
