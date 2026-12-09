"""Resilient LLM wrapper: graded retry + total budget + real streaming.

Wraps any BaseLLMProvider and returns a new provider with the same interface.
All Kairos agents use this transparently.

Retry policy (``kairos.llm.retry_policy.classify``)
---------------------------------------------------
* **429** and the 5xx that mean "later" (500/502/503/504/507/529) -> jittered
  exponential backoff, bounded by the retry count *and* the total budget.
* **network** failures (reset / DNS / TLS) -> same, except a connection failure
  to a **local** endpoint (``127.0.0.1``, ``localhost``) is permanent: nothing is
  listening, so it fails on the FIRST attempt and logs why. That is the
  ``baseUrl=http://127.0.0.1:1234`` case: identical instant failures used to be
  retried five times, turning a dead port into a slow spinner.
* **400 / 401 / 403 / 404 / 422** -> no retry, ever. A rejected key, a wrong path
  and a bad model name are answers, not hiccups; retrying them only delayed the
  message the provider had already sent. A 400 naming a model is reported as
  ``model_unknown``.
* **timeout** -> one retry, then ``LLMTimeoutError`` (failover skipped: two
  endpoints timing out is an answer).

Total budget
------------
Every call has a wall-clock ceiling (default 600s, ``KAIROS_LLM_TOTAL_BUDGET_S``
or ``LLMConfig.total_budget_s``; 0/negative = no limit). It covers the WHOLE call
— attempts and backoff included — so one request can no longer become minutes of
spinner. On expiry the call raises ``LLMBudgetExceeded``, which says the budget
was spent instead of pretending the model returned nothing. For a streamed call
the budget governs **time to first token**: once tokens are flowing the
connection is demonstrably alive, and a long answer is not a stall.

Stream stall
------------
The budget alone could not stop a stream that opened and then went quiet: the
first read was timed, every later one was not, and a provider that emits one
role/keep-alive delta and then holds the socket froze the turn until the whole
budget ran out (ten minutes of "正在思考"). Every read now has its own ceiling
(``KAIROS_LLM_STREAM_STALL_S`` / ``LLMConfig.stream_stall_s``, default 120s,
0 = off) and a silence raises ``LLMStreamStalled`` — a ``TimeoutError``, so the
layers above treat it as the retryable transport problem it is. It is not
retried in place: another attempt buys another silence window on a spinner that
is already empty.

Streaming
---------
``stream()`` used to call ``complete()`` and yield the whole answer as one chunk,
so every "streaming" chat was in fact non-streaming and the UI had nothing to
show until the end. It now passes the provider's real stream through, and retries
**only before the first chunk**: after part of an answer has been delivered,
replaying the request would duplicate text, so a mid-stream failure is raised to
the caller (which degrades to a non-streaming retry of its own).

This module is the *only* retry layer: the openai provider disables the SDK's own
retry (``max_retries=0``), because two layers multiply their budgets and make the
real ceiling impossible to reason about.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import random
import time
from typing import AsyncIterator, Dict, Optional

from kairos.perf import TokenBucket
from kairos.llm import live_calls, timeline
from kairos.llm.base import (
    BaseLLMProvider,
    LLMResponse,
)
from kairos.llm.errors import LLMTimeoutError, is_timeout_error
from kairos.llm.retry_policy import (
    BUDGET,
    DEAD_ENDPOINT,
    LLMBudgetExceeded,
    LLMStreamStalled,
    classify,
    resolve_stream_stall,
    resolve_timeout,
    resolve_total_budget,
)

logger = logging.getLogger(__name__)

# Default retry knobs. Override via env or LLMConfig.
DEFAULT_MAX_RETRIES = 5
DEFAULT_INITIAL_BACKOFF_S = 1.0
DEFAULT_MAX_BACKOFF_S = 30.0
DEFAULT_FAILOVER_AFTER = 3  # switch providers after N consecutive failures

# Timeouts get their own budget: one retry, then report.
DEFAULT_TIMEOUT_RETRIES = 1

# P1-5: outbound rate limiting. One bucket per (provider, base_url); the
# defaults are conservative enough to keep a 429 storm from amplifying, and
# either knob set to <= 0 disables the limiter entirely.
DEFAULT_RATE_PER_SEC = 5.0
DEFAULT_RATE_BURST = 10.0

# P1-5: supplier-level circuit breaker. After this many *whole calls* (each
# with its own retry loop) fail in a row, further calls fail fast for the
# cooldown instead of each burning the full retry budget. A half-open probe is
# allowed once the cooldown elapses.
DEFAULT_CIRCUIT_FAILURES = 5
DEFAULT_CIRCUIT_COOLDOWN_S = 30.0


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw in (None, ""):
        return default
    try:
        return float(raw)
    except (TypeError, ValueError):
        logger.warning("%s=%r is not a number; using %s", name, raw, default)
        return default


class LLMProviderUnavailable(RuntimeError):
    """The supplier-level circuit is open; the call was not attempted.

    Raised before any retry or network I/O so the caller gets an instant,
    honest answer ("upstream is down, try later") instead of another minute
    of spinner. Not a ``TimeoutError``: this is a decision, not a stall.
    """

    def __init__(self, name: str, failures: int, retry_after_s: float):
        self.name = name
        self.failures = failures
        self.retry_after_s = retry_after_s
        super().__init__(
            f"LLM provider {name!r} is temporarily unavailable: {failures} "
            f"consecutive calls failed, so the circuit is open. Retry in "
            f"~{retry_after_s:.0f}s (KAIROS_LLM_CIRCUIT_COOLDOWN_S)."
        )


async def _aclose_quietly(iterator) -> None:
    """Close an abandoned stream, swallowing (but logging) a close failure."""
    close = getattr(iterator, "aclose", None)
    if close is None:
        return
    try:
        await close()
    except Exception:  # noqa: BLE001 - closing is best-effort, never fatal
        logger.debug("closing an abandoned stream failed", exc_info=True)


def _max_retries_from_env(default: int) -> int:
    raw = os.environ.get("KAIROS_LLM_MAX_RETRIES")
    if raw in (None, ""):
        return default
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return default
    return value if value > 0 else default


class ResilientProvider(BaseLLMProvider):
    """Wraps a primary provider with graded retry + budget + real streaming."""

    def __init__(self, primary: BaseLLMProvider,
                 failover: Optional[BaseLLMProvider] = None,
                 max_retries: int = DEFAULT_MAX_RETRIES,
                 initial_backoff_s: float = DEFAULT_INITIAL_BACKOFF_S,
                 max_backoff_s: float = DEFAULT_MAX_BACKOFF_S,
                 failover_after: int = DEFAULT_FAILOVER_AFTER,
                 timeout_retries: int = DEFAULT_TIMEOUT_RETRIES,
                 total_budget_s: Optional[float] = None,
                 rate_per_sec: Optional[float] = None,
                 rate_burst: Optional[float] = None,
                 circuit_failures: Optional[int] = None,
                 circuit_cooldown_s: Optional[float] = None):
        # Pass the primary's config up so callers can still read .config
        super().__init__(primary.config)
        self.primary = primary
        self.failover = failover
        self.max_retries = _max_retries_from_env(max_retries)
        self.initial_backoff_s = initial_backoff_s
        self.max_backoff_s = max_backoff_s
        self.failover_after = failover_after
        self.timeout_retries = timeout_retries
        self._explicit_budget_s = total_budget_s
        self._consecutive_failures = 0
        self._using_failover = False
        # P1-5 state. ``_consecutive_failures`` above resets on every success
        # (it drives failover within one call); the circuit breaker needs a
        # counter that survives a lucky success, hence the separate one.
        self._rate_per_sec = (rate_per_sec if rate_per_sec is not None
                              else _env_float("KAIROS_LLM_RATE_PER_SEC",
                                              DEFAULT_RATE_PER_SEC))
        self._rate_burst = (rate_burst if rate_burst is not None
                            else _env_float("KAIROS_LLM_RATE_BURST",
                                            DEFAULT_RATE_BURST))
        self.circuit_failures = (circuit_failures if circuit_failures is not None
                                 else int(_env_float("KAIROS_LLM_CIRCUIT_FAILURES",
                                                     DEFAULT_CIRCUIT_FAILURES)))
        self.circuit_cooldown_s = (
            circuit_cooldown_s if circuit_cooldown_s is not None
            else _env_float("KAIROS_LLM_CIRCUIT_COOLDOWN_S",
                            DEFAULT_CIRCUIT_COOLDOWN_S))
        self._buckets: Dict[tuple, TokenBucket] = {}
        self._consecutive_call_failures = 0
        self._circuit_opened_at: Optional[float] = None
        self._circuit_half_open = False

    # -- rate limiting + circuit breaker -----------------------------------

    def _bucket_for(self, provider) -> Optional[TokenBucket]:
        """The token bucket for this (provider class, base_url), or disabled."""
        if self._rate_per_sec <= 0 or self._rate_burst <= 0:
            return None
        key = (type(provider).__name__, self._base_url(provider) or "")
        bucket = self._buckets.get(key)
        if bucket is None:
            bucket = TokenBucket(rate_per_sec=self._rate_per_sec,
                                 capacity=self._rate_burst)
            self._buckets[key] = bucket
        return bucket

    async def _take_token(self, provider) -> None:
        bucket = self._bucket_for(provider)
        if bucket is not None:
            await bucket.acquire()

    def _circuit_check(self) -> None:
        """Fail fast while the supplier circuit is open; half-open after cooldown."""
        opened = self._circuit_opened_at
        if opened is None:
            return
        elapsed = time.monotonic() - opened
        cooldown = max(0.0, self.circuit_cooldown_s)
        if elapsed < cooldown:
            raise LLMProviderUnavailable(
                type(self.primary).__name__,
                self._consecutive_call_failures,
                cooldown - elapsed,
            )
        if self._circuit_half_open:
            # One probe at a time: a second caller waits for the first to
            # close or reopen the circuit rather than racing another probe.
            raise LLMProviderUnavailable(
                type(self.primary).__name__,
                self._consecutive_call_failures, 1.0,
            )
        self._circuit_half_open = True
        logger.warning(
            "LLM circuit half-open after %.0fs cooldown; allowing one probe",
            cooldown,
        )

    def _note_call_success(self) -> None:
        self._consecutive_call_failures = 0
        self._circuit_opened_at = None
        self._circuit_half_open = False

    def _note_call_failure(self) -> None:
        self._consecutive_call_failures += 1
        if self._circuit_half_open:
            # The probe failed: reopen for a full cooldown.
            self._circuit_opened_at = time.monotonic()
            self._circuit_half_open = False
            logger.error(
                "LLM circuit half-open probe failed; reopening for %.0fs",
                self.circuit_cooldown_s,
            )
            return
        if self._consecutive_call_failures >= max(1, self.circuit_failures):
            self._circuit_opened_at = time.monotonic()
            logger.error(
                "LLM circuit OPEN after %d consecutive failed calls; failing "
                "fast for %.0fs",
                self._consecutive_call_failures, self.circuit_cooldown_s,
            )

    # -- budget / timeouts --------------------------------------------------

    def _cfg(self, provider: Optional[BaseLLMProvider] = None):
        prov = provider or self.primary
        return getattr(prov, "config", None) or self.primary.config

    def _total_budget(self, provider: Optional[BaseLLMProvider] = None) -> Optional[float]:
        if self._explicit_budget_s is not None:
            return resolve_total_budget(self._explicit_budget_s)
        return resolve_total_budget(getattr(self._cfg(provider), "total_budget_s", None))

    def _attempt_timeout(self, provider: Optional[BaseLLMProvider] = None) -> Optional[float]:
        return resolve_timeout(getattr(self._cfg(provider), "timeout", None))

    def _stream_stall(self,
                      provider: Optional[BaseLLMProvider] = None) -> Optional[float]:
        """Longest silent gap tolerated on an open stream (``None`` = never)."""
        return resolve_stream_stall(
            getattr(self._cfg(provider), "stream_stall_s", None))

    def _base_url(self, provider: Optional[BaseLLMProvider] = None) -> Optional[str]:
        return getattr(self._cfg(provider), "base_url", None)

    def _backoff(self, attempt: int) -> float:
        """Exponential backoff with full jitter (never a thundering herd)."""
        delay = min(self.initial_backoff_s * (2 ** attempt), self.max_backoff_s)
        return delay * (0.5 + random.random() / 2)

    def _provider_to_use(self):
        if self._using_failover and self.failover:
            return self.failover
        return self.primary

    def _raise_timeout(self, attempts: int, last_exc: BaseException) -> None:
        logger.error(
            "LLM call timed out %d times in a row; reporting instead of "
            "retrying (timeout_retries=%d, timeout=%ss)",
            attempts, self.timeout_retries, self._attempt_timeout(),
        )
        raise LLMTimeoutError(attempts, self._attempt_timeout(), last_exc) from last_exc

    async def _call_with_deadline(self, provider, awaitable, deadline, budget):
        """Await ``awaitable`` under whichever ceiling is tighter."""
        remaining = None
        if deadline is not None:
            remaining = max(0.0, deadline - time.monotonic())
            if remaining <= 0:
                # Nothing will await the coroutine now; close it so it does not
                # leak an un-awaited-coroutine warning into the logs.
                close = getattr(awaitable, "close", None)
                if callable(close):
                    close()
                raise LLMBudgetExceeded(budget or 0.0)
        attempt_timeout = self._attempt_timeout(provider)
        limits = [t for t in (remaining, attempt_timeout) if t is not None]
        if not limits:
            return await awaitable
        limit = min(limits)
        started = time.monotonic()
        try:
            return await asyncio.wait_for(awaitable, timeout=limit)
        except (asyncio.TimeoutError, TimeoutError) as exc:
            # ``wait_for`` propagates the provider's OWN TimeoutError unchanged,
            # so the type alone cannot tell "our deadline fired" from "the
            # provider said it timed out". Elapsed time can.
            elapsed = time.monotonic() - started
            if elapsed < limit * 0.95:
                raise
            if remaining is not None and remaining <= limit:
                raise LLMBudgetExceeded(budget or 0.0, exc) from exc
            raise

    def _note(self, *, kind: str, started: float, ok: bool = True, error: str = "",
              content_chars: int = 0, reasoning_chars: int = 0,
              first_token: Optional[float] = None, attempt: int = 1) -> None:
        now = time.monotonic()
        current = timeline.current()
        timeline.note(
            kind=kind, start=started - (current.t0 if current else started),
            duration=now - started, ok=ok, error=error,
            content_chars=content_chars, reasoning_chars=reasoning_chars,
            first_token=first_token, attempt=attempt,
        )

    # -- complete -----------------------------------------------------------

    async def _tracked_complete(self, provider, messages, tools,
                                temperature, max_tokens, deadline, budget):
        """``complete()`` under the live-call registry.

        Kept as its own awaitable so the retry loop below stays readable: the
        registry only needs to know how long one attempt has been waiting, not
        how many attempts were spent.
        """
        call = live_calls.enter(provider, kind=live_calls.COMPLETE)
        call.phase(live_calls.COMPLETE)
        try:
            return await self._call_with_deadline(
                provider,
                provider.complete(messages, tools=tools,
                                  temperature=temperature,
                                  max_tokens=max_tokens),
                deadline, budget,
            )
        finally:
            call.close()

    async def complete(self, messages, tools=None,
                        temperature=None, max_tokens=None) -> LLMResponse:
        self._circuit_check()
        provider = self._provider_to_use()
        budget = self._total_budget(provider)
        deadline = time.monotonic() + budget if budget else None
        last_exc: Optional[BaseException] = None
        timeout_attempts = 0
        for attempt in range(self.max_retries):
            await self._take_token(provider)
            started = time.monotonic()
            try:
                response = await self._tracked_complete(
                    provider, messages, tools, temperature, max_tokens,
                    deadline, budget,
                )
                self._consecutive_failures = 0
                self._using_failover = False
                self._note_call_success()
                self._note(
                    kind="complete", started=started,
                    content_chars=len(getattr(response, "content", "") or ""),
                    reasoning_chars=int(getattr(response, "reasoning_chars", 0) or 0),
                    first_token=time.monotonic() - started,
                    attempt=attempt + 1,
                )
                return response
            except Exception as e:
                last_exc = e
                failure = classify(e, base_url=self._base_url(provider))
                elapsed = time.monotonic() - started
                self._note(kind="complete", started=started, ok=False,
                           error=str(failure), attempt=attempt + 1)
                if failure.kind == BUDGET:
                    self._note_call_failure()
                    logger.error("LLM call spent its total budget: %s", e)
                    raise
                if failure.kind == DEAD_ENDPOINT:
                    # Permanent and local: nothing is listening on that port.
                    # Say so on the first attempt instead of retrying a closed
                    # socket and calling it "slow".
                    self._note_call_failure()
                    logger.error(
                        "LLM endpoint %s is not answering (%s) — failing fast, "
                        "no retry: check Settings (endpointUrl) or start the "
                        "local server", self._base_url(provider), failure,
                    )
                    raise
                if not failure.retryable:
                    logger.warning(
                        "LLM call failed with a non-retryable error (%s) after "
                        "%.2fs; surfacing it immediately: %s",
                        failure, elapsed, e,
                    )
                    raise
                self._consecutive_failures += 1
                if is_timeout_error(e) or failure.kind == "timeout":
                    timeout_attempts += 1
                    if timeout_attempts > self.timeout_retries:
                        self._note_call_failure()
                        self._raise_timeout(timeout_attempts, e)
                if attempt == self.max_retries - 1:
                    break
                delay = self._backoff(attempt)
                if deadline is not None and time.monotonic() + delay >= deadline:
                    self._note_call_failure()
                    logger.error(
                        "LLM call spent its %.0fs budget before the next retry "
                        "could start (%s); reporting instead of waiting",
                        budget or 0, failure,
                    )
                    raise LLMBudgetExceeded(budget or 0.0, e) from e
                logger.warning(
                    "LLM call failed (attempt %d/%d, %s); retrying in %.1fs: %s",
                    attempt + 1, self.max_retries, failure, delay, e,
                )
                await asyncio.sleep(delay)
                if (self.failover
                        and self._consecutive_failures >= self.failover_after
                        and not self._using_failover
                        and not is_timeout_error(e)):
                    # A timeout is an answer about *this* endpoint's latency, not a
                    # reason to shop around: switching providers on it would let a
                    # slow primary quietly become a different model mid-request.
                    # The contract is one timeout retry, then LLMTimeoutError.
                    logger.warning(
                        "switching to failover provider after %d consecutive failures",
                        self._consecutive_failures,
                    )
                    self._using_failover = True
                    provider = self.failover
        if isinstance(last_exc, BaseException) and is_timeout_error(last_exc):
            self._note_call_failure()
            self._raise_timeout(timeout_attempts or 1, last_exc)
        if self.failover and not self._using_failover:
            logger.error("primary provider exhausted retries; trying failover once")
            self._using_failover = True
            try:
                response = await self.failover.complete(
                    messages, tools=tools,
                    temperature=temperature, max_tokens=max_tokens,
                )
                self._note_call_success()
                return response
            except Exception as e:
                logger.exception("failover also failed: %s", e)
        self._note_call_failure()
        raise RuntimeError(
            f"LLM call failed after {self.max_retries} retries: {last_exc}"
        )

    # -- stream -------------------------------------------------------------

    async def stream(self, messages, tools=None,
                     temperature=None, max_tokens=None) -> AsyncIterator[str]:
        """Pass the provider's stream through, retrying only before chunk one.

        ``first_token`` in the timeline is the number the user actually feels:
        how long the chat bubble sat empty before anything appeared.

        A provider with no ``stream()`` of its own gets one synthesised from
        its ``complete()`` rather than an ``AttributeError``. The hidden
        reasoning is forwarded as its own envelope there, because nothing else
        downstream will see it: this is the one hop that has both the reasoning
        and the chance to say so.
        """
        self._circuit_check()
        provider = self._provider_to_use()
        call = live_calls.enter(provider, kind=live_calls.STREAMING)
        call.phase(live_calls.WAITING_FIRST_TOKEN)
        try:
            async for chunk in self._stream_impl(
                    provider, messages, tools=tools, temperature=temperature,
                    max_tokens=max_tokens, call=call):
                yield chunk
        finally:
            # The registry entry must not outlive the iterator: a caller that
            # breaks out of ``async for`` closes the generator here, and a
            # stale row would make the UI report a call that no longer exists.
            call.close()

    async def _stream_impl(self, provider, messages, tools=None,
                           temperature=None, max_tokens=None, call=None,
                           ) -> AsyncIterator[str]:
        """The unwrapped generator behind :meth:`stream`."""
        if not hasattr(provider, "stream"):
            if call is not None:
                call.phase(live_calls.COMPLETE)
            resp = await self.complete(messages, tools=tools,
                                       temperature=temperature,
                                       max_tokens=max_tokens)
            tail = getattr(resp, "reasoning_tail", "") or ""
            if tail:
                yield json.dumps({"type": "reasoning", "text": tail})
            if resp.content:
                yield resp.content
            yield json.dumps({
                "type": "stream_meta",
                "finish_reason": resp.finish_reason,
                "reasoning_chars": int(
                    getattr(resp, "reasoning_chars", 0) or 0),
                "usage": resp.usage or {},
            })
            return
        budget = self._total_budget(provider)
        deadline = time.monotonic() + budget if budget else None
        stall = self._stream_stall(provider)
        last_exc: Optional[BaseException] = None
        for attempt in range(self.max_retries):
            await self._take_token(provider)
            started = time.monotonic()
            delivered = False
            first_at: Optional[float] = None
            iterator = None
            if call is not None and attempt:
                # A retry is a fresh connection: the wait restarts, and saying
                # so keeps "已等待 40s" from being reset to zero by an attempt
                # that only just began.
                call.phase(live_calls.WAITING_FIRST_TOKEN)
            try:
                iterator = provider.stream(
                    messages, tools=tools, temperature=temperature,
                    max_tokens=max_tokens,
                ).__aiter__()
                while True:
                    # Two ceilings, and the tighter one wins: the total budget
                    # while nothing has arrived yet, and the stall window on
                    # EVERY read. The old code only timed the first read, so a
                    # provider that opened the stream (or sent one keep-alive
                    # role delta) and then went silent hung the turn for ever —
                    # "正在思考" with a live socket and no timer.
                    limit = stall
                    remaining = None
                    budget_bound = stall is None
                    if deadline is not None and first_at is None:
                        remaining = max(0.0, deadline - time.monotonic())
                        if remaining <= 0:
                            raise LLMBudgetExceeded(budget or 0.0)
                        budget_bound = stall is None or remaining <= stall
                        limit = remaining if budget_bound else stall
                    read_started = time.monotonic()
                    try:
                        if limit is None:
                            chunk = await iterator.__anext__()
                        else:
                            chunk = await asyncio.wait_for(
                                iterator.__anext__(), timeout=limit,
                            )
                    except StopAsyncIteration:
                        break
                    except (asyncio.TimeoutError, TimeoutError) as exc:
                        # ``wait_for`` also propagates the provider's OWN
                        # TimeoutError unchanged; elapsed time tells them apart.
                        elapsed = time.monotonic() - read_started
                        if limit is None or elapsed < limit * 0.95:
                            raise
                        if budget_bound:
                            raise LLMBudgetExceeded(budget or 0.0, exc) from exc
                        raise LLMStreamStalled(
                            limit, before_first_token=first_at is None) from exc
                    if first_at is None:
                        first_at = time.monotonic() - started
                        if call is not None:
                            # The gap the user feels is over; from here on the
                            # useful number is "how long since the last chunk".
                            call.phase(live_calls.STREAMING)
                    delivered = True
                    if call is not None:
                        call.note_chunk(len(chunk) if isinstance(chunk, str) else 0)
                    yield chunk
                self._note(kind="stream", started=started,
                           first_token=first_at, attempt=attempt + 1)
                self._consecutive_failures = 0
                self._using_failover = False
                self._note_call_success()
                return
            except Exception as e:
                last_exc = e
                # Abandoning a stream must also close it: an httpx response left
                # suspended keeps its connection out of the pool until the GC
                # gets round to it, and a stalling provider is exactly the case
                # that repeats.
                await _aclose_quietly(iterator)
                failure = classify(e, base_url=self._base_url(provider))
                self._note(kind="stream", started=started, ok=False,
                           error=str(failure), attempt=attempt + 1)
                # Text already reached the user: replaying the request would
                # duplicate it. Raise and let the caller decide.
                if delivered:
                    logger.warning(
                        "stream failed after the first chunk (%s); not replaying "
                        "a partially delivered answer", failure)
                    raise
                if isinstance(e, LLMStreamStalled):
                    self._note_call_failure()
                    # Retrying a silence in place spends another stall window
                    # on the same frozen spinner. The caller already knows how
                    # to recover: the task lane parks and retries with a fresh
                    # connection, the chat lane reports it.
                    logger.warning(
                        "LLM stream stalled for %.0fs (%s); abandoning it "
                        "instead of waiting out the %.0fs budget",
                        e.stalled_s,
                        "nothing arrived" if e.before_first_token
                        else "stopped mid-answer",
                        budget or 0.0)
                    raise
                if failure.kind in (BUDGET, DEAD_ENDPOINT) or not failure.retryable:
                    if failure.retryable:
                        self._note_call_failure()
                    raise
                if attempt == self.max_retries - 1:
                    break
                delay = self._backoff(attempt)
                if deadline is not None and time.monotonic() + delay >= deadline:
                    self._note_call_failure()
                    raise LLMBudgetExceeded(budget or 0.0, e) from e
                logger.warning(
                    "LLM stream failed before the first token (attempt %d/%d, "
                    "%s); retrying in %.1fs: %s",
                    attempt + 1, self.max_retries, failure, delay, e,
                )
                await asyncio.sleep(delay)
        self._note_call_failure()
        raise RuntimeError(
            f"LLM stream failed after {self.max_retries} attempts: {last_exc}"
        )

    async def close(self):
        await self.primary.close()
        if self.failover:
            await self.failover.close()


def wrap_with_resilience(provider: BaseLLMProvider,
                          failover: Optional[BaseLLMProvider] = None,
                          **kwargs) -> ResilientProvider:
    """Convenience constructor.

    `failover` is optional; pass another provider instance to enable
    automatic failover after `failover_after` consecutive failures.
    """
    return ResilientProvider(primary=provider, failover=failover, **kwargs)
