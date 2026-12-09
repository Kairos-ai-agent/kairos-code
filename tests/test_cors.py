"""CORS wiring (api/app.py L802-814 + kairos/config/settings.py L158-164).

The middleware is built once at import time from
``settings.cors_origins`` (``KAIROS_CORS_ORIGINS``, comma-separated,
default ``http://localhost:3000,http://127.0.0.1:3000``), with
``allow_credentials=True`` — so the origin list must never contain
``"*"`` (browsers reject credentials + wildcard together).

Two layers are tested here:

* the live ``app``: preflight / simple-request behaviour for the
  default origins and for an unknown origin;
* the env-var wiring: a fresh ``Settings`` built after setting
  ``KAIROS_CORS_ORIGINS`` must parse to the new list, and a fresh
  app built with the *same wiring expression* as ``api/app.py``
  must honour it. The live app cannot show this — its middleware
  was baked at import — so the fresh-app test is the honest way to
  prove the variable actually flows into the middleware options.

No lifespan is needed: CORS runs before any route, so these tests
use a bare TestClient (no ``with`` block).
"""

from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.testclient import TestClient

from api.app import app
from kairos.config.settings import Settings

DEFAULT_ORIGINS = ["http://localhost:3000", "http://127.0.0.1:3000"]


@pytest.fixture(autouse=True)
def _no_token(monkeypatch):
    monkeypatch.delenv("KAIROS_API_TOKEN", raising=False)


@pytest.fixture()
def client():
    return TestClient(app)


def _preflight(client, origin, path="/api/health"):
    return client.options(
        path,
        headers={
            "Origin": origin,
            "Access-Control-Request-Method": "GET",
            "Access-Control-Request-Headers": "authorization",
        },
    )


def test_default_origin_preflight_returns_allow_origin(client):
    r = _preflight(client, "http://localhost:3000")
    assert r.status_code == 200
    assert r.headers["access-control-allow-origin"] == "http://localhost:3000"


def test_second_default_origin_preflight_returns_allow_origin(client):
    r = _preflight(client, "http://127.0.0.1:3000")
    assert r.status_code == 200
    assert r.headers["access-control-allow-origin"] == "http://127.0.0.1:3000"


def test_simple_request_from_allowed_origin_gets_allow_origin(client):
    r = client.get("/api/health", headers={"Origin": "http://localhost:3000"})
    assert r.status_code == 200
    assert r.headers["access-control-allow-origin"] == "http://localhost:3000"


def test_unknown_origin_gets_no_allow_origin(client):
    r = _preflight(client, "https://evil.example")
    assert "access-control-allow-origin" not in r.headers
    r = client.get("/api/health", headers={"Origin": "https://evil.example"})
    assert r.status_code == 200
    assert "access-control-allow-origin" not in r.headers


def test_allow_credentials_and_no_wildcard(client):
    """Credentials on + wildcard would be rejected by browsers, so
    the live middleware must carry allow_credentials=True and a
    concrete origin list with no '*' in it."""
    r = _preflight(client, "http://localhost:3000")
    assert r.headers["access-control-allow-credentials"] == "true"

    cors = [m for m in app.user_middleware if m.cls is CORSMiddleware]
    assert len(cors) == 1
    opts = cors[0].kwargs
    assert opts["allow_credentials"] is True
    assert "*" not in opts["allow_origins"]
    assert sorted(opts["allow_origins"]) == sorted(DEFAULT_ORIGINS)


def test_cors_origins_setting_default_and_custom(monkeypatch):
    monkeypatch.delenv("KAIROS_CORS_ORIGINS", raising=False)
    assert Settings().cors_origins == ",".join(DEFAULT_ORIGINS)
    monkeypatch.setenv(
        "KAIROS_CORS_ORIGINS",
        "https://app.example.com, http://localhost:4000 ")
    parsed = [o.strip() for o in Settings().cors_origins.split(",")
              if o.strip()]
    assert parsed == ["https://app.example.com", "http://localhost:4000"]


def test_custom_cors_origins_take_effect_in_a_fresh_app(monkeypatch):
    """Same wiring expression as api/app.py, rebuilt after the env
    var changes: the custom origin is honoured and the old default
    origin stops being one."""
    monkeypatch.setenv("KAIROS_CORS_ORIGINS", "https://app.example.com")
    settings = Settings()
    fresh = FastAPI()
    fresh.add_middleware(
        CORSMiddleware,
        allow_origins=[o.strip() for o in settings.cors_origins.split(",")
                       if o.strip()],
        allow_credentials=True,
        allow_methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"],
        allow_headers=["Content-Type", "Authorization", "X-Requested-With"],
    )

    @fresh.get("/ping")
    async def _ping():
        return {"ok": True}

    c = TestClient(fresh)
    r = c.options("/ping", headers={
        "Origin": "https://app.example.com",
        "Access-Control-Request-Method": "GET",
    })
    assert r.headers["access-control-allow-origin"] == "https://app.example.com"
    r = c.options("/ping", headers={
        "Origin": "http://localhost:3000",
        "Access-Control-Request-Method": "GET",
    })
    assert "access-control-allow-origin" not in r.headers
