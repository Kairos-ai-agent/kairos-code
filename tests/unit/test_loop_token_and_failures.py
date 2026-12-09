"""Tests for two code-review-driven loop improvements:

- #5: round token accounting prefers the provider's real ``usage`` and only
  falls back to a char/4 estimate (flagged ``token_estimated``) when the
  provider reports none.
- #7: best-effort subsystem failures (memory writes, checkpoints) are recorded
  as an observable structured counter (``loop_failures``) instead of being
  swallowed by ``except Exception: logger.debug``.
"""
from __future__ import annotations

from typing import Any, Dict, List

from kairos.agents.base import KairosAgent
from kairos.core.message_bus import MessageBus
from kairos.loop import review_loop as rl
from kairos.loop.loop_runner import (
    _account_round_tokens,
    _record_loop_failure,
    _summarize_loop_telemetry,
)


class _Agent:
    """Stub agent exposing only the ``last_usage`` the helpers read."""
    def __init__(self, last_usage: Dict[str, Any] | None = None):
        self.last_usage: Dict[str, Any] = dict(last_usage or {})


class _Proj:
    id = "p1"


class _Session:
    """Minimal stand-in holding only the fields the helpers touch."""
    def __init__(self):
        self.round_tokens = 0
        self.total_tokens_used = 0
        self.token_estimated = False
        self.loop_failures: Dict[str, int] = {}
        self.session_id = "s1"
        self.project = _Proj()


# ---------------------------------------------------------------- #5: tokens

def test_account_round_tokens_uses_real_usage():
    s = _Session()
    agent = _Agent({"prompt_tokens": 50, "completion_tokens": 73,
                    "total_tokens": 123})
    _account_round_tokens(s, agent, "any text")
    assert s.round_tokens == 123
    assert s.token_estimated is False
    assert s.total_tokens_used == 123


def test_account_round_tokens_falls_back_to_estimate():
    s = _Session()
    agent = _Agent({})  # no provider usage -> estimate
    text = "a" * 400
    _account_round_tokens(s, agent, text)
    assert s.round_tokens == 100          # 400 // 4
    assert s.token_estimated is True      # explicitly flagged
    assert s.total_tokens_used == 100


def test_account_round_tokens_accumulates_total_across_rounds():
    s = _Session()
    _account_round_tokens(s, _Agent({"total_tokens": 10}), "x")
    _account_round_tokens(s, _Agent({"total_tokens": 20}), "y")
    assert s.total_tokens_used == 30
    assert s.round_tokens == 20           # reflects the latest round


def test_agent_accumulate_usage_sums_multi_turn():
    """The agent folds every LLM call in a run into ``last_usage``; this is the
    unit that backs accurate per-round token totals."""
    obj = type("A", (), {"last_usage": {}})()
    KairosAgent._accumulate_usage(obj, {"prompt_tokens": 5, "completion_tokens": 7})
    KairosAgent._accumulate_usage(obj, {"prompt_tokens": 3, "completion_tokens": 2})
    assert obj.last_usage["prompt_tokens"] == 8
    assert obj.last_usage["completion_tokens"] == 9
    assert obj.last_usage["total_tokens"] == 17


# ---------------------------------------------------------------- #7: failures

def test_record_loop_failure_counts_and_groups():
    s = _Session()
    _record_loop_failure(s, "memory.save_loop_round")
    _record_loop_failure(s, "memory.save_loop_round")
    _record_loop_failure(s, "memory.auto_promote")
    assert s.loop_failures == {
        "memory.save_loop_round": 2,
        "memory.auto_promote": 1,
    }


def test_record_loop_failure_safe_without_attr():
    class _NoAttr:
        session_id = "x"
    # Must not raise when the session has no loop_failures attribute.
    _record_loop_failure(_NoAttr(), "memory.x")


async def test_summarize_noop_when_no_failures(caplog):
    s = _Session()
    bus = _FakeBus()
    await _summarize_loop_telemetry(s, bus)
    assert bus.published == []            # nothing emitted on a clean run


async def test_summarize_warns_and_publishes_on_failures(caplog):
    s = _Session()
    s.loop_failures = {"memory.save_loop_round": 3}
    bus = _FakeBus()
    await _summarize_loop_telemetry(s, bus)
    assert len(bus.published) == 1
    msg = bus.published[0]
    assert msg.topic == "loop.failures"
    assert "3" in msg.content
    assert any("best-effort failure(s)" in r.message for r in caplog.records)


class _FakeBus:
    def __init__(self):
        self.published: List[Any] = []

    async def publish(self, message):
        self.published.append(message)


# ---------------------------------------------------------------- session shape

def test_loopsession_has_observable_fields():
    s = rl.LoopSession(
        project=_Proj(), message_bus=MessageBus(),
        coder=_Agent(), reviewer=_Agent(), persistence=None,
    )
    assert s.token_estimated is False
    assert s.loop_failures == {}
