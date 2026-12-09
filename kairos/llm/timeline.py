"""A per-turn record of the LLM calls one user message actually caused.

"We are slow" is not actionable until you can say *how many* requests one
message cost and *where* the seconds went. This module is the thread that makes
that printable: :func:`record_turn` opens a recorder for one chat turn, every
provider call notes itself (start offset, duration, whether a first token ever
arrived), and the turn closes with a single log line:

    [llm] turn calls=2 first_visible=0.91s total=5.33s
          [t+0.00] complete ok 2.42s content=0ch reasoning=172ch
          [t+2.66] complete ok 2.69s content=597ch

Context-local (``contextvars``), so concurrent projects never mix their
timelines and a provider needs no constructor change to be measurable. When no
recorder is open, ``note()`` is a no-op: importing this costs nothing on a path
that does not record.
"""
from __future__ import annotations

import contextvars
import logging
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import List, Optional

logger = logging.getLogger(__name__)

_current: contextvars.ContextVar[Optional["TurnTimeline"]] = contextvars.ContextVar(
    "kairos_llm_turn_timeline", default=None,
)


@dataclass
class CallRecord:
    kind: str
    start: float
    duration: float
    ok: bool = True
    error: str = ""
    content_chars: int = 0
    reasoning_chars: int = 0
    first_token: Optional[float] = None
    attempt: int = 1


@dataclass
class TurnTimeline:
    """Every LLM call made by one chat turn, in order."""

    label: str = ""
    t0: float = field(default_factory=time.monotonic)
    calls: List[CallRecord] = field(default_factory=list)

    def offset(self) -> float:
        return time.monotonic() - self.t0

    def note(self, *, kind: str, start: float, duration: float, ok: bool = True,
             error: str = "", content_chars: int = 0, reasoning_chars: int = 0,
             first_token: Optional[float] = None, attempt: int = 1) -> None:
        self.calls.append(CallRecord(
            kind=kind, start=start, duration=duration, ok=ok, error=error,
            content_chars=content_chars, reasoning_chars=reasoning_chars,
            first_token=first_token, attempt=attempt,
        ))

    @property
    def total(self) -> float:
        return self.offset()

    @property
    def first_visible(self) -> Optional[float]:
        seen = [c.first_token for c in self.calls if c.first_token is not None]
        return min(seen) if seen else None

    def rows(self) -> List[str]:
        out = []
        for call in self.calls:
            mark = "ok" if call.ok else f"ERR {call.error}"[:60]
            out.append(
                f"[t+{call.start:5.2f}] {call.kind:<8} {mark:<12} "
                f"{call.duration:5.2f}s content={call.content_chars}ch "
                f"reasoning={call.reasoning_chars}ch"
                + (f" attempt={call.attempt}" if call.attempt > 1 else "")
            )
        return out

    def summary(self) -> str:
        first = self.first_visible
        head = (f"[llm] {self.label + ' ' if self.label else ''}"
                f"calls={len(self.calls)} "
                f"first_visible={'n/a' if first is None else f'{first:.2f}s'} "
                f"total={self.total:.2f}s")
        return "\n".join([head] + ["      " + row for row in self.rows()])


@contextmanager
def record_turn(label: str = ""):
    """Open (and on exit, log) a timeline for one chat turn."""
    timeline = TurnTimeline(label=label)
    token = _current.set(timeline)
    try:
        yield timeline
    finally:
        _current.reset(token)
        if timeline.calls:
            logger.info(timeline.summary())


def current() -> Optional[TurnTimeline]:
    return _current.get()


def note(**kwargs) -> None:
    """Record one call on the open timeline, if there is one."""
    timeline = _current.get()
    if timeline is not None:
        timeline.note(**kwargs)
