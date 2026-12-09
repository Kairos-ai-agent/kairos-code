"""P0-1 cost governance: price table, budget caps, callbacks, token estimate."""
from __future__ import annotations

import json
import logging
import sys
import time
import types

import pytest

from kairos import cost
from kairos.task_lane import TASK_LANE


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    """No global ledger writes, no inherited env caps, fresh warning set."""
    monkeypatch.setattr(cost, "_get_log_path", lambda: tmp_path / "cost.jsonl")
    monkeypatch.setattr(cost, "_LOG_FH", None)
    cost.clear_buffer()
    cost._TASK_BASELINE.clear()
    cost._UNPRICED_WARNED.clear()
    monkeypatch.delenv(cost.TASK_CAP_ENV, raising=False)
    monkeypatch.delenv(cost.DAILY_CAP_ENV, raising=False)
    monkeypatch.delenv(cost._PRICE_TABLE_ENV, raising=False)
    cost._load_price_table_cached.cache_clear()
    yield
    cost.clear_buffer()
    cost._TASK_BASELINE.clear()
    cost._UNPRICED_WARNED.clear()


# ---------------------------------------------------------------------------
# callback registration (the old code defined it but nobody called it)
# ---------------------------------------------------------------------------

def test_install_registers_success_and_input_callbacks(monkeypatch):
    fake = types.ModuleType("litellm")
    fake.success_callback = []
    fake.input_callback = []
    monkeypatch.setitem(sys.modules, "litellm", fake)

    assert cost.install_cost_callbacks() == 1
    assert cost.litellm_cost_callback in fake.success_callback
    assert cost.budget_input_callback in fake.input_callback
    # Idempotent
    assert cost.install_cost_callbacks() == 1
    assert fake.success_callback == [cost.litellm_cost_callback]
    assert fake.input_callback == [cost.budget_input_callback]


# ---------------------------------------------------------------------------
# price lookup: mode A (litellm) + mode B (local JSON), honest zero fallback
# ---------------------------------------------------------------------------

def test_price_lookup_known_and_unknown():
    assert cost.lookup_model_price("gpt-4o") == (0.0025, 0.01)
    assert cost.lookup_model_price("anthropic/claude-3-5-sonnet-20241022") is not None
    assert cost.lookup_model_price("totally-custom-model-v9") is None


def test_local_price_table_override(tmp_path, monkeypatch):
    table = tmp_path / "prices.json"
    table.write_text(json.dumps({"patterns": [
        {"match": "^my-model", "input_per_1k": 0.01, "output_per_1k": 0.02},
    ]}), encoding="utf-8")
    monkeypatch.setenv(cost._PRICE_TABLE_ENV, str(table))
    cost._load_price_table_cached.cache_clear()
    assert cost.lookup_model_price("my-model-1") == (0.01, 0.02)
    # Specific pattern wins even for a lookalike generic name.
    assert cost.compute_cost_usd("my-model-1", 1000, 1000) == pytest.approx(0.03)


def test_unknown_model_is_zero_with_one_warning(caplog):
    with caplog.at_level(logging.WARNING, logger="kairos.cost"):
        assert cost.compute_cost_usd("custom-xyz", 100000, 100000) == 0.0
        assert cost.compute_cost_usd("custom-xyz", 100000, 100000) == 0.0
    warns = [r for r in caplog.records if "no price entry" in r.message]
    assert len(warns) == 1  # one-shot, not one per call


def test_litellm_cost_wins_over_local_table():
    # Mode A: a reported figure is trusted even if our table disagrees.
    assert cost.compute_cost_usd("gpt-4o", 1000, 1000, known_cost=0.5) == 0.5


def test_record_entry_uses_local_price_table():
    token = TASK_LANE.set("p1")
    try:
        entry = cost.record_entry("gpt-4o", 1000, 1000, 0.0)
    finally:
        TASK_LANE.reset(token)
    assert entry.cost_usd == pytest.approx(0.0125)
    assert entry.task_id == "p1"


# ---------------------------------------------------------------------------
# P1-10 weighted token estimator
# ---------------------------------------------------------------------------

def test_estimate_tokens_cjk_is_not_undercounted():
    cjk = "这是一个中文长句子用来测试字符估算是否保守" * 4
    ascii_text = ("def foo(x):\n    return x + 1\n" * 8)
    cjk_tokens = cost.estimate_tokens(cjk)
    ascii_tokens = cost.estimate_tokens(ascii_text)
    assert cjk_tokens >= len(cjk) * 0.9          # ~1 token per CJK char
    assert ascii_tokens < len(ascii_text) * 0.6  # code is ~0.4-0.5
    assert cjk_tokens > ascii_tokens / 2
    assert cost.estimate_tokens("") == 0


# ---------------------------------------------------------------------------
# per-task cap: check BEFORE a call, stop on exceed
# ---------------------------------------------------------------------------

def test_task_cap_disabled_when_zero(caplog, monkeypatch):
    monkeypatch.setenv(cost.TASK_CAP_ENV, "0")
    with caplog.at_level(logging.WARNING, logger="kairos.cost"):
        assert cost.task_cost_cap_usd() == 0.0
    assert any("DISABLED" in r.message for r in caplog.records)


def test_task_cap_exceeded_decision_and_no_new_calls(monkeypatch):
    monkeypatch.setenv(cost.TASK_CAP_ENV, "0.01")
    token = TASK_LANE.set("ct-budget")
    try:
        cost.record_entry("gpt-4o", 2000, 2000)  # $0.025 > cap
    finally:
        TASK_LANE.reset(token)
    decision = cost.check_task_budget("ct-budget")
    assert decision.exceeded is True
    assert decision.spend_usd == pytest.approx(0.025)
    before = len(cost.get_buffer())
    # The litellm input guard refuses the *next* call rather than recording it.
    token = TASK_LANE.set("ct-budget")
    try:
        with pytest.raises(cost.BudgetExceeded) as exc:
            cost.budget_input_callback({"model": "gpt-4o", "messages": []})
    finally:
        TASK_LANE.reset(token)
    assert "budget exceeded" in str(exc.value)
    assert "提高 KAIROS_TASK_COST_CAP_USD" in exc.value.resume_message()
    assert len(cost.get_buffer()) == before  # no new LLM call happened


def test_cheap_long_task_is_not_killed(monkeypatch):
    monkeypatch.setenv(cost.TASK_CAP_ENV, "1.0")
    token = TASK_LANE.set("ct-cheap")
    try:
        for _ in range(20):
            cost.record_entry("gpt-4o-mini", 100, 20)  # tiny each
    finally:
        TASK_LANE.reset(token)
    decision = cost.check_task_budget("ct-cheap")
    assert decision.exceeded is False


def test_inherited_spend_counts_toward_cap(monkeypatch):
    monkeypatch.setenv(cost.TASK_CAP_ENV, "0.05")
    cost.set_task_baseline("ct-resumed", 0.04)
    token = TASK_LANE.set("ct-resumed")
    try:
        cost.record_entry("gpt-4o", 1000, 1000)  # $0.0125 on top of $0.04
    finally:
        TASK_LANE.reset(token)
    assert cost.check_task_budget("ct-resumed").exceeded is True


# ---------------------------------------------------------------------------
# daily / global cap: 80% warn, 100% refuse new submissions
# ---------------------------------------------------------------------------

def test_daily_budget_status_and_enforcement(tmp_path, monkeypatch, caplog):
    monkeypatch.setenv(cost.DAILY_CAP_ENV, "1.0")
    log = tmp_path / "cost.jsonl"
    now = time.time()
    log.write_text("".join(
        json.dumps({"timestamp": now, "cost_usd": 0.25}) + "\n"
        for _ in range(4)), encoding="utf-8")
    status = cost.daily_budget_status(now=now, log_path=log)
    assert status.spend_usd == pytest.approx(1.0)
    assert status.exceeded is True
    with caplog.at_level(logging.WARNING, logger="kairos.cost"):
        with pytest.raises(cost.DailyBudgetExceeded):
            cost.enforce_daily_budget(now=now, log_path=log)


def test_daily_budget_warns_at_80_percent(tmp_path, monkeypatch, caplog):
    monkeypatch.setenv(cost.DAILY_CAP_ENV, "1.0")
    log = tmp_path / "cost.jsonl"
    now = time.time()
    log.write_text("".join(
        json.dumps({"timestamp": now, "cost_usd": 0.2}) + "\n"
        for _ in range(4)), encoding="utf-8")
    with caplog.at_level(logging.WARNING, logger="kairos.cost"):
        status = cost.enforce_daily_budget(now=now, log_path=log)
    assert status.warn is True and status.exceeded is False
    assert any("80%" in r.message or "at 80" in r.message
               for r in caplog.records)


def test_old_entries_do_not_count_toward_today(tmp_path, monkeypatch):
    monkeypatch.setenv(cost.DAILY_CAP_ENV, "1.0")
    log = tmp_path / "cost.jsonl"
    yesterday = time.time() - 86400
    log.write_text(json.dumps({"timestamp": yesterday,
                               "cost_usd": 99.0}) + "\n", encoding="utf-8")
    assert cost.daily_spend(log_path=log) == 0.0
