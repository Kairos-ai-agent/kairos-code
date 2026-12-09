"""API token auth (api/auth.py + api/app.py install_auth).

The middleware is installed at import time (``install_auth(app)`` in
``api/app.py``), but ``token_configured()`` reads ``KAIROS_API_TOKEN`` on
*every request*, so a test may set the env var after import and the very
next request is gated. That timing is the trap this module pins down:
never re-import ``api.app`` to "apply" a token, and never assume the
token a test set earlier is still in force.

Rules under test (see ``api/auth.py``):

* ``/api/health`` is the only public path; ``/docs``, ``/redoc`` and
  ``/openapi.json`` are NOT public when a token is configured.
* With a token configured, HTTP requires ``Authorization: Bearer`` or
  ``X-API-Token``; ``?token=`` is ignored on HTTP (the URL would leak
  into logs) but accepted on the WebSocket handshake (the browser WS
  API cannot set headers).
* Without a token, loopback clients keep working, but the management
  surface (``_SENSITIVE_PREFIXES``) refuses non-loopback clients.
* Signature-verified inbound callbacks are exempt only when a token
  is actually configured.
"""

from __future__ import annotations

import asyncio

import pytest
from fastapi.testclient import TestClient
from starlette.responses import JSONResponse
from starlette.websockets import WebSocketDisconnect

from api.app import app
from api.auth import (
    AuthMiddleware,
    is_callback_path,
    is_loopback_host,
    is_sensitive_path,
)

TOKEN = "test-token-123"


@pytest.fixture(autouse=True)
def _no_token(monkeypatch):
    """Every test starts token-less; tests that need a token set it."""
    monkeypatch.delenv("KAIROS_API_TOKEN", raising=False)
    yield
    monkeypatch.delenv("KAIROS_API_TOKEN", raising=False)


@pytest.fixture(autouse=True)
def _no_browser(monkeypatch):
    """Same as tests/test_lifespan_subsystems.py: the browser manager
    must not decide whether these tests run."""
    from kairos.browser import BrowserManager

    async def _boom(self, *a, **kw):  # noqa: ANN002, ANN003
        raise RuntimeError("no browser in this environment (test)")

    monkeypatch.setattr(BrowserManager, "start", _boom, raising=True)


@pytest.fixture()
def client():
    """TestClient in lifespan-context mode (see test_lifespan_subsystems)."""
    from kairos import approvals

    with TestClient(app) as c:
        yield c
    approvals.set_channel(None)


# ---------------------------------------------------------------------------
# HTTP via TestClient
# ---------------------------------------------------------------------------


def test_health_is_public_with_and_without_token(monkeypatch, client):
    assert client.get("/api/health").status_code == 200
    monkeypatch.setenv("KAIROS_API_TOKEN", TOKEN)
    r = client.get("/api/health")
    assert r.status_code == 200
    assert r.json()["status"] == "ok"


def test_projects_open_on_loopback_without_token(client):
    r = client.get("/api/projects")
    assert r.status_code == 200
    assert "projects" in r.json()


def test_projects_require_token_when_configured(monkeypatch, client):
    monkeypatch.setenv("KAIROS_API_TOKEN", TOKEN)
    r = client.get("/api/projects")
    assert r.status_code == 401
    assert "token" in r.json()["detail"].lower()


def test_bearer_token_grants_access(monkeypatch, client):
    monkeypatch.setenv("KAIROS_API_TOKEN", TOKEN)
    r = client.get("/api/projects",
                   headers={"Authorization": f"Bearer {TOKEN}"})
    assert r.status_code == 200


def test_x_api_token_header_grants_access(monkeypatch, client):
    monkeypatch.setenv("KAIROS_API_TOKEN", TOKEN)
    r = client.get("/api/projects", headers={"X-API-Token": TOKEN})
    assert r.status_code == 200


def test_wrong_token_is_rejected(monkeypatch, client):
    monkeypatch.setenv("KAIROS_API_TOKEN", TOKEN)
    r = client.get("/api/projects",
                   headers={"Authorization": "Bearer wrong-token"})
    assert r.status_code == 401
    r = client.get("/api/projects", headers={"X-API-Token": "wrong-token"})
    assert r.status_code == 401


def test_token_env_change_takes_effect_after_import(monkeypatch, client):
    """The timing trap: install_auth ran at import time, long before
    this test set the token — the middleware must still enforce it,
    and unsetting it must open the loopback API again."""
    assert client.get("/api/projects").status_code == 200
    monkeypatch.setenv("KAIROS_API_TOKEN", TOKEN)
    assert client.get("/api/projects").status_code == 401
    assert client.get(
        "/api/projects",
        headers={"Authorization": f"Bearer {TOKEN}"}).status_code == 200
    monkeypatch.delenv("KAIROS_API_TOKEN")
    assert client.get("/api/projects").status_code == 200


def test_docs_openapi_redoc_are_not_public_with_token(monkeypatch, client):
    """With a token configured, the API surface itself is gated:
    /docs, /redoc and /openapi.json all 401 without a token and 200
    with one. They used to be public (see _NO_AUTH_PATHS comment)."""
    monkeypatch.setenv("KAIROS_API_TOKEN", TOKEN)
    headers = {"Authorization": f"Bearer {TOKEN}"}
    for path in ("/docs", "/openapi.json", "/redoc"):
        assert client.get(path).status_code == 401, path
        assert client.get(path, headers=headers).status_code == 200, path


# ---------------------------------------------------------------------------
# WebSocket handshake via TestClient
# ---------------------------------------------------------------------------


def test_ws_handshake_accepts_query_token(monkeypatch, client):
    monkeypatch.setenv("KAIROS_API_TOKEN", TOKEN)
    with client.websocket_connect(
            f"/ws/collaboration?token={TOKEN}") as ws:
        msg = ws.receive_json()
    assert msg["type"] == "init"


def test_ws_handshake_rejects_missing_and_wrong_token(monkeypatch, client):
    monkeypatch.setenv("KAIROS_API_TOKEN", TOKEN)
    with pytest.raises(WebSocketDisconnect):
        with client.websocket_connect("/ws/collaboration"):
            pass
    with pytest.raises(WebSocketDisconnect):
        with client.websocket_connect("/ws/collaboration?token=nope"):
            pass


# ---------------------------------------------------------------------------
# Direct ASGI calls: cases TestClient cannot express (a non-loopback
# client, and an HTTP ?token= that must be ignored).
# ---------------------------------------------------------------------------


def _run_middleware(scope):
    """Drive AuthMiddleware with a fake inner app; return (calls, sent)."""
    calls: list = []
    sent: list = []

    async def inner_app(scope, receive, send):
        calls.append(scope)
        if scope["type"] == "websocket":
            await send({"type": "websocket.accept"})
            return
        await JSONResponse({"ok": True})(scope, receive, send)

    async def receive():
        return {"type": "http.request", "body": b""}

    async def send(message):
        sent.append(message)

    asyncio.run(AuthMiddleware(inner_app)(scope, receive, send))
    return calls, sent


def _http_scope(path, *, client_host="testclient", query=b"",
                headers=None):
    return {
        "type": "http",
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": path,
        "query_string": query,
        "headers": headers or [],
        "client": (client_host, 1234),
        "server": ("testserver", 80),
    }


def _ws_scope(path, *, query=b"", headers=None):
    return {
        "type": "websocket",
        "http_version": "1.1",
        "scheme": "ws",
        "path": path,
        "query_string": query,
        "headers": headers or [],
        "client": ("testclient", 1234),
        "server": ("testserver", 80),
    }


def _status(sent):
    assert sent and sent[0]["type"] == "http.response.start"
    return sent[0]["status"]


def test_http_query_token_is_rejected(monkeypatch):
    """?token= is accepted on the WS handshake only. On HTTP the
    correct token in the query string must still 401 — the URL
    would leak into logs / Referer / history."""
    monkeypatch.setenv("KAIROS_API_TOKEN", TOKEN)
    _, sent = _run_middleware(_http_scope(
        "/api/projects", query=f"token={TOKEN}".encode()))
    assert _status(sent) == 401


def test_non_loopback_client_cannot_touch_sensitive_paths(monkeypatch):
    """Token-less mode is loopback-only for the management surface,
    even if lifespan enforcement was bypassed."""
    monkeypatch.delenv("KAIROS_API_TOKEN", raising=False)
    for path in ("/api/diagnostics/status", "/api/projects/settings",
                 "/api/hooks", "/metrics"):
        _, sent = _run_middleware(_http_scope(
            path, client_host="203.0.113.7"))
        assert _status(sent) == 403, path
    # The same paths from loopback pass through to the app.
    calls, sent = _run_middleware(_http_scope(
        "/api/diagnostics/status", client_host="127.0.0.1"))
    assert len(calls) == 1
    assert _status(sent) == 200


def test_callback_paths_exempt_when_token_configured(monkeypatch):
    """Inbound webhooks carry their own signature scheme, not a
    Bearer token — they are exempt, but only while a token is
    actually configured (otherwise the exemption is meaningless)."""
    monkeypatch.setenv("KAIROS_API_TOKEN", TOKEN)
    for path in ("/api/wecom/webhook", "/api/feishu/webhook",
                 "/api/im/abc123/inbound"):
        calls, _ = _run_middleware(_http_scope(path))
        assert len(calls) == 1, path
    # A non-callback path with no token is still gated.
    _, sent = _run_middleware(_http_scope("/api/projects"))
    assert _status(sent) == 401


def test_loopback_and_path_helpers():
    assert is_loopback_host("127.0.0.1")
    assert is_loopback_host("::1")
    assert is_loopback_host("localhost")
    assert is_loopback_host("testclient")
    # Fail-closed: an empty/unknown host is NOT loopback (it used to be,
    # which let client-less scopes past the token-less management guard).
    assert not is_loopback_host("")
    assert not is_loopback_host(None)  # type: ignore[arg-type]
    assert not is_loopback_host("8.8.8.8")
    # A private LAN address is NOT loopback: binding to it without a
    # token is exactly the misconfiguration enforce_bind_auth refuses.
    assert not is_loopback_host("192.168.1.5")
    assert not is_loopback_host("10.0.0.2")

    assert is_sensitive_path("/api/diagnostics/status")
    assert is_sensitive_path("/api/projects/settings")
    assert is_sensitive_path("/api/projects/cost")
    assert is_sensitive_path("/api/config/settings")
    assert is_sensitive_path("/api/workbench/diff")
    assert is_sensitive_path("/api/fs/list")
    assert is_sensitive_path("/api/agents-md")
    assert is_sensitive_path("/api/borrowed/abc/hooks")
    assert is_sensitive_path("/api/borrowed/abc/a2a/register")
    assert not is_sensitive_path("/api/projects")
    assert not is_sensitive_path("/api/health")

    assert is_callback_path("/api/wecom/webhook")
    assert is_callback_path("/api/feishu/webhook")
    assert is_callback_path("/api/hooks/github")
    assert is_callback_path("/api/hooks/linear")
    assert is_callback_path("/api/im/abc123/inbound")
    assert not is_callback_path("/api/hooks/unknown")
    assert not is_callback_path("/api/projects")
