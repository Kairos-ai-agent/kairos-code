"""Endpoint resolution is deterministic, and a dead baseUrl never costs a call.

Why these tests exist: the reported setup had ``endpointUrl`` pointing at a
working DeepSeek endpoint and ``baseUrl`` at ``http://127.0.0.1:1234`` with
nothing listening. Two fields, one meaning — and the failure mode when they
disagree is *silent*: the client calls the wrong host and the user sees a
mystery error. So:

* ``endpointUrl`` always wins, and the resolution says so (``source`` /
  ``shadowed``) instead of leaving it to be inferred;
* a connection failure to a local endpoint is PERMANENT — one attempt, no
  retries, no backoff (``baseUrl`` being dead must not slow anything down);
* the client built for that config is pointed at the winner, so no request ever
  goes to the shadowed host.
"""
from __future__ import annotations

import asyncio

import pytest

from kairos.llm.base import LLMConfig, LLMMessage
from kairos.llm.endpoints import (
    SOURCE_BASE_URL,
    SOURCE_DEFAULT,
    SOURCE_ENDPOINT_URL,
    resolve_base_url,
    resolve_endpoint,
)
from kairos.llm.resilient import wrap_with_resilience
from kairos.llm.retry_policy import DEAD_ENDPOINT, classify, host_is_local


BOTH = {
    "endpointUrl": "https://api.deepseek.com/v1/chat/completions",
    "baseUrl": "http://127.0.0.1:1234",
}


def _run(coro):
    return asyncio.run(coro)


# --- resolution -------------------------------------------------------------

def test_endpoint_url_wins_and_reports_itself():
    endpoint = resolve_endpoint(BOTH, default="https://api.openai.com/v1",
                                suffix="/chat/completions", warn=False)
    assert endpoint.base_url == "https://api.deepseek.com/v1"
    assert endpoint.source == SOURCE_ENDPOINT_URL
    assert endpoint.full_url == "https://api.deepseek.com/v1/chat/completions"
    # The losing field is reported, not silently dropped.
    assert endpoint.shadowed == "http://127.0.0.1:1234"
    # And the old accessor agrees (one decision, two spellings).
    assert resolve_base_url(BOTH, default="x", suffix="/chat/completions") \
        == "https://api.deepseek.com/v1"


def test_base_url_is_only_a_fallback():
    endpoint = resolve_endpoint({"baseUrl": "http://127.0.0.1:1234"},
                                default="https://api.openai.com/v1",
                                suffix="/chat/completions", warn=False)
    assert endpoint.source == SOURCE_BASE_URL
    assert endpoint.base_url == "http://127.0.0.1:1234"


def test_default_when_neither_field_is_set():
    endpoint = resolve_endpoint({}, default="https://api.openai.com/v1",
                                suffix="/chat/completions", warn=False)
    assert endpoint.source == SOURCE_DEFAULT
    assert endpoint.base_url == "https://api.openai.com/v1"


def test_trailing_slash_and_full_path_do_not_double():
    cfg = {"endpointUrl": "https://api.deepseek.com/v1/chat/completions/"}
    assert resolve_base_url(cfg, default="x", suffix="/chat/completions") \
        == "https://api.deepseek.com/v1"


def test_disagreement_is_logged_once(caplog):
    import kairos.llm.endpoints as ep

    ep._warned.clear()
    with caplog.at_level("INFO", logger="kairos.llm.endpoints"):
        resolve_endpoint(BOTH, default="d", suffix="/chat/completions")
        resolve_endpoint(BOTH, default="d", suffix="/chat/completions")
    hits = [r for r in caplog.records if "endpointUrl wins" in r.getMessage()]
    assert len(hits) == 1, "the disagreement must be reported, and only once"


# --- a dead local endpoint must not be retried ------------------------------

def test_local_host_detection():
    assert host_is_local("http://127.0.0.1:1234")
    assert host_is_local("http://localhost:11434/v1")
    assert not host_is_local("https://api.deepseek.com/v1")
    assert not host_is_local(None)


def test_connection_refused_to_localhost_is_permanent():
    exc = ConnectionRefusedError("Connection refused")
    failure = classify(exc, base_url="http://127.0.0.1:1234")
    assert failure.kind == DEAD_ENDPOINT
    assert failure.retryable is False


class _DeadLocalProvider:
    """Fails the way a closed local port does; counts attempts."""

    def __init__(self):
        self.attempts = 0
        self.config = LLMConfig(provider="openai", model="x",
                                base_url="http://127.0.0.1:1234", api_key="k")

    async def complete(self, messages, tools=None, temperature=None,
                       max_tokens=None):
        self.attempts += 1
        raise ConnectionRefusedError("[WinError 10061] connection refused")

    async def stream(self, messages, tools=None, temperature=None,
                     max_tokens=None):
        self.attempts += 1
        raise ConnectionRefusedError("[WinError 10061] connection refused")
        yield  # pragma: no cover - keeps this an async generator

    async def close(self):
        return None


def test_dead_local_endpoint_fails_on_the_first_attempt():
    primary = _DeadLocalProvider()
    provider = wrap_with_resilience(primary, max_retries=5)
    with pytest.raises(ConnectionRefusedError):
        _run(provider.complete([LLMMessage(role="user", content="hi")]))
    assert primary.attempts == 1, (
        "a closed local port must fail fast: retrying it cannot start a server")


def test_client_points_at_the_endpoint_url_not_the_dead_base_url():
    """The SDK client must be built for the winner (no request to baseUrl)."""
    from kairos.llm.providers.openai_provider import OpenAIProvider

    cfg = LLMConfig(provider="openai", model="deepseek-flash",
                    api_key="test-key",
                    base_url=resolve_base_url(BOTH, default="d",
                                              suffix="/chat/completions"))
    provider = OpenAIProvider(cfg)
    assert str(provider._client.base_url).startswith("https://api.deepseek.com")
    assert "127.0.0.1" not in str(provider._client.base_url)
