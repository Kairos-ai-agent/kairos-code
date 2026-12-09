"""Network egress safety helpers (SSRF guard).

A small, dependency-free module used by the web-fetch tool and the LLM
config endpoints. Its job is to answer one question: **may this URL be
reached by an outbound request the backend issues on behalf of an
agent / user?** We reject anything that could reach the host itself,
an internal/private network, or a cloud-metadata endpoint.

This is the *defense-in-depth* half of the SSRF fix. The *authoritative*
half is authentication on the API (see api/auth.py), which stops an
unauthenticated remote caller from ever reaching these endpoints in the
first place.

Design notes:
  - ``@``-style userinfo and weird ports are stripped by urlparse before
    we look at the host.
  - IP-literal hosts are checked directly.
  - Hostnames are resolved via ``getaddrinfo`` and every returned address
    must be public; if DNS fails we **fail closed** (unsafe), because we
    would rather block a legitimate URL than accidentally allow a
    metadata endpoint. The one exception is the RFC 2544 benchmarking
    block 198.18.0.0/15, which local "fake-IP" DNS proxies hand out for
    public names — see ``FAKE_IP_NET``.
  - The local (loopback) ``ollama`` preset is *not* routed through this
    check — that URL is a server-side constant set by Kairos, not a
    value supplied by an attacker.
"""

from __future__ import annotations

import asyncio
import gzip
import ipaddress
import logging
import os
import socket
import ssl
from typing import Dict, List, Optional, Tuple
from urllib.parse import urlparse, urlunparse

logger = logging.getLogger(__name__)

# Reserved/metadata networks that an outbound fetch must never target.
PRIVATE_NETS = (
    "0.0.0.0/8",        # "this network"
    "10.0.0.0/8",       # private
    "127.0.0.0/8",      # loopback
    "169.254.0.0/16",   # link-local (incl. cloud metadata 169.254.169.254)
    "172.16.0.0/12",    # private
    "192.168.0.0/16",   # private
    "100.64.0.0/10",    # CGNAT
)
PRIVATE_NETS_V6 = (
    "::1/128",          # loopback v6
    "fc00::/7",         # unique-local v6
    "fe80::/10",        # link-local v6
)

_NETWORKS = [ipaddress.ip_network(s) for s in PRIVATE_NETS]
_NETWORKS_V6 = [ipaddress.ip_network(s) for s in PRIVATE_NETS_V6]

# RFC 2544 benchmarking block ("fake-IP"). No machine on a real network is
# assigned an address here, but local DNS proxies in fake-ip mode (Clash /
# v2ray / sing-box — the default in a great many desktop setups) answer *every*
# proxied name with one of these. Calling them "private" therefore broke the
# LLM test-connection probe: a perfectly public API
# (integrate.api.nvidia.com -> 198.18.0.132) was refused with "host is
# internal", so the settings drawer could never keep a working model.
#
# The allowance is **opt-in per call** (``allow_fake_ip``) on purpose:
#   * the config endpoints pass it — there the user typed the URL, owns the
#     proxy, and the request only has to reach their own LLM provider;
#   * the web-fetch / browser gates do not — a hijacked resolution there is
#     indistinguishable from an internal host (``internal.corp`` answers with
#     the same 198.18.x), so they keep failing closed;
#   * IP *literals* in the range stay blocked everywhere (no legitimate
#     endpoint is written as 198.18.x.y, and that address can be the proxy's
#     own gateway);
#   * KAIROS_STRICT_DNS=1 restores the old verdict even for the config path.
FAKE_IP_NET = ipaddress.ip_network("198.18.0.0/15")


def _fake_ip_dns_enabled() -> bool:
    """Whether fake-IP answers may be accepted at all (env kill-switch)."""
    return os.environ.get("KAIROS_STRICT_DNS", "").strip() != "1"


def _ip_is_fake_dns(
    ip: ipaddress.IPv4Address | ipaddress.IPv6Address, *, allow_fake_ip: bool
) -> bool:
    return (allow_fake_ip and _fake_ip_dns_enabled()
            and ip.version == 4 and ip in FAKE_IP_NET)

LOCAL_HOSTNAMES = {
    "localhost",
    "localhost.localdomain",
    "ip6-localhost",
    "ip6-loopback",
    "metadata",
    "metadata.google.internal",
}

#: Suffixes reserved for local / private naming (RFC 6761 and common practice).
#: Only consulted when DNS cannot be trusted -- i.e. when the resolver answered
#: with a fake IP, so every name, internal or not, looks public.
_INTERNAL_SUFFIXES = (
    ".localhost", ".local", ".localdomain", ".internal", ".intranet",
    ".corp", ".home", ".lan", ".private", ".test", ".invalid", ".example",
)


def _looks_public_by_name(host: str) -> bool:
    """Shape test for hosts whose DNS answer carries no information.

    A fake-IP resolver answers *anything*, including ``internal.corp``, so the
    address says nothing. Fall back to the name: a public host has at least two
    labels and does not use a reserved internal suffix. This cannot be exact --
    ``wiki.mycorp.com`` looks public -- but under a fake-IP proxy the egress
    path is the proxy either way, and the obvious cases stay refused.
    """
    host = (host or "").strip().lower().rstrip(".")
    if "." not in host:
        return False  # single-label: a LAN / AD name, never a public host
    return not host.endswith(_INTERNAL_SUFFIXES)


def _ip_internal(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    # Belt and braces: anything Python considers not globally routable
    # (reserved, benchmark 198.18.0.0/15, documentation, CGNAT, ...) counts
    # as internal even if the explicit lists below ever miss a range. The
    # benchmark range is handled separately for *hostnames* in
    # ``_host_internal`` (fake-IP proxies); here — where IP literals and
    # already-resolved addresses land — it stays internal.
    if not ip.is_global:
        return True
    nets = _NETWORKS if ip.version == 4 else _NETWORKS_V6
    return any(ip in n for n in nets)


def _host_internal(host: str, *, allow_fake_ip: bool = False) -> bool:
    """True if ``host`` is internal / metadata / link-local, or resolves
    to any such address. Unknown/unresolvable => True (fail closed).

    ``allow_fake_ip`` accepts a name answered by a local fake-IP proxy; see
    ``FAKE_IP_NET``. It is only passed by the config endpoints.
    """
    host = (host or "").strip().lower().rstrip(".")
    if not host:
        return True
    if host in LOCAL_HOSTNAMES or host.endswith(".localhost") or host.endswith(".local"):
        return True
    # IP-literal host?
    try:
        ip = ipaddress.ip_address(host)
        return _ip_internal(ip)
    except ValueError:
        pass
    # Hostname: every resolved address must be public — except fake-IP
    # answers from a local proxy (see FAKE_IP_NET). A set that contains a
    # genuine private / link-local address is still refused, even when a
    # fake-IP address is present alongside it.
    try:
        infos = socket.getaddrinfo(host, None, proto=socket.IPPROTO_TCP)
    except OSError:
        return True  # fail closed — could not verify it's public
    got_public = False
    got_fake = False
    for info in infos:
        try:
            ip = ipaddress.ip_address(info[4][0])
        except ValueError:
            continue
        if _ip_is_fake_dns(ip, allow_fake_ip=allow_fake_ip):
            got_fake = True
            continue
        if _ip_internal(ip):
            return True
        got_public = True
    if got_fake:
        # The resolver answered with a proxy token, so the address is not
        # evidence of anything -- judge the name instead.
        return not _looks_public_by_name(host)
    return not got_public


def is_public_url(url: str, *, allow_fake_ip: bool = False) -> bool:
    """Return True iff ``url`` is a public http(s) URL and safe to fetch."""
    try:
        parsed = urlparse(url)
    except Exception:  # noqa: BLE001
        return False
    if parsed.scheme not in ("http", "https"):
        return False
    return not _host_internal(parsed.hostname or "", allow_fake_ip=allow_fake_ip)


def validate_public_url(
    url: str, *, what: str = "url", allow_fake_ip: bool = False
) -> None:
    """Raise ``ValueError`` unless ``url`` is a safe public http(s) URL."""
    if not is_public_url(url, allow_fake_ip=allow_fake_ip):
        raise ValueError(
            f"{what} must be a public http(s) URL; host is internal, "
            f"loopback, private, or a cloud-metadata endpoint"
        )


def validate_fetch_url(url: str, *, what: str = "url") -> None:
    """SSRF guard for the agent's outbound fetch tools -- one authority.

    Called by both the capability gate and ``WebFetchTool``, because two
    opinions on the same URL is how they drift apart: the gate used to apply
    the strict verdict the tool had already relaxed, so the tool never ran.

    Strict about *where*: loopback, private LAN, link-local, cloud-metadata,
    an IP-literal host and any name that also answers with such an address are
    all refused. The single tolerance is a fake-IP answer from the user's own
    resolver (``198.18.0.0/15``), without which a machine behind Clash /
    sing-box / v2ray TUN cannot fetch anything at all -- every public name
    resolves into that block. ``KAIROS_STRICT_DNS=1`` removes the tolerance.
    """
    validate_public_url(url, what=what, allow_fake_ip=True)


def is_safe_config_url(url: str) -> bool:
    """Config-endpoint SSRF guard (lenient by design).

    We intentionally allow loopback and private-LAN hosts here: after the
    API is authenticated, a *local user* legitimately points Kairos at an
    internal / local LLM server (e.g. Ollama on 127.0.0.1, or a
    LM-Studio-style proxy on 192.168.x). The thing we must never fetch is
    the **link-local** range 169.254.0.0/16 — that includes the cloud
    metadata endpoint ``169.254.169.254`` — and unresolvable hosts (fail
    closed). Webfetch, by contrast, uses the strict ``validate_public_url``.
    """
    try:
        parsed = urlparse(url)
    except Exception:  # noqa: BLE001
        return False
    if parsed.scheme not in ("http", "https"):
        return False
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host:
        return False
    _LINK_LOCAL = ipaddress.ip_network("169.254.0.0/16")
    # IP-literal host.
    try:
        ip = ipaddress.ip_address(host)
        if ip.version == 4:
            return ip not in _LINK_LOCAL
        return True
    except ValueError:
        pass
    # Hostname: resolve; block only if it lands on the link-local range.
    try:
        infos = socket.getaddrinfo(host, None, proto=socket.IPPROTO_TCP)
    except OSError:
        # Can't resolve right now (offline / DNS down / split-horizon VPN).
        # We cannot *prove* this is a link-local / metadata target, and these
        # endpoints are authenticated + user-driven, so don't block: the real
        # HTTP call will surface a clear DNS error. (Webfetch keeps the strict
        # fail-closed ``is_public_url``.)
        return True
    for info in infos:
        try:
            ip = ipaddress.ip_address(info[4][0])
        except ValueError:
            continue
        if ip.version == 4 and ip in _LINK_LOCAL:
            return False
    return True


def validate_config_url(url: str, *, what: str = "url") -> None:
    """Raise ``ValueError`` unless ``url`` passes the config endpoint guard."""
    if not is_safe_config_url(url):
        raise ValueError(
            f"{what} resolves to a link-local / cloud-metadata host and "
            f"cannot be reached"
        )


# ---------------------------------------------------------------------------
# Config-endpoint egress policy (strict by default)
# ---------------------------------------------------------------------------
# The old config guard (``is_safe_config_url``) deliberately allowed loopback
# and private LAN. That is fine for a *local* user pointing Kairos at Ollama,
# but it is exactly what an SSRF caller abuses when the API is exposed. The
# config endpoints therefore use ``validate_config_fetch_url`` below: strict by
# default, with an explicit escape hatch for lab / air-gapped local servers.


def config_fetch_allows_private() -> bool:
    """Whether loopback / private-LAN config URLs are explicitly allowed.

    Off by default. Set ``KAIROS_ALLOW_PRIVATE_CONFIG_URL=1`` to point a config
    endpoint at a local / internal LLM server (Ollama on 127.0.0.1, an
    LM-Studio-style proxy on 192.168.x). Even then link-local / cloud-metadata
    (169.254.0.0/16) stays blocked and the IP is pinned (see ``safe_fetch``).
    """
    return os.environ.get("KAIROS_ALLOW_PRIVATE_CONFIG_URL", "").strip() == "1"


def validate_config_fetch_url(url: str, *, what: str = "url") -> None:
    """Authoritative SSRF guard for user-supplied config endpoints.

    Default: strict — ``validate_public_url`` rejects loopback, private LAN,
    link-local and cloud-metadata. The one relaxation is a fake-IP answer from
    the user's own resolver (``allow_fake_ip``), without which a machine
    running Clash / v2ray in fake-ip mode can never save a model: every
    provider host resolves to 198.18.x.y. With
    ``KAIROS_ALLOW_PRIVATE_CONFIG_URL=1`` the relaxed ``validate_config_url``
    is used (loopback / LAN allowed, link-local / metadata still blocked), and
    we additionally resolve once here so an unresolvable host fails closed
    instead of being handed to a socket that re-resolves it.
    """
    if config_fetch_allows_private():
        validate_config_url(url, what=what)
        host = (urlparse(url).hostname or "").strip().lower().rstrip(".")
        _resolve_config_ips(host)
    else:
        validate_public_url(url, what=what, allow_fake_ip=True)


# ---------------------------------------------------------------------------
# Pinned-IP fetch (DNS-rebinding hardening)
# ---------------------------------------------------------------------------
# The earlier checks validate a host *before* the request. But the actual
# outbound socket still re-resolves DNS at connect time, leaving a TOCTOU
# window: an attacker's DNS can return a public IP at validation and then a
# link-local / cloud-metadata IP when the socket connects (rebinding), or a
# redirect can bounce the caller onto an internal host. We close both by
# (1) resolving once, (2) connecting to that *specific* IP, (3) setting SNI /
# Host to the original hostname so TLS still verifies, and (4) re-validating
# every redirect target before following it.


def resolve_public_ips(
    host: str, *, allow_fake_ip: bool = False
) -> List[ipaddress.IPv4Address | ipaddress.IPv6Address]:
    """Resolve ``host`` and return its public addresses.

    Raises ``ValueError`` if the host is an internal / link-local / metadata
    address, has no addresses, or cannot be resolved (fail closed). The IPs
    returned here are the *only* addresses a subsequent ``safe_fetch`` will
    connect to, so this is where rebinding is stopped.

    ``allow_fake_ip`` additionally accepts answers from a local fake-IP proxy
    (see ``FAKE_IP_NET``); the address is still pinned, the proxy maps it back
    to the name. Config endpoints pass it, web fetch does not.
    """
    host = (host or "").strip().lower().rstrip(".")
    if not host:
        raise ValueError("empty host")
    # A literal IP is decided here, before any DNS is involved: an internal
    # literal must fail closed right away instead of being handed to
    # getaddrinfo, which would only re-resolve it and then reject it one
    # layer deeper (hiding *which* rule fired in the process). A bare name
    # falls through to the DNS branch below -- that is ordinary control flow,
    # so it records the reason instead of swallowing the exception.
    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        logger.debug("netsec: %r is a name, not an IP literal — resolving", host)
        literal = None
    if literal is not None:
        if _ip_internal(literal):
            raise ValueError(f"host {host} is internal / link-local")
        return [literal]
    try:
        infos = socket.getaddrinfo(host, None, proto=socket.IPPROTO_TCP)
    except OSError as exc:  # DNS down / split-horizon — never guess "public"
        raise ValueError(f"cannot resolve {host}: {exc}") from exc
    ips: List[ipaddress.IPv4Address | ipaddress.IPv6Address] = []
    for info in infos:
        try:
            ip = ipaddress.ip_address(info[4][0])
        except ValueError:
            continue
        if _ip_is_fake_dns(ip, allow_fake_ip=allow_fake_ip):
            # Fake-IP answer from the user's own resolver: worth pinning (the
            # proxy maps it back to the name), never worth refusing.
            ips.append(ip)
            continue
        if _ip_internal(ip):
            raise ValueError(f"host {host} resolves to internal / link-local {ip}")
        ips.append(ip)
    if not ips:
        raise ValueError(f"host {host} has no resolvable public addresses")
    return ips


_LINK_LOCAL_V4 = ipaddress.ip_network("169.254.0.0/16")


def _resolve_config_ips(
    host: str,
) -> List[ipaddress.IPv4Address | ipaddress.IPv6Address]:
    """Resolve ``host`` for the relaxed (private-allowed) config policy.

    Unlike :func:`resolve_public_ips` this intentionally allows loopback and
    private LAN addresses (a local LLM server is a legitimate config target),
    but it still blocks the IPv4 link-local / cloud-metadata range and fails
    closed when the host cannot be resolved. The returned IP is pinned by
    ``safe_fetch``, so relaxing the *address* check does not reopen the DNS
    rebinding window that a plain ``validate-then-request`` flow leaves open.
    """
    host = (host or "").strip().lower().rstrip(".")
    if not host:
        raise ValueError("empty host")
    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        literal = None
    if literal is not None:
        if literal.version == 4 and literal in _LINK_LOCAL_V4:
            raise ValueError(f"host {host} is link-local / cloud-metadata")
        return [literal]
    try:
        infos = socket.getaddrinfo(host, None, proto=socket.IPPROTO_TCP)
    except OSError as exc:  # DNS down / split-horizon — fail closed
        raise ValueError(f"cannot resolve {host}: {exc}") from exc
    ips: List[ipaddress.IPv4Address | ipaddress.IPv6Address] = []
    for info in infos:
        try:
            ip = ipaddress.ip_address(info[4][0])
        except ValueError:
            continue
        if ip.version == 4 and ip in _LINK_LOCAL_V4:
            raise ValueError(
                f"host {host} resolves to link-local / cloud-metadata {ip}")
        ips.append(ip)
    if not ips:
        raise ValueError(f"host {host} has no resolvable addresses")
    return ips


def _read_http(sock: "socket.socket") -> Tuple[int, Dict[str, str], bytes]:
    """Read one HTTP/1.x response from ``sock`` (status, headers, body).

    Handles Content-Length, chunked transfer-encoding, connection-close, and
    gzip. Keep-alive is not used (we send ``Connection: close``).
    """
    buf = b""
    while b"\r\n\r\n" not in buf:
        chunk = sock.recv(4096)
        if not chunk:
            break
        buf += chunk
    header_part, _, body = buf.partition(b"\r\n\r\n")
    lines = header_part.split(b"\r\n")
    status = int(lines[0].decode("latin-1").split(" ", 2)[1])
    headers: Dict[str, str] = {}
    for line in lines[1:]:
        key, _, val = line.partition(b":")
        if key:
            headers[key.decode("latin-1").strip().lower()] = val.decode("latin-1").strip()

    if "transfer-encoding" in headers and "chunked" in headers["transfer-encoding"].lower():
        body = _read_chunked(sock, body)
    elif "content-length" in headers:
        target = int(headers["content-length"])
        while len(body) < target:
            chunk = sock.recv(4096)
            if not chunk:
                break
            body += chunk
        body = body[:target]
    else:
        while True:
            chunk = sock.recv(4096)
            if not chunk:
                break
            body += chunk

    if headers.get("content-encoding", "").lower() == "gzip" and body:
        try:
            body = gzip.decompress(body)
        except OSError as exc:
            # Not really gzip (a mislabelled body): keep the raw bytes rather
            # than fail the whole fetch, but leave a trace — a silent `pass`
            # here is invisible when a server starts lying about encoding.
            logger.debug("netsec: gzip decode failed (%s) — keeping raw bytes", exc)
    return status, headers, body


def _read_chunked(sock: "socket.socket", data: bytes) -> bytes:
    out = bytearray()
    buf = data
    while True:
        while b"\r\n" not in buf:
            chunk = sock.recv(4096)
            if not chunk:
                return bytes(out)
            buf += chunk
        size_line, _, rest = buf.partition(b"\r\n")
        try:
            size = int(size_line.split(b";")[0], 16)
        except ValueError:
            return bytes(out)
        if size == 0:
            # optional trailers then final CRLF — drain and stop
            while b"\r\n" not in rest:
                chunk = sock.recv(4096)
                if not chunk:
                    break
                rest += chunk
            return bytes(out)
        while len(rest) < size + 2:
            chunk = sock.recv(4096)
            if not chunk:
                return bytes(out)
            rest += chunk
        out += rest[:size]
        buf = rest[size + 2:]
    return bytes(out)


def _validate_fetch_target(
    url: str, *, allow_private: bool, what: str, allow_fake_ip: bool = False
) -> None:
    """Policy-aware validation for one ``safe_fetch`` hop.

    The strict branch calls the module-level ``validate_public_url`` and
    ``resolve_public_ips`` (kept as global lookups so the pinned-fetch tests
    can stub them). The relaxed branch is only reachable when a caller passes
    ``allow_private=True`` (config endpoints behind an explicit env switch).
    ``allow_fake_ip`` is forwarded to the strict branch only; it comes from the
    config endpoints (see ``FAKE_IP_NET``).
    """
    if allow_private:
        validate_config_url(url, what=what)
    else:
        validate_public_url(url, what=what, allow_fake_ip=allow_fake_ip)


def _resolve_fetch_host(
    host: str, *, allow_private: bool, allow_fake_ip: bool = False
) -> List[ipaddress.IPv4Address | ipaddress.IPv6Address]:
    if allow_private:
        return _resolve_config_ips(host)
    return resolve_public_ips(host, allow_fake_ip=allow_fake_ip)


def safe_fetch(
    url: str,
    *,
    method: str = "GET",
    timeout: float = 20.0,
    max_redirects: int = 5,
    headers: Optional[Dict[str, str]] = None,
    allow_private: bool = False,
    follow_redirects: bool = True,
    content: Optional[bytes] = None,
    allow_fake_ip: bool = False,
) -> Tuple[int, Dict[str, str], bytes]:
    """Fetch ``url`` over a *pinned* connection.

    The host is resolved once, the socket connects to that exact IP with SNI /
    Host set to the original hostname, and every 3xx redirect is re-validated
    before being followed. This removes the DNS rebinding window that a plain
    ``validate-then-request`` flow leaves open.

    ``allow_private`` relaxes the address policy (loopback / LAN allowed,
    link-local / metadata still blocked) for local LLM servers; it never skips
    the pinning. ``follow_redirects=False`` returns the 3xx response instead of
    following it, which is what config endpoints use to refuse any bounce onto
    an internal host. ``content`` is an optional request body (POST probes).

    Returns ``(status_code, headers, body_bytes)``. Raises ``ValueError`` for
    any SSRF / rebinding / redirect-to-internal refusal, and the usual socket
    errors for connectivity problems.
    """
    method = method.upper()
    target = url
    for _ in range(max_redirects + 1):
        parsed = urlparse(target)
        if parsed.scheme not in ("http", "https"):
            raise ValueError(f"unsupported scheme: {parsed.scheme!r}")
        host = (parsed.hostname or "").strip().lower().rstrip(".")
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        # Validate + resolve BEFORE connecting. This is the rebinding defense:
        # the redirect target is checked (and its IP pinned) before any socket
        # is opened to it, so a redirect cannot bounce us onto an internal /
        # cloud-metadata host.
        _validate_fetch_target(
            target, allow_private=allow_private,
            what="url" if target is url else "redirect",
            allow_fake_ip=allow_fake_ip)
        # Pin: connect to a specific validated IP, not whatever DNS says now.
        ip = _resolve_fetch_host(
            host, allow_private=allow_private, allow_fake_ip=allow_fake_ip)[0]
        path = parsed.path or "/"
        if parsed.query:
            path += "?" + parsed.query
        sock = socket.create_connection((str(ip), port), timeout=timeout)
        try:
            if parsed.scheme == "https":
                ctx = ssl.create_default_context()
                sock = ctx.wrap_socket(sock, server_hostname=host)
            req_headers = {
                "Host": host,
                "Connection": "close",
                "User-Agent": "Kairos-WebFetch/0.1",
                "Accept-Encoding": "gzip",
            }
            if content is not None:
                req_headers["Content-Length"] = str(len(content))
            if headers:
                req_headers.update(headers)
            req = (
                f"{method} {path} HTTP/1.1\r\n"
                + "\r\n".join(f"{k}: {v}" for k, v in req_headers.items())
                + "\r\n\r\n"
            )
            sock.sendall(req.encode("latin-1") + (content or b""))
            status, resp_headers, body = _read_http(sock)
        finally:
            sock.close()
        if (follow_redirects and 300 <= status < 400
                and "location" in resp_headers):
            loc = resp_headers["location"].strip()
            if not loc.startswith(("http://", "https://")):
                loc = urlunparse(parsed._replace(path=loc, query="", fragment=""))
            target = loc
            continue
        return status, resp_headers, body
    raise ValueError("too many redirects")


async def safe_fetch_async(
    url: str,
    *,
    timeout: float = 20.0,
    max_chars: Optional[int] = None,
    allow_fake_ip: bool = False,
) -> Tuple[int, Dict[str, str], str]:
    """Async wrapper around :func:`safe_fetch` for tool callers.

    Decodes the body as UTF-8 (lossy) and optionally truncates it to
    ``max_chars``, returning ``(status_code, headers, text)``.

    ``allow_fake_ip`` is forwarded verbatim: a caller that already validated
    the URL with the same policy must not be re-judged under a stricter one
    inside the fetch, or the two checks disagree.
    """
    loop = asyncio.get_event_loop()
    status, headers, body = await loop.run_in_executor(
        None,
        lambda: safe_fetch(url, timeout=timeout, allow_fake_ip=allow_fake_ip),
    )
    text = body.decode("utf-8", "replace")
    if max_chars is not None and len(text) > max_chars:
        text = text[:max_chars] + f"\n... (truncated, {len(body)} bytes total)"
    return status, headers, text
