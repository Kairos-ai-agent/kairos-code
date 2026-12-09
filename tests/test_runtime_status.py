"""D-5 / D-6 — ``GET /api/update/status`` is a runtime fingerprint.

It started life as "what kind of install is this / can it self-update". The UI
now also reads the *server's* stall thresholds and a build id from it, so those
numbers stop being hardcoded in three different places. These tests pin the
additive contract:

  * every original key survives (an older client must not break);
  * ``stream_stall_s`` / ``silence_guard_s`` agree with the real watchdog;
  * the build fingerprint is present, honest, and never runs a git subprocess.

The endpoint is mounted at ``/api/update`` (see api/app.py), so the path under
test is ``/api/update/status``.
"""

from pathlib import Path

import pytest
from fastapi.testclient import TestClient


@pytest.fixture
def client():
    from api.app import app
    return TestClient(app)


def _status(client) -> dict:
    r = client.get("/api/update/status")
    assert r.status_code == 200
    return r.json()


# The original fields (see tests/test_update_api.py) must all still be there.
_ORIGINAL_KEYS = (
    "version", "installKind", "canSelfUpdate", "reason", "enabled", "platform",
)
_NEW_KEYS = (
    "stream_stall_s", "silence_guard_s", "build_id", "frontend_entry",
    "build_time",
)


def test_original_status_fields_are_preserved(client):
    body = _status(client)
    for key in _ORIGINAL_KEYS:
        assert key in body, f"original key {key!r} was dropped"
    assert body["version"]


def test_status_exposes_all_runtime_fingerprint_keys(client):
    body = _status(client)
    for key in _NEW_KEYS:
        assert key in body, f"missing runtime key {key!r}"


def test_stall_thresholds_match_the_real_watchdog(client):
    from kairos.chat_tasks import model_silence_guard_s
    from kairos.llm.retry_policy import resolve_stream_stall

    body = _status(client)
    # Same expression the endpoint uses, and the same expression the task
    # watchdog uses (float(base or 120) + 30). They must not drift apart.
    stall = float(resolve_stream_stall(None) or 120.0)
    assert isinstance(body["stream_stall_s"], (int, float))
    assert body["stream_stall_s"] == stall
    assert body["silence_guard_s"] == stall + 30.0
    assert body["silence_guard_s"] == model_silence_guard_s()


def test_build_fingerprint_is_honest(client, monkeypatch):
    # Keep this test about the derived id, not an operator's explicit override.
    monkeypatch.delenv("KAIROS_BUILD_ID", raising=False)
    body = _status(client)
    assert isinstance(body["build_id"], str) and body["build_id"]
    assert isinstance(body["frontend_entry"], str)
    assert isinstance(body["build_time"], str)
    # build_id is version + short sha when KAIROS_BUILD_ID is absent.
    assert body["build_id"].startswith(body["version"])

    assets = Path(__file__).resolve().parents[1] / "web" / "dist" / "assets"
    built = sorted(assets.glob("index-*.js")) if assets.is_dir() else []
    if built:
        assert body["frontend_entry"] in {p.name for p in built}
        assert body["frontend_entry"].startswith("index-")
        assert body["frontend_entry"].endswith(".js")
        assert body["build_time"]  # an mtime ISO string we could read
    else:
        # A source checkout that was never built: empty strings, not a guess.
        assert body["frontend_entry"] == ""
        assert body["build_time"] == ""


def test_build_id_honours_environment_override(client, monkeypatch):
    monkeypatch.setenv("KAIROS_BUILD_ID", "ci-2026-11-10-abc1234")
    body = _status(client)
    assert body["build_id"] == "ci-2026-11-10-abc1234"


def test_fingerprint_is_stable_across_calls(client):
    """No hidden state / git subprocess per request: two reads agree."""
    first = _status(client)
    second = _status(client)
    for key in _NEW_KEYS:
        assert first[key] == second[key], f"{key!r} changed between calls"
