"""SSRF guard vs. fake-IP DNS proxies.

Clash / v2ray / sing-box in "fake-ip" mode answer every proxied domain with an
address from the RFC 2544 benchmarking block (198.18.0.0/15). The config
endpoints used to treat those answers as private, so the LLM test-connection
probe rejected a perfectly public API:

    POST /api/config/test_connection -> {ok: false,
      detail: "connection failed: endpoint_url must be a public http(s) URL;
               host is internal, loopback, private, or a cloud-metadata
               endpoint"}

with ``integrate.api.nvidia.com`` resolving to 198.18.0.132.

The allowance is deliberately narrow (``allow_fake_ip``): the address must be
inside 198.18.0.0/15 and nothing else may fail. Web-fetch asks for it too.

That last part changed. The original split gave the config probe the allowance
and left ``webfetch`` strict, on the theory that a hijacked name is
indistinguishable from a LAN name. In practice, on a fake-IP machine that made
the tool refuse **every** public URL -- with an error naming loopback and
cloud-metadata, which reads as "the agent has no web permission". The strict
verdict also bought nothing there: the pinned address is a proxy token and the
local resolver decides the real destination. So the tool now asks for the same
narrow allowance, and ``KAIROS_STRICT_DNS=1`` restores the old refusal.
"""

from __future__ import annotations

import ipaddress
import socket

import pytest

import kairos.netsec as netsec


def _answers(*ips: str):
    """Build a getaddrinfo-style answer list for the given addresses."""
    out = []
    for ip in ips:
        family = socket.AF_INET6 if ":" in ip else socket.AF_INET
        out.append((family, socket.SOCK_STREAM, socket.IPPROTO_TCP, "",
                    (ip, 0)))
    return out


@pytest.fixture
def dns(monkeypatch):
    """Point getaddrinfo at a fixed answer set for one test."""
    def install(*ips: str):
        def fake_getaddrinfo(host, *args, **kwargs):  # noqa: ANN001
            return _answers(*ips)
        monkeypatch.setattr(netsec.socket, "getaddrinfo", fake_getaddrinfo)
    return install


# ---------------------------------------------------------------------------
# The config path (what the settings drawer uses)
# ---------------------------------------------------------------------------


def test_config_target_accepts_a_fake_ip_answer(dns):
    dns("198.18.0.132")
    # No extra argument: the config guard owns this relaxation.
    netsec.validate_config_fetch_url(
        "https://integrate.api.nvidia.com/v1/chat/completions")


def test_config_probe_can_pin_the_fake_ip(dns, monkeypatch):
    dns("198.18.1.214")
    seen = {}

    def fake_connect(addr, timeout=0):  # noqa: ANN001
        seen["addr"] = addr
        raise OSError("stop before any socket is opened")

    monkeypatch.setattr(netsec.socket, "create_connection", fake_connect)
    with pytest.raises(OSError):
        netsec.safe_fetch("https://api.openai.com/v1/models",
                          allow_fake_ip=True)
    assert seen["addr"] == ("198.18.1.214", 443)


# ---------------------------------------------------------------------------
# Everything else stays strict
# ---------------------------------------------------------------------------


def test_web_fetch_still_refuses_the_same_answer(dns):
    """The raw default stays strict; only a caller that asks gets the allowance."""
    dns("198.18.0.48")
    assert not netsec.is_public_url("https://github.com/")
    assert not netsec.is_public_url("http://internal.corp/")
    with pytest.raises(ValueError):
        netsec.resolve_public_ips("internal.corp")


# ---------------------------------------------------------------------------
# The web-fetch tool (what the agent actually calls)
# ---------------------------------------------------------------------------


def _fetch(url: str):
    import asyncio

    from kairos.tools.webfetch import WebFetchTool
    return asyncio.run(WebFetchTool().execute(url=url))


def test_web_fetch_tool_accepts_a_fake_ip_answer(dns, monkeypatch):
    """Otherwise every fetch on a Clash / sing-box machine fails as "internal"."""
    dns("198.18.0.64")
    seen = {}

    async def fake_fetch(url, *, timeout=20.0, max_chars=None, allow_fake_ip=False):
        seen["allow"] = allow_fake_ip
        return 200, {"content-type": "text/html"}, "hello"

    monkeypatch.setattr(netsec, "safe_fetch_async", fake_fetch)
    result = _fetch("https://example.com/")
    assert result.success is True and result.output == "hello"
    # The tool must validate and fetch under the *same* policy, or the two
    # checks disagree and the fetch dies inside safe_fetch.
    assert seen["allow"] is True


@pytest.mark.parametrize("answer", ["127.0.0.1", "10.1.2.3", "192.168.1.10",
                                    "169.254.169.254"])
def test_web_fetch_tool_still_refuses_internal_targets(dns, answer):
    dns(answer)
    result = _fetch("https://looks-public.example/")
    assert result.success is False
    assert "internal" in (result.error or "")


def test_web_fetch_tool_still_refuses_a_fake_ip_literal(dns):
    dns("198.18.0.64")
    result = _fetch("https://198.18.0.132/v1")
    assert result.success is False


def test_safe_fetch_async_forwards_the_allowance(monkeypatch):
    from kairos import netsec as ns

    seen = {}

    def fake_safe_fetch(url, *, timeout=20.0, allow_fake_ip=False):
        seen["allow"] = allow_fake_ip
        return 200, {}, b"ok"

    monkeypatch.setattr(ns, "safe_fetch", fake_safe_fetch)
    import asyncio

    status, _headers, text = asyncio.run(
        ns.safe_fetch_async("https://example.com/", allow_fake_ip=True))
    assert (status, text) == (200, "ok")
    assert seen["allow"] is True


def test_fake_ip_literal_stays_blocked():
    """Nobody writes an endpoint as 198.18.x.y; it can be the proxy gateway."""
    for allow in (False, True):
        assert not netsec.is_public_url("https://198.18.0.132/v1",
                                        allow_fake_ip=allow)
        with pytest.raises(ValueError):
            netsec.resolve_public_ips("198.18.0.132", allow_fake_ip=allow)


def test_private_lan_and_metadata_stay_refused_even_for_config(dns):
    for ip in ("10.0.0.5", "192.168.1.10", "169.254.169.254"):
        dns(ip)
        with pytest.raises(ValueError):
            netsec.validate_config_fetch_url("https://llm.example/v1")


def test_mixed_fake_and_private_is_refused(dns):
    """One genuine private address in the set wins over the fake-IP answer."""
    dns("198.18.0.132", "192.168.1.10")
    assert not netsec.is_public_url("https://rebind.example/", allow_fake_ip=True)
    with pytest.raises(ValueError):
        netsec.resolve_public_ips("rebind.example", allow_fake_ip=True)


def test_env_switch_restores_the_strict_verdict(dns, monkeypatch):
    monkeypatch.setenv("KAIROS_STRICT_DNS", "1")
    dns("198.18.0.132")
    with pytest.raises(ValueError):
        netsec.validate_config_fetch_url("https://integrate.api.nvidia.com/v1")


def test_public_answers_are_unaffected(dns):
    dns("112.13.210.86", "39.173.157.74")
    assert netsec.is_public_url("https://api.deepseek.com/v1/chat/completions")
    ips = netsec.resolve_public_ips("api.deepseek.com")
    assert ips[0] == ipaddress.ip_address("112.13.210.86")


# ---------------------------------------------------------------------------
# When the answer is a proxy token, the *name* has to carry the verdict
# ---------------------------------------------------------------------------


def test_a_fake_ip_answer_makes_a_reserved_name_internal(dns):
    """A fake-IP resolver answers ``internal.corp`` too -- so judge the name."""
    dns("198.18.0.65")
    for url in ("http://internal.corp/", "http://intranet/",
                "http://wiki.local/", "http://box.home/",
                "http://router.lan/", "http://api.internal/"):
        assert not netsec.is_public_url(url), url
        with pytest.raises(ValueError):
            netsec.validate_fetch_url(url)


def test_a_fake_ip_answer_still_admits_a_public_name(dns):
    dns("198.18.0.64")
    netsec.validate_fetch_url("https://example.com/")
    netsec.validate_fetch_url("https://api.deepseek.com/v1/chat/completions")


def test_a_public_looking_name_is_documented_residual_risk(dns):
    """Known limit: name shape cannot tell ``wiki.mycorp.com`` from a public host.

    Asserted (not fixed) so the boundary is visible: under a fake-IP proxy the
    egress path is the proxy either way, so the gate cannot decide this.
    """
    dns("198.18.0.64")
    netsec.validate_fetch_url("https://wiki.mycorp.com/")
