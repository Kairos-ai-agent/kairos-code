"""Optional API authentication (HTTP + WebSocket).

Kairos is a local-first tool. Three layers keep it safe:

1. **Loopback bind (default).** ``KAIROS_HOST`` defaults to ``127.0.0.1``.
   Binding a non-loopback interface without ``KAIROS_API_TOKEN`` is now a
   *startup error* (see :func:`enforce_bind_auth`), not a log warning.

2. **Shared API token (opt-in).** When ``KAIROS_API_TOKEN`` is set, every
   path except health and the signature-verified inbound callbacks requires
   it, presented as ``Authorization: Bearer <token>`` or ``X-API-Token``.
   Query-string tokens are accepted **only on WebSocket handshakes** (the
   browser WS API cannot set headers) and never on HTTP, where the URL
   would leak into logs / Referer / history.

3. **Management-surface guard.** Even in the token-less loopback mode,
   sensitive endpoints (settings, diagnostics, channel admin, hook
   registration, ... ) refuse non-loopback clients. This keeps the default
   local workflow intact while making an accidentally exposed instance
   unusable for admin operations.

Implementation note: this is a *pure ASGI* middleware (not
``starlette.middleware.base.BaseHTTPMiddleware``). ``BaseHTTPMiddleware``
only dispatches ``scope["type"] == "http"`` and passes WebSocket upgrade
requests straight through, so token checks on ``/ws`` would never run.
"""

from __future__ import annotations

import hmac
import ipaddress
import logging
import os
import re
from urllib.parse import parse_qs

from fastapi import HTTPException, Request
from starlette.responses import JSONResponse

log = logging.getLogger(__name__)

# Only the liveness probe is public. /docs, /redoc and /openapi.json used to
# sit here — that leaked the full API surface (and every schema) even when a
# token was configured.
_NO_AUTH_PATHS = frozenset({"/api/health"})

# Inbound webhook paths are authenticated by their *own* signature scheme
# (WeCom AES + signature, Feishu HMAC, GitHub / Linear HMAC, IM account
# HMAC). They cannot carry a Bearer token, so they are exempt from the
# shared-token check only when a token is actually configured. Their
# signature checks are fail-closed; see api/routes/wecom.py,
# api/routes/feishu.py, api/routes/hooks.py, kairos/im_accounts.py.
_CALLBACK_PATHS = frozenset({
    "/api/wecom/webhook",
    "/api/wecom/verify",
    "/api/feishu/webhook",
    "/api/hooks/github",
    "/api/hooks/linear",
})
_CALLBACK_RE = re.compile(r"^/api/im/[^/]+/inbound$")

# Management / introspection surface. Requests to these prefixes must either
# carry a valid token or originate from loopback. Used both by the middleware
# and by the ``require_admin_write`` dependency (defence in depth).
# Anything that reads/writes settings, the filesystem, or per-project state
# belongs here: with ``KAIROS_ALLOW_INSECURE_BIND=1`` on a non-loopback bind
# the "exposed instance can't be admin'd" promise only holds if the list is
# complete — an endpoint that forgot the list is remotely writable.
_SENSITIVE_PREFIXES = (
    "/api/sentinel",
    "/api/weixin",
    "/api/feishu/config",
    "/api/wecom/config",
    "/api/diagnostics",
    "/api/dashboard",
    "/api/messages",
    "/api/projects/settings",
    "/api/projects/cost",
    "/api/im/pairings",
    "/api/im/accounts",
    "/api/im/bindings",
    "/api/hooks",
    "/api/browser",
    "/api/update",
    "/api/config",
    "/api/workbench",
    "/api/fs",
    "/api/agents-md",
    "/api/borrowed/a2a",
    # Remote-agent traffic and trajectory exports carry credentials / full
    # conversation text; every other /api/borrowed route stays reachable for
    # signed-in UIs but is still token-gated when a token is configured.
    "/api/borrowed",
    "/metrics",
)
_SENSITIVE_HOOK_RE = re.compile(r"^/api/borrowed/[^/]+/hooks(?:/|$)")

_LOOPBACK_LITERALS = frozenset({
    "127.0.0.1", "localhost", "::1", "testclient", "::ffff:127.0.0.1",
})


def token_configured() -> bool:
    return bool(os.environ.get("KAIROS_API_TOKEN", "").strip())


def _expected_token() -> str:
    return os.environ.get("KAIROS_API_TOKEN", "").strip()


def _find_header(headers, name: bytes) -> bytes | None:
    """Case-insensitive lookup of a bytes header in a scope['headers'] list."""
    name = name.lower()
    for k, v in headers or []:
        if k.lower() == name:
            return v
    return None


def _extract_token(scope, *, allow_query: bool = False) -> str | None:
    """Pull the token out of an ASGI scope (headers, optionally ``?token=``)."""
    headers = scope.get("headers") or []
    auth = _find_header(headers, b"authorization")
    if auth and auth.lower().startswith(b"bearer "):
        return auth[7:].strip().decode("utf-8", "replace")
    x = _find_header(headers, b"x-api-token")
    if x:
        return x.decode("utf-8", "replace")
    if allow_query:
        qs = scope.get("query_string", b"")
        if qs:
            parsed = parse_qs(qs.decode("utf-8", "replace"))
            tok = parsed.get("token")
            if tok:
                return tok[0]
    return None


def _client_host(scope) -> str:
    client = scope.get("client")
    if isinstance(client, (tuple, list)) and client:
        return str(client[0])
    return ""


def is_loopback_host(host: str) -> bool:
    """True for loopback addresses and the Starlette TestClient sentinel.

    Fail-closed: an empty / unknown host is NOT loopback. It used to return
    True for ``""``, so a scope without a ``client`` tuple (some proxies,
    some test harnesses) walked straight past the token-less management
    guard.
    """
    if host in _LOOPBACK_LITERALS:
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except (ValueError, TypeError):
        return False


def is_sensitive_path(path: str) -> bool:
    return (path.startswith(_SENSITIVE_PREFIXES)
            or bool(_SENSITIVE_HOOK_RE.match(path)))


def is_callback_path(path: str) -> bool:
    return path in _CALLBACK_PATHS or bool(_CALLBACK_RE.match(path))


def token_matches(scope, *, allow_query: bool = False) -> bool:
    presented = _extract_token(scope, allow_query=allow_query)
    # Constant-time comparison; never short-circuit on a missing token.
    return hmac.compare_digest(presented or "", _expected_token()) and bool(
        _expected_token()
    )


def enforce_bind_auth(host: str | None = None) -> None:
    """Refuse to *serve* on a non-loopback interface without a token.

    Called from the FastAPI lifespan (i.e. when a server really starts), not
    at import time, so test collection and offline tooling are unaffected.
    ``KAIROS_ALLOW_INSECURE_BIND=1`` is an explicit escape hatch for air-gapped
    lab use; it is off by default.
    """
    if host is None:
        from kairos.config.settings import settings
        host = settings.host
    if token_configured() or is_loopback_host(host):
        return
    if os.environ.get("KAIROS_ALLOW_INSECURE_BIND", "").strip() == "1":
        log.error(
            "KAIROS_ALLOW_INSECURE_BIND=1: serving on %s with NO API token. "
            "Every /api route is unauthenticated.", host,
        )
        return
    raise RuntimeError(
        f"KAIROS_HOST={host} is non-loopback but KAIROS_API_TOKEN is not set. "
        "Refusing to start an unauthenticated network-exposed API. Set "
        "KAIROS_API_TOKEN (inbound webhooks verify their own signatures and "
        "remain reachable), or bind 127.0.0.1."
    )


class AuthMiddleware:
    """Pure ASGI middleware gating HTTP and WebSocket requests."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        path = scope.get("path", "")
        configured = token_configured()

        if path in _NO_AUTH_PATHS:
            return await self.app(scope, receive, send)

        if not configured:
            # Token-less mode is only legal on loopback (enforced at startup).
            # Belt-and-braces: never let a remote client touch the management
            # surface even if startup enforcement was bypassed.
            if is_sensitive_path(path) and not is_loopback_host(_client_host(scope)):
                return await self._deny(scope, receive, send, 403,
                                        "Management endpoints are loopback-only")
            return await self.app(scope, receive, send)

        if is_callback_path(path):
            return await self.app(scope, receive, send)
        if path in _NO_AUTH_PATHS:
            return await self.app(scope, receive, send)

        if scope["type"] == "websocket":
            if not token_matches(scope, allow_query=True):
                # Reject the upgrade before it is accepted.
                await send({"type": "websocket.close", "code": 1008})
                return
            return await self.app(scope, receive, send)

        # HTTP scope.
        if scope.get("method") == "OPTIONS":
            return await self.app(scope, receive, send)
        if not token_matches(scope, allow_query=False):
            return await self._deny(scope, receive, send, 401,
                                    "Missing or invalid API token")
        return await self.app(scope, receive, send)

    @staticmethod
    async def _deny(scope, receive, send, status: int, detail: str):
        if scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 1008})
            return
        response = JSONResponse(status_code=status, content={"detail": detail})
        return await response(scope, receive, send)


def require_admin_write(request: Request) -> None:
    """FastAPI dependency for state-changing management endpoints.

    When a token is configured the middleware has already authenticated the
    request. In token-less mode, only a loopback peer may write. This is
    deliberately a *separate* check so a route accidentally registered on a
    public sub-app is still protected.
    """
    if token_configured():
        return
    host = request.client.host if request.client else ""
    if not is_loopback_host(host):
        raise HTTPException(403, "Admin writes are loopback-only without an API token")


def require_confirmed_write(request: Request) -> None:
    """Second gate for security-sensitive writes (policy rules, secrets).

    With a token configured the ASGI middleware has already authenticated the
    caller. In token-less loopback mode a browser write must be same-origin
    (blocks cross-site form POSTs and DNS-rebinding pages) and a non-browser
    client must be a loopback peer.
    """
    if token_configured():
        return
    origin = request.headers.get("origin")
    if origin:
        from urllib.parse import urlparse
        parsed = urlparse(origin)
        host = request.headers.get("host", "")
        hostname = (parsed.hostname or "").lower()
        local_host = host.split(":", 1)[0].lower()
        same = parsed.netloc == host or (
            hostname in ("localhost", "127.0.0.1", "::1")
            and local_host in ("localhost", "127.0.0.1", "::1")
        )
        if not same:
            raise HTTPException(403, "cross-origin admin write rejected")
        return
    client = request.client.host if request.client else ""
    if not is_loopback_host(client):
        raise HTTPException(403, "admin writes are loopback-only")


# Backwards-compatible name for read-only management endpoints too.
require_admin = require_admin_write


_SECRET_PATTERNS = (
    re.compile(r"(?i)\b(?:bearer|token|api[_-]?key|secret|password)\s*[:=]\s*\S+"),
    re.compile(r"\bsk-[A-Za-z0-9_\-]{8,}\b"),
    re.compile(r"\b(?:ghp|gho|github_pat)_[A-Za-z0-9_]{12,}\b"),
    re.compile(r"https?://[^\s'\"<>]+"),
)
_PATH_PATTERN = re.compile(r"[A-Za-z]:[\\/][^\s'\"<>]{2,}")


def redact_sensitive_text(
    text: str, *, replacement: str = "[redacted]", redact_paths: bool = True
) -> str:
    """Strip credentials, URLs and local paths out of error/log strings.

    Used by the global exception handler and by routes that echo upstream
    errors. This is intentionally conservative: over-redacting an error
    message is cheaper than leaking an API key into a browser toast.
    """
    if not text:
        return ""
    out = str(text)
    for pattern in _SECRET_PATTERNS:
        out = pattern.sub(replacement, out)
    if redact_paths:
        out = _PATH_PATTERN.sub(replacement, out)
    return out


def install_auth(app) -> None:
    """Add the token-auth middleware to a FastAPI app.

    Idempotent: adding twice from tests is harmless.
    """
    app.add_middleware(AuthMiddleware)
