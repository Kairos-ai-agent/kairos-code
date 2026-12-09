"""P2 borrowed features (api/routes/p2_features.py, prefix /api/borrowed).

The router has 44 routes; this module covers the stateful writes first
(goal / autonomous / approval / harness + rollback) and then the
read-only queries, exactly in that priority order.

The two agent-list handlers answer different questions: ``list_a2a_agents``
returns the registered-agents dict at ``GET /a2a/agents``; ``a2a_list_agents``
returns agent ids seen on the message bus at ``GET /a2a/agents/active``.
They used to share the same path, which shadowed the bus-derived one;
``test_a2a_agents_list_paths_are_distinct`` pins that both stay registered
under distinct paths, and the register/list test asserts the live shape
of the registry one (a list of dicts).

Isolation notes:

* goal / autonomous / events / async / a2a-send go through the
  process-local ``LongRunningRegistry`` / message bus, so every test
  uses a fresh ``uuid`` project/agent id.
* approval / verify need a project, so they run against a fake
  orchestrator (``api.routes.projects._orch`` patched for the test).
  The fake is restored by ``monkeypatch`` afterwards.
* harness writes under ``<work_dir>/.kairos/harness``, so
  ``_project_work_dir`` is patched to a tmp dir — without that, an
  unknown project id would resolve to ``Path.cwd()`` (the repo root).
* No lifespan is needed: the registry is created lazily and the bus
  is in-memory. Tests use a bare TestClient.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

import api.routes.p2_features as p2
from api.app import app
from kairos.sentinel import get_sentinel

PREFIX = "/api/borrowed"


@pytest.fixture(autouse=True)
def _no_token(monkeypatch):
    monkeypatch.delenv("KAIROS_API_TOKEN", raising=False)


@pytest.fixture()
def client():
    return TestClient(app)


@pytest.fixture()
def _restore_sentinel_mode():
    before = get_sentinel().mode
    yield
    try:
        get_sentinel().set_mode(before.value)
    except Exception:
        pass


def _pid():
    return "p2-test-" + uuid.uuid4().hex[:8]


class _FakeOrchestrator:
    def __init__(self, projects):
        self._projects = projects
        self.message_bus = None

    def get_project(self, project_id):
        return self._projects.get(project_id)


@pytest.fixture()
def _fake_orch(monkeypatch):
    """Patch api.routes.projects._orch to serve canned projects."""
    projects = {}

    def _install():
        import api.routes.projects as projects_routes
        monkeypatch.setattr(projects_routes, "_orch",
                            lambda: _FakeOrchestrator(projects))
        return projects

    return _install()


@pytest.fixture()
def _harness_dir(monkeypatch, tmp_path):
    monkeypatch.setattr(p2, "_project_work_dir",
                        lambda project_id: tmp_path)
    return tmp_path


def test_harness_defaults_are_not_shared_between_projects(tmp_path):
    """A note written to one project must never appear in another.

    ``_load`` used to return ``dict(DEFAULT_HARNESS)`` — a shallow copy whose
    ``memory_notes``/``skill_hints``/``tooling_prefs`` are the very same
    containers as the module-level default. Appending to a fresh project's
    harness therefore mutated the default and every project created later in
    the process was born with that note (and pytest results depended on
    execution order).
    """
    from kairos import continual_harness as ch

    a = ch.HarnessStore(tmp_path / "a")
    b = ch.HarnessStore(tmp_path / "b")
    a.add_memory_note("only-in-a", "A-ONLY")
    a.add_skill_hint("py", "hint-a", "test")
    a.set_tooling_pref("fmt", "ruff")

    assert b.load()["memory_notes"] == []
    assert b.load()["skill_hints"] == []
    assert b.load()["tooling_prefs"] == {}
    assert ch.DEFAULT_HARNESS["memory_notes"] == []
    assert ch.DEFAULT_HARNESS["skill_hints"] == []
    assert ch.DEFAULT_HARNESS["tooling_prefs"] == {}


def test_harness_defaults_survive_a_corrupted_file(tmp_path):
    """The corrupted-file branch of ``_load`` must deepcopy too.

    ``_load``'s except branch used to ``return dict(DEFAULT_HARNESS)`` — the
    same shallow-copy mistake as the fresh path. A project whose
    harness.json is truncated (or hand-edited into invalid JSON) would then
    hand out the shared containers, and the first ``remember()`` on that
    recovered store mutated the module-level default for every later
    project in the process.
    """
    from kairos import continual_harness as ch

    a = ch.HarnessStore(tmp_path / "a")
    a.path.write_text('{"memory_notes": [{"key": "oops"', encoding="utf-8")
    b = ch.HarnessStore(tmp_path / "b")

    a.add_memory_note("only-in-a", "A-ONLY")

    assert b.load()["memory_notes"] == []
    assert ch.DEFAULT_HARNESS["memory_notes"] == []
    assert ch.DEFAULT_HARNESS["skill_hints"] == []


# ---------------------------------------------------------------------------
# Stateful writes first: goal / autonomous / approval / harness
# ---------------------------------------------------------------------------


def test_goal_set_get_and_clear(client):
    pid = _pid()
    assert client.get(f"{PREFIX}/{pid}/goal").json() == {"goal": ""}
    r = client.put(f"{PREFIX}/{pid}/goal", json={"text": "ship v1"})
    assert r.status_code == 200
    assert r.json() == {"ok": True, "goal": "ship v1"}
    assert client.get(f"{PREFIX}/{pid}/goal").json() == {"goal": "ship v1"}
    # An empty goal clears the stored one.
    client.put(f"{PREFIX}/{pid}/goal", json={"text": "   "})
    assert client.get(f"{PREFIX}/{pid}/goal").json() == {"goal": ""}


def test_autonomous_submit_list_and_get(client):
    pid = _pid()
    r = client.post(f"{PREFIX}/{pid}/autonomous", json={
        "requirement": "refactor the parser", "max_turns": 5,
        "time_budget_s": 60,
    })
    assert r.status_code == 200
    job_id = r.json()["job_id"]
    assert r.json()["status"] == "queued"

    jobs = client.get(f"{PREFIX}/{pid}/autonomous/jobs").json()["jobs"]
    assert any(j["job_id"] == job_id for j in jobs)
    rec = client.get(f"{PREFIX}/{pid}/autonomous/jobs/{job_id}").json()
    assert rec["project_id"] == pid
    assert rec["max_turns"] == 5
    assert rec["status"] == "running"

    r = client.get(f"{PREFIX}/{pid}/autonomous/jobs/no-such-job")
    assert r.status_code == 404


def test_approval_get_put_round_trip(client, _fake_orch,
                                     _restore_sentinel_mode):
    pid = _pid()
    _fake_orch[pid] = SimpleNamespace(
        metadata={}, runtime=SimpleNamespace(approval_mode=""))
    # Fresh project: no stored mode -> DEFAULT_MODE (full-auto, shipped default).
    r = client.get(f"{PREFIX}/{pid}/approval")
    assert r.status_code == 200
    assert r.json()["mode"] == "full-auto"
    assert r.json()["effective"] in ("suggest", "edit", "full-auto")

    r = client.put(f"{PREFIX}/{pid}/approval", json={"mode": "edit"})
    assert r.status_code == 200
    assert r.json()["mode"] == "edit"
    assert r.json()["ok"] is True
    assert client.get(f"{PREFIX}/{pid}/approval").json()["mode"] == "edit"


def test_approval_invalid_mode_falls_back_to_safest(client, _fake_orch,
                                                    _restore_sentinel_mode):
    pid = _pid()
    _fake_orch[pid] = SimpleNamespace(
        metadata={}, runtime=SimpleNamespace(approval_mode=""))
    # ApprovalMode.parse is tolerant: unknown input falls back to
    # SUGGEST instead of failing — the safe direction.
    r = client.put(f"{PREFIX}/{pid}/approval", json={"mode": "bogus"})
    assert r.status_code == 200
    assert r.json()["mode"] == "suggest"
    # Unknown project: 404 for both verbs.
    assert client.get(f"{PREFIX}/no-such-project/approval").status_code == 404
    assert client.put(f"{PREFIX}/no-such-project/approval",
                      json={"mode": "edit"}).status_code == 404


def test_harness_write_sequence(client, _harness_dir):
    pid = _pid()
    r = client.put(f"{PREFIX}/{pid}/harness/supplemental-prompt",
                   json={"text": "prefer small diffs"})
    assert r.status_code == 200
    assert r.json()["data"]["supplemental_prompt"] == "prefer small diffs"

    r = client.post(f"{PREFIX}/{pid}/harness/memory-note", json={
        "key": "k1", "value": "v1", "tags": ["t"],
    })
    notes = r.json()["data"]["memory_notes"]
    assert any(n["key"] == "k1" and n["value"] == "v1" for n in notes)

    r = client.post(f"{PREFIX}/{pid}/harness/skill-hint", json={
        "pattern": "py", "hint": "use ruff", "source": "test",
    })
    hints = r.json()["data"]["skill_hints"]
    assert any(h["pattern"] == "py" and h["hint"] == "use ruff"
               for h in hints)

    r = client.put(f"{PREFIX}/{pid}/harness/tooling-pref",
                   json={"key": "fmt", "value": "ruff"})
    assert r.json()["data"]["tooling_prefs"] == {"fmt": "ruff"}

    # Deleting the memory note removes it but leaves the hint alone.
    r = client.delete(f"{PREFIX}/{pid}/harness/k1")
    assert r.status_code == 200
    assert r.json()["data"]["memory_notes"] == []
    assert len(r.json()["data"]["skill_hints"]) == 1

    history = client.get(f"{PREFIX}/{pid}/harness/history").json()["entries"]
    assert len(history) >= 4
    assert {e["op"] for e in history} >= {
        "set_supplemental_prompt", "add_memory_note", "add_skill_hint",
        "set_tooling_pref",
    }


def test_harness_rollback(client, _harness_dir):
    pid = _pid()
    client.put(f"{PREFIX}/{pid}/harness/supplemental-prompt",
               json={"text": "version one"})
    client.put(f"{PREFIX}/{pid}/harness/supplemental-prompt",
               json={"text": "version two"})
    assert client.get(f"{PREFIX}/{pid}/harness").json()[
        "supplemental_prompt"] == "version two"

    history = client.get(f"{PREFIX}/{pid}/harness/history").json()["entries"]
    first_ts = str(history[0]["ts"])
    r = client.post(f"{PREFIX}/{pid}/harness/rollback/{first_ts}")
    assert r.status_code == 200
    assert r.json() == {"ok": True}
    assert client.get(f"{PREFIX}/{pid}/harness").json()[
        "supplemental_prompt"] == "version one"

    # Unknown history id: no rollback, no crash.
    r = client.post(f"{PREFIX}/{pid}/harness/rollback/1234567890.0")
    assert r.json() == {"ok": False}


# ---------------------------------------------------------------------------
# Read-only queries + the remaining write surface
# ---------------------------------------------------------------------------


def test_events_publish_list_and_filter(client):
    pid = _pid()
    r = client.post(f"{PREFIX}/{pid}/events",
                    json={"topic": "note", "text": "hello"})
    assert r.status_code == 200
    assert r.json()["ok"] is True
    event_id = r.json()["id"]

    events = client.get(f"{PREFIX}/{pid}/events").json()["events"]
    assert any(e["id"] == event_id and e["text"] == "hello"
               for e in events)
    assert client.get(f"{PREFIX}/{pid}/events",
                      params={"topic": "other"}).json()["events"] == []
    assert client.get(f"{PREFIX}/{pid}/events",
                      params={"topic": "note"}).json()["events"] != []


def test_async_submit_get_and_list(client):
    r = client.post(f"{PREFIX}/async/submit",
                    json={"task": "do thing", "project_id": ""})
    assert r.status_code == 200
    job_id = r.json()["job_id"]
    assert r.json()["status"] == "queued"

    job = client.get(f"{PREFIX}/async/jobs/{job_id}").json()
    assert job["task"] == "do thing"
    assert job["status"] in ("queued", "running", "done")
    assert client.get(f"{PREFIX}/async/jobs/no-such-job").status_code == 404

    jobs = client.get(f"{PREFIX}/async/jobs").json()["jobs"]
    assert any(j["id"] == job_id for j in jobs)


def test_a2a_register_list_delete(client):
    # The endpoint is unroutable on purpose (127.0.0.1:9 refuses):
    # registration must still record the agent as unreachable.
    r = client.post(f"{PREFIX}/a2a/register", json={
        "name": "agent-a", "endpoint": "http://127.0.0.1:9/",
    })
    assert r.status_code == 200
    agent_id = r.json()["id"]
    assert r.json()["name"] == "agent-a"
    assert r.json()["status"].startswith("unreachable")

    agents = client.get(f"{PREFIX}/a2a/agents").json()["agents"]
    # LIVE SHAPE: a list of dicts (the L468 handler). If the L903
    # handler ever won, this would be a list of plain strings.
    mine = [a for a in agents if a.get("id") == agent_id]
    assert len(mine) == 1
    assert mine[0]["endpoint"] == "http://127.0.0.1:9/"

    r = client.delete(f"{PREFIX}/a2a/agents/{agent_id}")
    assert r.json() == {"ok": True}
    agents = client.get(f"{PREFIX}/a2a/agents").json()["agents"]
    assert all(a.get("id") != agent_id for a in agents)
    assert client.delete(f"{PREFIX}/a2a/agents/{agent_id}").json() == {
        "ok": False}


def test_a2a_agents_list_paths_are_distinct():
    """The two agent-list handlers answer different questions: the registry
    list (``list_a2a_agents``) and the bus-derived active list
    (``a2a_list_agents``). They used to share GET /a2a/agents, so Starlette's
    first-match-wins made the second unreachable. The bus-derived one was
    moved to /a2a/agents/active; both must stay registered under distinct
    paths. Inspect the router itself — FastAPI bundles included routers into
    a single object in ``app.routes``, so flattening app.routes misses them.
    """
    from api.routes import p2_features as p2
    routes = [r for r in p2.router.routes
              if getattr(r, "path", None) in (
                  "/api/borrowed/a2a/agents", "/api/borrowed/a2a/agents/active")
              and "GET" in getattr(r, "methods", set())]
    by_path = {r.path: r.endpoint.__name__ for r in routes}
    assert by_path == {
        "/api/borrowed/a2a/agents": "list_a2a_agents",
        "/api/borrowed/a2a/agents/active": "a2a_list_agents",
    }


def test_a2a_send_and_inbox(client):
    sender = "agent-" + uuid.uuid4().hex[:6]
    receiver = "agent-" + uuid.uuid4().hex[:6]
    r = client.post(f"{PREFIX}/a2a/send", json={
        "from_agent": sender, "to_agent": receiver,
        "content": "hello peer", "project_id": "",
    })
    assert r.status_code == 200
    assert r.json() == {"ok": True, "delivered": True}

    inbox = client.get(f"{PREFIX}/a2a/inbox/{receiver}").json()
    assert inbox["count"] >= 1
    assert any(m.get("content") == "hello peer"
               for m in inbox["messages"])


def test_slash_command_list_and_dispatch(client):
    pid = _pid()
    r = client.get(f"{PREFIX}/{pid}/slash")
    assert r.status_code == 200
    names = {c["name"] for c in r.json()["commands"]}
    assert names >= {"goal", "autonomous", "compact", "verify",
                     "forget", "remember"}

    r = client.post(f"{PREFIX}/{pid}/slash",
                    json={"text": "/goal finish the refactor"})
    assert r.json() == {"reply": "Goal set: finish the refactor",
                        "continue_chat": False}
    assert client.get(f"{PREFIX}/{pid}/goal").json() == {
        "goal": "finish the refactor"}

    r = client.post(f"{PREFIX}/{pid}/slash", json={"text": "/goal"})
    assert r.json()["reply"].startswith("Current goal:")
    assert r.json()["continue_chat"] is True

    r = client.post(f"{PREFIX}/{pid}/slash", json={"text": "/compact"})
    assert r.json()["continue_chat"] is False

    r = client.post(f"{PREFIX}/{pid}/slash", json={"text": "/bogus"})
    assert r.json()["reply"] == "Unknown command: /bogus"
    r = client.post(f"{PREFIX}/{pid}/slash", json={"text": "plain text"})
    assert r.json()["reply"].startswith("Unrecognized command:")


def test_verify_404_503_and_success(client, _fake_orch):
    pid = _pid()
    r = client.post(f"{PREFIX}/{pid}/verify", json={"focus": "x"})
    assert r.status_code == 404

    _fake_orch[pid] = SimpleNamespace(reviewer=None)
    r = client.post(f"{PREFIX}/{pid}/verify", json={"focus": "x"})
    assert r.status_code == 503

    class _Reviewer:
        async def run(self, task):
            return SimpleNamespace(decision="pass", summary="clean",
                                   findings=[])

    _fake_orch[pid] = SimpleNamespace(reviewer=_Reviewer())
    r = client.post(f"{PREFIX}/{pid}/verify", json={"focus": "x"})
    assert r.status_code == 200
    assert r.json() == {"ok": True, "verdict": "pass",
                        "summary": "clean", "findings": []}


def test_persist_state_and_daemon_status_shape(client):
    r = client.get(f"{PREFIX}/persist/state")
    assert r.status_code == 200
    assert isinstance(r.json()["persisted"], bool)

    r = client.get(f"{PREFIX}/daemon/status")
    assert r.status_code == 200
    assert isinstance(r.json()["supervisor_running"], bool)
