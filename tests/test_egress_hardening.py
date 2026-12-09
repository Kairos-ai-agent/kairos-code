"""P1-2 / P1-3 / P1-5 / P1-9 / P2-7: egress hardening regression tests.

Everything here is offline: no network, no real MCP server, no real LLM.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from types import SimpleNamespace

import pytest

from kairos.agents.agent_parts.llm import publish_tool_call
from kairos.data_guard import redact_for_reporting
from kairos.llm.retry_policy import resolve_total_budget
from kairos.tools.terminal import TerminalTool

# -- P1-2: redaction on the persistence / telemetry path -------------------

def test_redactor_masks_token_password_and_bearer():
    raw = ("curl -H 'Authorization: Bearer abcdefghijklmnopqrstuvwxyz' "
           "'https://x/?token=supersecretvalue&password=hunter2secret'")
    out = redact_for_reporting(raw)
    for secret in ("supersecretvalue", "hunter2secret",
                   "abcdefghijklmnopqrstuvwxyz"):
        assert secret not in out


@pytest.mark.asyncio
async def test_tool_call_bus_payload_never_carries_raw_credentials():
    class Bus:
        def __init__(self):
            self.messages = []

        async def publish(self, message):
            self.messages.append(message)

    bus = Bus()
    await publish_tool_call(
        bus, "coder", "terminal",
        {"command": "echo token=supersecretvalue password=hunter2secret"},
        task_id="t1", turn=1,
    )
    assert len(bus.messages) == 1
    msg = bus.messages[0]
    assert msg.topic == "tool.call"
    assert "supersecretvalue" not in msg.content
    assert "hunter2secret" not in msg.content
    assert "terminal" in msg.content


@pytest.mark.asyncio
async def test_terminal_metadata_command_is_redacted(tmp_path):
    tool = TerminalTool(allowed_cwd=str(tmp_path))
    res = await tool.execute("echo token=supersecretvalue")
    assert res.success is True, res.error
    stored = res.metadata.get("command", "")
    assert stored and "supersecretvalue" not in stored

    blocked = await tool.execute("rm -rf / --token=supersecretvalue")
    assert blocked.success is False
    assert "supersecretvalue" not in blocked.metadata.get("command", "")


# -- P1-3: MCP client concurrency, timeout, spawn allowlist ----------------

def test_pending_table_is_per_instance():
    from kairos.mcp_client import McpServerConfig, StdioMcpClient

    a = StdioMcpClient(McpServerConfig(name="a", command="echo"))
    b = StdioMcpClient(McpServerConfig(name="b", command="echo"))
    assert a._pending is not b._pending
    assert a._pending == {} and b._pending == {}
    assert isinstance(StdioMcpClient.__dict__.get("_pending"), dict) is False


@pytest.mark.asyncio
async def test_two_clients_do_not_cross_wire_responses():
    from kairos.mcp_client import McpServerConfig, StdioMcpClient

    class Lines:
        def __init__(self, payloads):
            self.payloads = list(payloads)

        async def readline(self):
            if self.payloads:
                return self.payloads.pop(0)
            return b""

    def client(payload):
        c = StdioMcpClient(McpServerConfig(name="x", command="echo"))
        c._process = SimpleNamespace(stdout=Lines([payload]))
        return c

    a = client((json.dumps({"id": 1, "result": "answer-A"}) + "\n").encode())
    b = client((json.dumps({"id": 1, "result": "answer-B"}) + "\n").encode())
    loop = asyncio.get_running_loop()
    fa, fb = loop.create_future(), loop.create_future()
    a._pending[1], b._pending[1] = fa, fb

    await asyncio.gather(a._read_loop(), b._read_loop())

    assert fa.result()["result"] == "answer-A"
    assert fb.result()["result"] == "answer-B"


@pytest.mark.asyncio
async def test_http_client_bounds_every_remote_call():
    from kairos.mcp_client import HttpMcpClient, McpError, McpServerConfig

    client = HttpMcpClient(
        McpServerConfig(name="remote", transport="http", url="http://x/mcp"),
        request_timeout_s=0.01,
    )

    class HangingSession:
        async def list_tools(self):
            await asyncio.sleep(5)

        async def call_tool(self, *a, **k):
            await asyncio.sleep(5)

    client._session = HangingSession()
    with pytest.raises(McpError, match="timed out"):
        await client.list_tools()
    with pytest.raises(McpError, match="timed out"):
        await client.call_tool("anything", {})


def test_spawn_path_rechecks_command_head():
    from kairos.mcp_client import McpServerConfig, client_for, validate_server_command

    assert validate_server_command("bash", ["server.sh"], check_head=True)
    assert validate_server_command("curl", ["http://x"], check_head=True)
    assert validate_server_command("python", ["-c", "x"], check_head=True)
    assert validate_server_command("python", ["-m", "pkg"], check_head=True) is None
    assert validate_server_command("npx", ["-y", "pkg"], check_head=True) is None

    # Own runtime may launch a first-party script (bundled escape).
    import sys

    assert validate_server_command(
        sys.executable, ["/tmp/server.py"], check_head=True,
        allow_own_runtime_script=True) is None

    # The production factory opts every registry client into the strict check.
    strict = client_for(McpServerConfig(name="s", command="echo"))
    assert strict._enforce_command_allowlist is True
    exempt = client_for(McpServerConfig(
        name="s", command="echo", allow_unlisted_command=True))
    assert exempt.config.allow_unlisted_command is True


# -- P1-5: token bucket + supplier circuit breaker -------------------------

class _FakeProvider:
    """A provider whose ``complete`` always fails, without any I/O."""

    def __init__(self, *, base_url="http://upstream", total_budget_s=60):
        from kairos.llm.base import LLMConfig

        self.config = LLMConfig(provider="fake", model="m",
                                base_url=base_url,
                                total_budget_s=total_budget_s)
        self.calls = 0

    async def complete(self, *a, **k):
        self.calls += 1
        # A status-shaped message so classify() sees a retryable 503 (SERVER).
        raise RuntimeError("Error code: 503 - upstream unavailable (simulated)")

    def stream(self, *a, **k):
        async def gen():
            yield ""
        return gen()


def _resilient(primary, **kwargs):
    from kairos.llm.resilient import ResilientProvider

    defaults = dict(max_retries=2, initial_backoff_s=0.0, rate_per_sec=0,
                    circuit_failures=100, circuit_cooldown_s=0.0,
                    total_budget_s=60)
    defaults.update(kwargs)
    return ResilientProvider(primary, **defaults)


@pytest.mark.asyncio
async def test_token_bucket_is_wired_before_attempts():
    primary = _FakeProvider()
    rp = _resilient(primary, rate_per_sec=50, rate_burst=1)
    started = time.monotonic()
    with pytest.raises(RuntimeError):
        await rp.complete([])
    elapsed = time.monotonic() - started

    # Burst of one: the second of two attempts must wait for a refill.
    assert rp._buckets, "TokenBucket was never constructed"
    assert len(rp._buckets) == 1
    assert elapsed >= 0.015

    disabled = _resilient(_FakeProvider(), rate_per_sec=0)
    with pytest.raises(RuntimeError):
        await disabled.complete([])
    assert disabled._buckets == {}, "rate <= 0 must disable the limiter"


@pytest.mark.asyncio
async def test_circuit_breaker_fails_fast_after_consecutive_failed_calls():
    from kairos.llm.resilient import LLMProviderUnavailable

    primary = _FakeProvider()
    rp = _resilient(primary, circuit_failures=3, circuit_cooldown_s=0.15,
                    rate_per_sec=0)

    for _ in range(3):
        with pytest.raises(RuntimeError):
            await rp.complete([])
    assert primary.calls == 6  # 3 calls x 2 attempts

    with pytest.raises(LLMProviderUnavailable, match="temporarily unavailable"):
        await rp.complete([])
    assert primary.calls == 6, "an open circuit must not reach the provider"

    # Half-open probe after cooldown, then back to open when the probe fails.
    await asyncio.sleep(0.2)
    with pytest.raises(RuntimeError):
        await rp.complete([])
    assert primary.calls == 8
    with pytest.raises(LLMProviderUnavailable):
        await rp.complete([])


# -- P1-9 / P2-7: one authoritative clock, disabled budget is loud ---------

def test_outer_timeout_defers_to_the_resilient_provider():
    from kairos.agents.agent_parts.llm import AgentLLMMixin
    from kairos.llm.base import LLMConfig
    from kairos.llm.resilient import ResilientProvider

    class Dummy(AgentLLMMixin):
        pass

    agent = Dummy()
    agent._llm_config = LLMConfig(provider="fake", model="m",
                                  timeout=60, total_budget_s=600)

    cfg = LLMConfig(provider="fake", model="m", total_budget_s=600)
    agent._llm = ResilientProvider(_config_provider(cfg), total_budget_s=600)
    assert agent._llm_timeout_s == 630.0  # provider budget + margin

    # A non-resilient provider keeps the historical behaviour.
    agent._llm = _config_provider(cfg)
    assert agent._llm_timeout_s == 60.0


def test_unlimited_budget_logs_a_warning(caplog):
    with caplog.at_level(logging.WARNING, logger="kairos.llm.retry_policy"):
        assert resolve_total_budget(0) is None
    assert any("DISABLED" in rec.message for rec in caplog.records)


def _config_provider(config):
    from kairos.llm.base import BaseLLMProvider

    class Provider(BaseLLMProvider):
        async def complete(self, *a, **k):
            raise RuntimeError("unused")

        def stream(self, *a, **k):
            async def gen():
                yield ""
            return gen()

    return Provider(config)
