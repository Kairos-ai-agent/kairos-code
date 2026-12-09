"""Retry grading + the total call budget + real streaming.

The measured symptom was "反应速度很慢" with no ceiling: every failure was retried
up to five times with backoff, including the failures that can never succeed
(400 bad model, 401 bad key, 404 wrong path), and each retry restarted a 120s
deadline. These tests pin the three rules that replaced that:

* 400/401/403/404/422 -> exactly one attempt, error surfaces immediately;
* 429/5xx/network     -> retried, with jitter, up to the count and the budget;
* the total budget    -> the call is cut off and says so, instead of pretending
  the model returned nothing.

Plus: ``stream()`` must pass a provider's real stream through (it used to call
``complete()`` and yield the whole answer as one chunk, which is why "streaming"
never showed anything early) and must not replay a partially delivered answer.
"""
from __future__ import annotations

import asyncio
import time

import pytest

from kairos.llm.base import LLMConfig, LLMMessage, LLMResponse
from kairos.llm.resilient import wrap_with_resilience
from kairos.llm.retry_policy import (
    AUTH,
    BAD_REQUEST,
    BUDGET,
    MODEL_UNKNOWN,
    NOT_FOUND,
    RATE_LIMIT,
    SERVER,
    TIMEOUT,
    LLMBudgetExceeded,
    LLMStreamStalled,
    classify,
    resolve_stream_stall,
    resolve_timeout,
    resolve_total_budget,
)


def _run(coro):
    return asyncio.run(coro)


class _StatusError(Exception):
    """A provider error that carries an HTTP status, like the SDKs do."""

    def __init__(self, status: int, message: str = ""):
        self.status_code = status
        super().__init__(message or f"Error code: {status} - provider said no")


MESSAGES = [LLMMessage(role="user", content="你好")]


class _Provider:
    def __init__(self, failures=None, chunk_delay=0.0, chunks=("a", "b", "c")):
        self.config = LLMConfig(provider="openai", model="m", api_key="k",
                                base_url="https://api.example.com/v1")
        self.attempts = 0
        self.failures = list(failures or [])
        self.chunk_delay = chunk_delay
        self.chunks = chunks

    async def complete(self, messages, tools=None, temperature=None,
                       max_tokens=None):
        self.attempts += 1
        if self.failures:
            exc = self.failures.pop(0)
            if exc is not None:
                raise exc
        return LLMResponse(content="ok", model="m")

    async def stream(self, messages, tools=None, temperature=None,
                     max_tokens=None):
        self.attempts += 1
        if self.failures:
            exc = self.failures.pop(0)
            if exc is not None:
                raise exc
        for chunk in self.chunks:
            if self.chunk_delay:
                await asyncio.sleep(self.chunk_delay)
            yield chunk

    async def close(self):
        return None


# --- classification ---------------------------------------------------------

@pytest.mark.parametrize("exc,kind", [
    (_StatusError(400), BAD_REQUEST),
    (_StatusError(400, "Error code: 400 - model not found"), MODEL_UNKNOWN),
    (_StatusError(401), AUTH),
    (_StatusError(403), AUTH),
    (_StatusError(404), NOT_FOUND),
    (_StatusError(422), BAD_REQUEST),
    (_StatusError(429), RATE_LIMIT),
    (_StatusError(503), SERVER),
])
def test_status_classification(exc, kind):
    failure = classify(exc, base_url="https://api.example.com/v1")
    assert failure.kind == kind
    assert failure.status == exc.status_code


def test_only_rate_limit_server_network_timeout_are_retryable():
    for status in (400, 401, 403, 404, 422):
        assert classify(_StatusError(status)).retryable is False
    for status in (429, 500, 502, 503, 504, 529):
        assert classify(_StatusError(status)).retryable is True


def test_string_only_message_still_classifies():
    """Providers that only format the status into text must not be retried."""
    class Weird(Exception):
        pass

    assert classify(Weird("Error code: 400 - bad request")).retryable is False
    assert classify(Weird("Error code: 429 - slow down")).retryable is True


# --- no retry for a permanent failure ---------------------------------------

def test_400_is_not_retried():
    primary = _Provider(failures=[_StatusError(400, "Error code: 400 - nope")])
    provider = wrap_with_resilience(primary, max_retries=5)
    with pytest.raises(_StatusError):
        _run(provider.complete(MESSAGES))
    assert primary.attempts == 1, "a 400 is an answer, not a hiccup"


def test_401_and_404_are_not_retried():
    for status in (401, 404):
        primary = _Provider(failures=[_StatusError(status)])
        provider = wrap_with_resilience(primary, max_retries=5)
        with pytest.raises(_StatusError):
            _run(provider.complete(MESSAGES))
        assert primary.attempts == 1


def test_429_is_retried_and_then_succeeds():
    primary = _Provider(failures=[_StatusError(429), None])
    provider = wrap_with_resilience(primary, max_retries=3,
                                    initial_backoff_s=0.01,
                                    max_backoff_s=0.02)
    response = _run(provider.complete(MESSAGES))
    assert response.content == "ok"
    assert primary.attempts == 2


# --- the total budget -------------------------------------------------------

def test_budget_defaults_and_overrides(monkeypatch):
    monkeypatch.delenv("KAIROS_LLM_TOTAL_BUDGET_S", raising=False)
    # 600s, one default for every lane: a long-context completion must not be
    # cut off mid-answer the way the old 45s ceiling did.
    assert resolve_total_budget(None) == 600.0
    assert resolve_total_budget(5) == 5.0
    assert resolve_total_budget(0) is None, "0 means no limit, not zero seconds"
    monkeypatch.setenv("KAIROS_LLM_TOTAL_BUDGET_S", "7")
    assert resolve_total_budget(None) == 7.0


def test_timeout_is_configurable_by_env(monkeypatch):
    monkeypatch.setenv("KAIROS_LLM_TIMEOUT_S", "3")
    assert resolve_timeout(120) == 3.0
    monkeypatch.delenv("KAIROS_LLM_TIMEOUT_S")
    assert resolve_timeout(120) == 120.0
    assert resolve_timeout(0) is None


class _SlowProvider(_Provider):
    async def complete(self, messages, tools=None, temperature=None,
                       max_tokens=None):
        self.attempts += 1
        await asyncio.sleep(5)
        return LLMResponse(content="late", model="m")


def test_total_budget_cuts_a_stuck_call():
    primary = _SlowProvider()
    provider = wrap_with_resilience(primary, max_retries=5,
                                    total_budget_s=0.2)
    started = time.monotonic()
    with pytest.raises(LLMBudgetExceeded) as info:
        _run(provider.complete(MESSAGES))
    elapsed = time.monotonic() - started
    assert elapsed < 2.0, "the budget must cut the call, not stack on retries"
    assert info.value.budget_s == 0.2
    assert primary.attempts == 1


def test_budget_is_reported_as_such_not_as_an_empty_answer():
    exc = LLMBudgetExceeded(45.0, RuntimeError("boom"))
    assert "45s" in str(exc)
    assert classify(exc).kind == BUDGET
    assert classify(exc).retryable is False


# --- streaming --------------------------------------------------------------

def test_stream_passes_deltas_through():
    primary = _Provider(chunks=("一", "二", "三"))
    provider = wrap_with_resilience(primary)

    async def collect():
        return [chunk async for chunk in provider.stream(MESSAGES)]

    assert _run(collect()) == ["一", "二", "三"]


def test_stream_arrives_incrementally_not_as_one_blob():
    """The old stream() returned the whole answer at the end; this proves it does not."""
    primary = _Provider(chunks=("a", "b", "c"), chunk_delay=0.05)
    provider = wrap_with_resilience(primary)

    async def timing():
        stamps = []
        started = time.monotonic()
        async for _chunk in provider.stream(MESSAGES):
            stamps.append(time.monotonic() - started)
        return stamps

    stamps = _run(timing())
    assert len(stamps) == 3
    assert stamps[0] < stamps[-1], "chunks must not all arrive at the same instant"


def test_stream_retries_only_before_the_first_chunk():
    primary = _Provider(failures=[_StatusError(503)])
    provider = wrap_with_resilience(primary, max_retries=3,
                                    initial_backoff_s=0.01,
                                    max_backoff_s=0.02)

    async def collect():
        return [chunk async for chunk in provider.stream(MESSAGES)]

    assert _run(collect()) == ["a", "b", "c"]
    assert primary.attempts == 2


def test_stream_does_not_replay_a_half_delivered_answer():
    class _HalfBroken(_Provider):
        async def stream(self, messages, tools=None, temperature=None,
                         max_tokens=None):
            self.attempts += 1
            yield "partial"
            raise _StatusError(503)

    primary = _HalfBroken()
    provider = wrap_with_resilience(primary, max_retries=3,
                                    initial_backoff_s=0.01,
                                    max_backoff_s=0.02)

    async def collect():
        got = []
        async for chunk in provider.stream(MESSAGES):
            got.append(chunk)
        return got

    with pytest.raises(_StatusError):
        _run(collect())
    assert primary.attempts == 1, (
        "text already reached the user: replaying would duplicate it")


# --- stream stall -----------------------------------------------------------
#
# The live failure this pins: NVIDIA accepted the request, sent one empty role
# delta (which set ``first_at`` and published nothing), then went silent. Every
# read after the first was unbounded, so "正在思考" sat there until the task
# watchdog called it idle 660s later. A silence is a stall, not a slow answer.

class _Silent(_Provider):
    """Speaks ``prefix`` (possibly empty deltas), then never speaks again."""

    def __init__(self, prefix=(), **kwargs):
        super().__init__(**kwargs)
        self.prefix = tuple(prefix)

    async def stream(self, messages, tools=None, temperature=None,
                     max_tokens=None):
        self.attempts += 1
        for chunk in self.prefix:
            yield chunk
        await asyncio.sleep(60)
        yield "never reached"


def test_a_silent_stream_is_abandoned_after_the_stall_window(monkeypatch):
    monkeypatch.setenv("KAIROS_LLM_STREAM_STALL_S", "0.2")
    primary = _Silent()
    provider = wrap_with_resilience(primary, max_retries=3,
                                    initial_backoff_s=0.01,
                                    max_backoff_s=0.02)

    async def collect():
        return [chunk async for chunk in provider.stream(MESSAGES)]

    started = time.monotonic()
    with pytest.raises(LLMStreamStalled) as caught:
        _run(collect())
    assert caught.value.before_first_token is True
    assert time.monotonic() - started < 5, "a silence must not wait out the budget"
    assert primary.attempts == 1, (
        "replaying a silent provider only buys another silence window")


def test_an_empty_first_chunk_does_not_disarm_the_stall_guard(monkeypatch):
    """The exact production shape: a role delta arrives, then nothing."""
    monkeypatch.setenv("KAIROS_LLM_STREAM_STALL_S", "0.2")
    primary = _Silent(prefix=("",))
    provider = wrap_with_resilience(primary, max_retries=3,
                                    initial_backoff_s=0.01,
                                    max_backoff_s=0.02)

    async def collect():
        return [chunk async for chunk in provider.stream(MESSAGES)]

    with pytest.raises(LLMStreamStalled) as caught:
        _run(collect())
    assert caught.value.before_first_token is False
    assert primary.attempts == 1


def test_stream_stall_default_and_overrides(monkeypatch):
    monkeypatch.delenv("KAIROS_LLM_STREAM_STALL_S", raising=False)
    assert resolve_stream_stall() == 120.0
    assert resolve_stream_stall(30) == 30.0
    assert resolve_stream_stall(0) is None, "0 disables the guard, not zero seconds"
    monkeypatch.setenv("KAIROS_LLM_STREAM_STALL_S", "7")
    assert resolve_stream_stall() == 7.0


def test_a_stall_reaches_the_task_lane_as_a_retryable_timeout():
    from kairos.chat_tasks import classify_failure

    exc = LLMStreamStalled(120, before_first_token=True)
    assert isinstance(exc, TimeoutError), (
        "the layers above only know how to recover from a timeout")
    assert classify(exc).kind == TIMEOUT
    assert classify(exc).retryable is True
    # "timeout" -> the task is parked as paused and retried, not failed.
    assert classify_failure(exc) == "timeout"
