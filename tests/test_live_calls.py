"""In-flight LLM call registry: the data behind "卡在哪里".

The registry has no timers and no tasks of its own — it is a dict that the
provider layer writes and the watchdog/UI read. These tests pin the three
things the rest of the system relies on:

* a call is visible while it runs and gone the moment it closes;
* the phase tells "connecting" from "waiting for a first token" from "still
  streaming", because those are three different user-facing sentences;
* a non-streaming call is never classified as silent — its whole budget is one
  wait, so timing it with the stream guard would kill healthy long calls.
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from kairos.llm import live_calls


@pytest.fixture(autouse=True)
def _clean():
    live_calls.clear()
    yield
    live_calls.clear()


def _provider(name: str = "openai", model: str = "step-5-preview"):
    return SimpleNamespace(name=name, config=SimpleNamespace(model=model))


def test_a_call_is_visible_while_it_runs_and_gone_once_closed():
    assert live_calls.snapshot() == []
    call = live_calls.enter(_provider(), kind=live_calls.STREAMING)
    rows = live_calls.snapshot()
    assert len(rows) == 1
    assert rows[0]["provider"] == "openai"
    assert rows[0]["model"] == "step-5-preview"
    # A fresh call has not received anything yet.
    assert rows[0]["phase"] == live_calls.CONNECTING
    assert rows[0]["chunks"] == 0
    call.close()
    assert live_calls.snapshot() == []
    # Closing twice is what a finally block does on an abandoned stream.
    call.close()
    assert live_calls.snapshot() == []


def test_phase_and_chunk_progress_are_reported_separately_from_total_elapsed():
    """``elapsed_s`` alone cannot tell a slow answer from a long silence."""
    call = live_calls.enter(_provider())
    call.phase(live_calls.WAITING_FIRST_TOKEN)
    rows = live_calls.snapshot()
    assert rows[0]["phase"] == live_calls.WAITING_FIRST_TOKEN
    first_phase_s = rows[0]["phase_s"]

    call.note_chunk(12)
    call.phase(live_calls.STREAMING)
    call.note_chunk(30)
    row = live_calls.snapshot()[0]
    assert row["phase"] == live_calls.STREAMING
    assert row["chunks"] == 2
    assert row["chars"] == 42
    # Total elapsed keeps growing across phases…
    assert row["elapsed_s"] >= row["phase_s"]
    # …while the phase clock restarted at the transition.
    assert row["phase_s"] <= first_phase_s + 0.5


def test_summary_names_the_model_and_the_phase():
    call = live_calls.enter(_provider())
    call.phase(live_calls.WAITING_FIRST_TOKEN)
    text = live_calls.summary()
    assert "step-5-preview" in text
    assert "首个响应" in text
    call.phase(live_calls.STREAMING)
    assert "正在输出" in live_calls.summary()
    call.close()
    assert live_calls.summary() == ""


def test_a_silent_streaming_call_is_reported_but_a_silent_complete_call_is_not(
        monkeypatch):
    """A non-streaming call is silent by design — its budget is one wait."""
    import time

    monkeypatch.setattr(live_calls, "_lane", lambda: "task")
    streaming = live_calls.enter(_provider())
    streaming.phase(live_calls.WAITING_FIRST_TOKEN)
    complete = live_calls.enter(_provider(), kind=live_calls.COMPLETE)
    complete.phase(live_calls.COMPLETE)

    time.sleep(0.02)
    # A first-token wait is timed by the whole call budget now, not by the
    # 150s stream-silence guard. Give this unit test a tiny budget so it keeps
    # checking "the streaming call is reported, the complete() one is not".
    stale = live_calls.abandoned_stale(0.01, first_token_budget_s=0.01)
    assert stale is not None
    assert stale["id"] == streaming.slot  # the streaming one, not complete
    assert stale["phase"] == live_calls.WAITING_FIRST_TOKEN
    assert stale["stall_kind"] == "no_first_token"


def test_only_task_lane_calls_are_offered_to_the_task_watchdog(monkeypatch):
    """A chat-lane call must never pause a background task it does not own."""
    seen = {}
    monkeypatch.setattr(live_calls, "_lane", lambda: "chat")
    chat_call = live_calls.enter(_provider())
    chat_call.phase(live_calls.WAITING_FIRST_TOKEN)
    assert live_calls.task_lane_snapshot() == []
    assert live_calls.task_lane_summary() == ""

    monkeypatch.setattr(live_calls, "_lane", lambda: "task")
    task_call = live_calls.enter(_provider())
    task_call.phase(live_calls.WAITING_FIRST_TOKEN)
    rows = live_calls.task_lane_snapshot()
    assert len(rows) == 1
    assert "首个响应" in live_calls.task_lane_summary()
    seen["ok"] = True
    assert seen["ok"]


def test_task_api_exposes_the_call_the_process_is_waiting_on(monkeypatch):
    """``live`` is what turns "running" into "waiting 6m for a first token".

    The panel/pill read this field; without it the only visible fact about a
    running task was the last step that had *finished*.
    """
    from api.routes.chat_tasks import _public

    from kairos.task_lane import TASK_LANE

    rec = {"id": "ct-x", "project_id": "p1", "status": "running",
           "progress": {"steps": 3}, "checkpoint": {}}
    assert _public(rec)["live"] is None

    # D-2 attribution: the call must carry THIS task's id, or the pill of
    # task ct-x would show (and its watchdog pause) some other task's call.
    lane_token = TASK_LANE.set("ct-x")
    try:
        call = live_calls.enter(_provider(model="m1"))
    except BaseException:
        TASK_LANE.reset(lane_token)
        raise
    call.phase(live_calls.WAITING_FIRST_TOKEN)
    try:
        live = _public(rec)["live"]
        assert live is not None
        assert live["model"] == "m1"
        assert live["phase"] == live_calls.WAITING_FIRST_TOKEN
    finally:
        call.close()
        TASK_LANE.reset(lane_token)

    # Once paused the registry is empty, so the frozen copy has to win — it is
    # the only thing left that can explain an eleven-minute silence.
    frozen = {"id": "ct-x", "project_id": "p1", "status": "paused",
              "progress": {}, "checkpoint": {"live": {"model": "old"}}}
    assert _public(frozen)["live"]["model"] == "old"
