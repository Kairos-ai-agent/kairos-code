"""Config routes (api/routes/config.py, prefix /api/config).

Coverage plan:

* ``GET /settings`` masking + ``POST /settings`` round-trip (incl. the
  masked-value-must-not-overwrite and custom-model-key-preservation
  rules that exist because GET never returns a plaintext key).
* ``GET /models`` / ``/models/tiers`` / ``/providers`` shape,
  ``POST /models/assign`` role gating, ``GET /models/deepseek``
  no-key default.
* SSRF policy (the shared ``_validate_config_target`` verdict):
  private / link-local targets are refused by ``/models/custom/fetch``,
  ``/test-provider`` and ``/test_connection`` alike.
* ``GET/POST /loop`` round-trip, unknown-specialist filtering,
  ``best_of_n`` clamping, and the ``LOOP_*`` env aliases.
* ``/test_connection`` probe error formatting (``_extract_error_message``
  / ``_format_probe_error``).

Isolation: the settings file is pointed at a tmp file for every test
(``api.routes.config.SETTINGS_FILE`` + ``KAIROS_DATA_DIR`` for the
live ``settings_path()`` used by the model router, + ``settings.data_dir``
for the ``/loop`` file). Nothing here touches the real
``data/settings.json``. The out-of-process probes
(``_config_safe_fetch`` / ``_probe_post_*``) are mocked — a test that
hits a real provider endpoint would be network-flaky by construction.
No lifespan is needed: these routes only touch the settings file and
the model router.
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

import api.routes.config as config_routes
from api.app import app
from kairos.config.settings import LoopGateConfig, settings

PREFIX = "/api/config"


@pytest.fixture(autouse=True)
def _no_token(monkeypatch):
    monkeypatch.delenv("KAIROS_API_TOKEN", raising=False)


@pytest.fixture()
def client():
    return TestClient(app)


@pytest.fixture()
def _isolated_settings(monkeypatch, tmp_path):
    """Point every settings.json read/write in this module at tmp."""
    target = tmp_path / "settings.json"
    target.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(config_routes, "SETTINGS_FILE", target)
    monkeypatch.setenv("KAIROS_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    return target


def _seed_settings_file(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


# ---------------------------------------------------------------------------
# GET /settings masking + POST /settings round-trip
# ---------------------------------------------------------------------------


def test_get_settings_masks_api_keys(client, _isolated_settings):
    _seed_settings_file(_isolated_settings, {
        "api_keys": {
            "openai": "sk-1234567890abcdef",
            "short": "abc",
            "empty": "",
        },
        "custom_models": [
            {"name": "m1", "model": "x", "api_key": "secret-key-123"},
            {"name": "m2", "model": "y"},
        ],
    })
    r = client.get(f"{PREFIX}/settings")
    assert r.status_code == 200
    body = r.json()
    assert body["api_keys"] == {
        "openai": "sk-1****cdef",  # first 4 + **** + last 4
        "short": "****",           # short values collapse to ****
        "empty": "",
    }
    # Plaintext keys never leave the API; only the api_key_set flag does.
    assert body["custom_models"] == [
        {"name": "m1", "model": "x", "api_key_set": True},
        {"name": "m2", "model": "y"},
    ]
    assert "secret-key-123" not in r.text


def test_post_settings_round_trip(client, _isolated_settings):
    r = client.post(f"{PREFIX}/settings", json={
        "api_keys": {"openai": "sk-newkey-12345678"},
        "custom_models": [
            {"name": "local-1", "api_key": "ck-abcdef", "model": "llama"},
        ],
    })
    assert r.status_code == 200
    assert r.json()["status"] == "ok"

    r = client.get(f"{PREFIX}/settings")
    assert r.json()["api_keys"]["openai"] == "sk-n****5678"
    assert r.json()["custom_models"][0]["api_key_set"] is True

    # Re-posting the masked value must NOT overwrite the stored key:
    # the frontend round-trips the masked form.
    r = client.post(f"{PREFIX}/settings", json={
        "api_keys": {"openai": "sk-n****5678"},
    })
    assert r.status_code == 200
    assert client.get(f"{PREFIX}/settings").json()[
        "api_keys"]["openai"] == "sk-n****5678"


def test_post_settings_custom_models_merge_preserves_key(
        client, _isolated_settings):
    client.post(f"{PREFIX}/settings", json={
        "custom_models": [
            {"name": "local-1", "api_key": "ck-abcdef", "model": "llama"},
        ],
    })
    # Update the same model without a key: the saved key survives.
    client.post(f"{PREFIX}/settings", json={
        "custom_models": [
            {"name": "local-1", "model": "llama2"},
        ],
    })
    models = client.get(f"{PREFIX}/settings").json()["custom_models"]
    assert models[0]["model"] == "llama2"
    assert models[0]["api_key_set"] is True
    stored = json.loads(_isolated_settings.read_text(encoding="utf-8"))
    assert stored["custom_models"][0]["api_key"] == "ck-abcdef"


def test_post_settings_invalid_values_are_422(client, _isolated_settings):
    assert client.post(f"{PREFIX}/settings",
                       json={"api_keys": "not-a-dict"}).status_code == 422
    assert client.post(f"{PREFIX}/settings",
                       json={"custom_models": {"x": 1}}).status_code == 422


# ---------------------------------------------------------------------------
# Models / providers / assign / deepseek
# ---------------------------------------------------------------------------


def test_models_tiers_providers_shape(client, _isolated_settings):
    r = client.get(f"{PREFIX}/models")
    assert r.status_code == 200
    assert isinstance(r.json()["models"], list)
    assert isinstance(r.json()["role_mappings"], dict)
    assert isinstance(r.json()["tier_mappings"], dict)

    r = client.get(f"{PREFIX}/models/tiers")
    assert r.status_code == 200
    assert isinstance(r.json()["tiers"], dict)
    assert isinstance(r.json()["models"], list)

    r = client.get(f"{PREFIX}/providers")
    assert r.status_code == 200
    assert isinstance(r.json()["providers"], list)
    assert len(r.json()["providers"]) > 0


def test_assign_model_valid_and_invalid_role(client, _isolated_settings):
    from api.deps import model_router

    before = dict(model_router.list_role_mappings())
    try:
        r = client.post(f"{PREFIX}/models/assign", json={
            "role": "coder", "model_name": "gpt-4o",
        })
        assert r.status_code == 200
        assert r.json() == {"status": "ok", "role": "coder",
                            "model": "gpt-4o"}
        assert client.get(f"{PREFIX}/models").json()[
            "role_mappings"]["coder"] == "gpt-4o"
        # Only coder / reviewer exist; a stale legacy role is a 400.
        r = client.post(f"{PREFIX}/models/assign", json={
            "role": "planner", "model_name": "gpt-4o",
        })
        assert r.status_code == 400
    finally:
        model_router._role_mapping.clear()
        model_router._role_mapping.update(before)
        model_router._save_role_mappings()


def test_deepseek_models_default_without_key(client, _isolated_settings):
    r = client.get(f"{PREFIX}/models/deepseek")
    assert r.status_code == 200
    ids = [m["id"] for m in r.json()["models"]]
    assert ids == ["deepseek-chat", "deepseek-reasoner"]


# ---------------------------------------------------------------------------
# SSRF: /models/custom/fetch + /test-provider (mocked fetch / provider)
# ---------------------------------------------------------------------------


def test_custom_fetch_rejects_private_targets(client, _isolated_settings):
    for base_url in ("http://192.168.1.10:11434",
                     "http://10.0.0.5:8080",
                     "http://169.254.169.254/latest/meta-data/"):
        r = client.post(f"{PREFIX}/models/custom/fetch", json={
            "base_url": base_url, "api_key": "", "protocol": "openai",
        })
        assert r.status_code == 400, base_url


def test_custom_fetch_loopback_with_mocked_fetch(monkeypatch, client,
                                                 _isolated_settings):
    seen = {}

    def _fake_fetch(url, headers, *, timeout=10.0):
        seen["url"] = url
        body = json.dumps({"data": [{"id": "b-model"}, {"id": "a-model"}]})
        return 200, {}, body.encode("utf-8")

    monkeypatch.setattr(config_routes, "_config_safe_fetch", _fake_fetch)
    r = client.post(f"{PREFIX}/models/custom/fetch", json={
        "base_url": "http://127.0.0.1:1234", "api_key": "sk-x",
        "protocol": "openai",
    })
    assert r.status_code == 200
    body = r.json()
    assert seen["url"] == "http://127.0.0.1:1234/models"
    assert body["count"] == 2
    assert [m["id"] for m in body["models"]] == ["a-model", "b-model"]


def test_custom_fetch_anthropic_with_mocked_fetch(monkeypatch, client,
                                                  _isolated_settings):
    def _fake_fetch(url, headers, *, timeout=10.0):
        body = json.dumps({"data": [
            {"id": "claude-x", "display_name": "Claude X"},
        ]})
        return 200, {}, body.encode("utf-8")

    monkeypatch.setattr(config_routes, "_config_safe_fetch", _fake_fetch)
    r = client.post(f"{PREFIX}/models/custom/fetch", json={
        "base_url": "http://127.0.0.1:1234", "api_key": "sk-x",
        "protocol": "anthropic",
    })
    assert r.status_code == 200
    assert r.json()["models"] == [{"id": "claude-x", "name": "Claude X"}]


def test_test_provider_rejects_unknown_and_unsafe(client,
                                                  _isolated_settings):
    r = client.post(f"{PREFIX}/test-provider", json={"provider": "nope"})
    assert r.json() == {"success": False,
                        "message": "Unknown provider: nope"}

    r = client.post(f"{PREFIX}/test-provider", json={
        "provider": "custom", "base_url": "", "model": "m",
    })
    assert r.json()["success"] is False
    assert "Base URL is required" in r.json()["message"]

    # SSRF verdict shared with /models/custom/fetch: a LAN target is
    # refused before any provider is constructed.
    r = client.post(f"{PREFIX}/test-provider", json={
        "provider": "custom", "base_url": "http://192.168.1.5:8080",
        "model": "m", "api_key": "sk-x",
    })
    assert r.json()["success"] is False

    # Anthropic without a key fails before any network is attempted.
    r = client.post(f"{PREFIX}/test-provider", json={
        "provider": "custom", "base_url": "http://127.0.0.1:1234",
        "model": "m", "protocol": "anthropic", "api_key": "",
    })
    assert r.json()["success"] is False
    assert "API Key is required" in r.json()["message"]


def test_test_provider_custom_loopback_with_mocked_provider(
        monkeypatch, client, _isolated_settings):
    class _FakeProvider:
        async def complete(self, messages):
            return SimpleNamespace(content="hi there, ok")

        async def close(self):
            pass

    monkeypatch.setattr(config_routes, "create_provider",
                        lambda cfg: _FakeProvider())
    r = client.post(f"{PREFIX}/test-provider", json={
        "provider": "custom", "base_url": "http://127.0.0.1:1234",
        "model": "m", "api_key": "sk-x", "protocol": "openai",
    })
    assert r.json() == {"success": True, "message": "OK: hi there, ok"}


# ---------------------------------------------------------------------------
# /loop: GET defaults, POST round-trip, LOOP_* aliases
# ---------------------------------------------------------------------------


def test_loop_get_defaults_and_post_round_trip(client, _isolated_settings):
    r = client.get(f"{PREFIX}/loop")
    assert r.status_code == 200
    assert r.json()["specialists"] == []
    assert r.json()["best_of_n"] == 1

    r = client.post(f"{PREFIX}/loop", json={
        "specialists": ["security_reviewer", "test_reviewer"],
        "best_of_n": 3,
    })
    assert r.status_code == 200
    assert r.json()["loop_config"] == {
        "specialists": ["security_reviewer", "test_reviewer"],
        "best_of_n": 3,
    }
    assert client.get(f"{PREFIX}/loop").json()["best_of_n"] == 3

    # Unknown specialist names are silently dropped on read.
    client.post(f"{PREFIX}/loop", json={
        "specialists": ["bogus_role"], "best_of_n": 2,
    })
    assert client.get(f"{PREFIX}/loop").json()["specialists"] == []

    # best_of_n is clamped to 1..5 on read.
    client.post(f"{PREFIX}/loop", json={
        "specialists": [], "best_of_n": 99,
    })
    assert client.get(f"{PREFIX}/loop").json()["best_of_n"] == 5
    client.post(f"{PREFIX}/loop", json={
        "specialists": [], "best_of_n": 0,
    })
    assert client.get(f"{PREFIX}/loop").json()["best_of_n"] == 1


def test_loop_gate_env_aliases(monkeypatch):
    monkeypatch.setenv("LOOP_APPROVE_THRESHOLD", "42")
    monkeypatch.setenv("LOOP_SAFETY_CAP", "7")
    monkeypatch.setenv("LOOP_NO_PROGRESS_LIMIT", "2")
    cfg = LoopGateConfig()
    assert cfg.approve_score_threshold == 42
    assert cfg.safety_cap == 7
    assert cfg.no_progress_limit == 2
    # Defaults survive when the aliases are unset.
    monkeypatch.delenv("LOOP_APPROVE_THRESHOLD")
    monkeypatch.delenv("LOOP_SAFETY_CAP")
    monkeypatch.delenv("LOOP_NO_PROGRESS_LIMIT")
    cfg = LoopGateConfig()
    assert cfg.approve_score_threshold == 75
    assert cfg.safety_cap == 50
    assert cfg.no_progress_limit == 5


# ---------------------------------------------------------------------------
# /test_connection: validation, SSRF, mocked probe + error formatting
# ---------------------------------------------------------------------------


def test_test_connection_validation_errors(client, _isolated_settings):
    # Neither endpoint_url nor base_url.
    r = client.post(f"{PREFIX}/test_connection", json={
        "provider": "openai", "api_key": "sk-x",
    })
    assert r.status_code == 400
    # Missing api_key.
    r = client.post(f"{PREFIX}/test_connection", json={
        "provider": "openai",
        "endpoint_url": "http://127.0.0.1:1234/v1/chat/completions",
        "api_key": "",
    })
    assert r.status_code == 400
    # Unknown provider.
    r = client.post(f"{PREFIX}/test_connection", json={
        "provider": "gemini",
        "endpoint_url": "http://127.0.0.1:1234/v1/chat/completions",
        "api_key": "sk-x",
    })
    assert r.status_code == 400


def test_test_connection_ssrf_returns_connection_failed(
        client, _isolated_settings):
    # Cloud-metadata address: refused before any request, reported in
    # the legacy connection-failure shape (not a 400).
    r = client.post(f"{PREFIX}/test_connection", json={
        "provider": "openai",
        "endpoint_url": "http://169.254.169.254/latest/meta-data/",
        "api_key": "sk-x",
    })
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is False
    assert body["status"] == 0
    assert body["detail"].startswith("connection failed:")


def test_test_connection_mocked_probe_and_error_formatting(
        monkeypatch, client, _isolated_settings):
    monkeypatch.setattr(
        config_routes, "_probe_post_openai_chat",
        lambda *a, **kw: {"ok": True, "status": 200,
                          "detail": "POST http://127.0.0.1:1234/v1/chat/completions -> 200"})
    r = client.post(f"{PREFIX}/test_connection", json={
        "provider": "openai",
        "endpoint_url": "http://127.0.0.1:1234/v1/chat/completions",
        "api_key": "sk-x", "model": "m",
    })
    assert r.json() == {"ok": True, "status": 200,
                        "detail": "POST http://127.0.0.1:1234/v1/chat/completions -> 200"}

    monkeypatch.setattr(
        config_routes, "_probe_post_openai_chat",
        lambda *a, **kw: {"ok": False, "status": 401,
                          "detail": "HTTP 401: Invalid API key"})
    r = client.post(f"{PREFIX}/test_connection", json={
        "provider": "openai",
        "endpoint_url": "http://127.0.0.1:1234/v1/chat/completions",
        "api_key": "sk-x", "model": "m",
    })
    assert r.json()["ok"] is False
    assert r.json()["status"] == 401

    # The formatter itself: prefer the parsed message over the raw body.
    assert config_routes._extract_error_message(
        '{"error": {"message": "Invalid API key"}}') == "Invalid API key"
    assert config_routes._extract_error_message(
        '{"error": "boom"}') == "boom"
    assert config_routes._extract_error_message(
        '{"message": "m"}') == "m"
    assert config_routes._extract_error_message("not json") == ""
    assert config_routes._extract_error_message("") == ""
    assert config_routes._format_probe_error(
        404, '{"error": {"message": "Invalid API key"}}',
        "fallback") == "HTTP 404: Invalid API key"
    assert config_routes._format_probe_error(
        404, "", "fallback") == "HTTP 404: fallback"
    long_body = "x" * 600
    formatted = config_routes._format_probe_error(500, long_body, "fallback")
    assert formatted.startswith("HTTP 500: ")
    assert formatted.endswith("…")
    assert len(formatted) < len("HTTP 500: ") + 600
