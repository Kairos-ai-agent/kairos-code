"""Tests for the DNS-rebinding hardening in :mod:`kairos.netsec` (#6).

``safe_fetch`` must:
* connect to the *validated* IP (pinned), not re-resolve at connect time;
* refuse a redirect onto an internal / metadata host (re-validated first);
* transparently follow a safe redirect;
* decode gzip.

The network layer is exercised against a real local HTTP server; the host
resolution + SSRF validation are stubbed so we can assert the pinning and the
redirect re-validation behaviour deterministically.
"""
from __future__ import annotations

import gzip
import ipaddress
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from kairos import netsec


class _Handler(BaseHTTPRequestHandler):
    def _send(self, status, body: bytes, extra=None):
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/redirect-internal":
            self.send_response(302)
            self.send_header("Location", "http://internal.test/secret")
            self.end_headers()
            return
        if self.path == "/redirect-ok":
            self.send_response(302)
            self.send_header("Location", f"http://example.test:{self.server.server_address[1]}/final")
            self.end_headers()
            return
        if self.path == "/gz":
            body = gzip.compress(b"compressed body")
            self._send(200, body, {"Content-Encoding": "gzip"})
            return
        if self.path == "/chunked":
            self.send_response(200)
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            for part in (b"chunk-", b"one-", b"two"):
                self.wfile.write(f"{len(part):x}\r\n".encode() + part + b"\r\n")
            self.wfile.write(b"0\r\n\r\n")
            return
        if self.path.startswith("/loop/"):
            n = int(self.path.rsplit("/", 1)[-1])
            self.send_response(302)
            self.send_header(
                "Location",
                f"http://example.test:{self.server.server_address[1]}/loop/{n + 1}",
            )
            self.end_headers()
            return
        if self.path == "/final":
            self._send(200, b"followed redirect")
            return
        self._send(200, b"hello from pinned fetch")

    def log_message(self, *args):
        pass


@pytest.fixture
def server():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield port
    srv.shutdown()


@pytest.fixture
def fake_netsec(monkeypatch):
    """Stub resolution + SSRF validation: example.test => 127.0.0.1 (allowed),
    internal.test => refuse. This lets us prove pinning and redirect checks."""
    def fake_validate(url, *, what="url", allow_fake_ip=False):  # noqa: ARG001
        host = url.split("://", 1)[-1].split("/", 1)[0].split(":")[0].lower()
        if host == "internal.test":
            raise ValueError("internal host blocked by SSRF guard")
        return True

    def fake_resolve(host, *, allow_fake_ip=False):  # noqa: ARG001
        host = host.lower()
        if host == "internal.test":
            raise ValueError("internal host blocked by resolver")
        return [ipaddress.ip_address("127.0.0.1")]

    monkeypatch.setattr(netsec, "validate_public_url", fake_validate)
    monkeypatch.setattr(netsec, "resolve_public_ips", fake_resolve)


def test_safe_fetch_pins_validated_ip(server, fake_netsec):
    status, headers, body = netsec.safe_fetch(f"http://example.test:{server}/")
    assert status == 200
    # The body can only have come from the local server, proving the socket
    # connected to the *resolved* 127.0.0.1 rather than re-resolving the host.
    assert body == b"hello from pinned fetch"


def test_safe_fetch_blocks_redirect_to_internal(server, fake_netsec):
    with pytest.raises(ValueError):
        netsec.safe_fetch(f"http://example.test:{server}/redirect-internal")


def test_safe_fetch_follows_safe_redirect(server, fake_netsec):
    status, headers, body = netsec.safe_fetch(f"http://example.test:{server}/redirect-ok")
    assert status == 200
    assert body == b"followed redirect"


def test_safe_fetch_decodes_gzip(server, fake_netsec):
    status, headers, body = netsec.safe_fetch(f"http://example.test:{server}/gz")
    assert status == 200
    assert body == b"compressed body"


def test_resolve_public_ips_refuses_internal():
    with pytest.raises(ValueError):
        netsec.resolve_public_ips("127.0.0.1")
    with pytest.raises(ValueError):
        netsec.resolve_public_ips("169.254.169.254")


def test_safe_fetch_decodes_chunked(server, fake_netsec):
    """Chunked bodies are ours to reassemble — there is no urllib here."""
    status, _, body = netsec.safe_fetch(f"http://example.test:{server}/chunked")
    assert status == 200
    assert body == b"chunk-one-two"


def test_safe_fetch_gives_up_on_a_redirect_loop(server, fake_netsec):
    """A bouncing target must not be followed forever."""
    with pytest.raises(ValueError):
        netsec.safe_fetch(f"http://example.test:{server}/loop/0")


def test_safe_fetch_refuses_a_non_http_scheme():
    with pytest.raises(ValueError):
        netsec.safe_fetch("file:///etc/passwd")
