"""Batch-4 review fixes (2026-11-12) - regression tests.

Covers the six batch-4 items, each against the *current* source:

1. ``api/routes/config.py::_probe_post_anthropic`` - the ``Authorization``
   header is a clean ``Bearer {key}`` (no Python comment leaked into the value).
2. ``api/routes/config.py`` - one SSRF policy: strict by default, loopback
   literals / fixed local hostnames allowed, private LAN + metadata refused,
   and ``allow_private`` granted to ``safe_fetch`` only for those targets.
3. ``kairos/core/orchestrator.py::Orchestrator.get_project`` - single-row
   lookup (no full-table scan on a cache miss / unknown id), with the legacy
   ``load_projects`` test-double path still working.
4. ``kairos/extensions/market_sources.py`` - opt-in tarball sha256 integrity;
   the moving-ref default and the offline URL contract stay unchanged.
5. ``kairos/tools/terminal.py`` - the docstring no longer promises an approval
   escalation (documentation-only change; behaviour is untouched).
6. ``kairos/core/persistence_parts/{reviews,artifacts,rounds}.py`` - migrated
   to the pooled connection, behaviour preserved.
"""
from __future__ import annotations

import hashlib
import inspect
import io
import tarfile
from unittest.mock import MagicMock

import pytest


# --------------------------------------------------------------------------- 1. header


def test_anthropic_probe_authorization_header_is_clean(monkeypatch):
    from api.routes import config as cfg

    captured = {}

    class _Resp:
        status_code = 200
        text = "{}"

    class _Client:
        def __init__(self, *a, **kw):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def post(self, url, content=None, headers=None, **kw):
            captured["url"] = url
            captured["headers"] = dict(headers or {})
            captured["body"] = content
            return _Resp()

    monkeypatch.setattr(cfg.httpx, "Client", _Client)
    result = cfg._probe_post_anthropic(
        endpoint_url="https://api.example.com/v1/messages",
        api_key="sk-ant-BATCH4", model="claude-x")

    assert result["ok"] is True
    hdrs = captured["headers"]
    # The whole point: no ",  # also covers ..." leaked into the value.
    assert hdrs["Authorization"] == "Bearer sk-ant-BATCH4"
    assert "#" not in hdrs["Authorization"]
    assert "also covers" not in hdrs["Authorization"]
    # The other Anthropic-compatible headers are unchanged.
    assert hdrs["x-api-key"] == "sk-ant-BATCH4"
    assert hdrs["X-Api-Key"] == "sk-ant-BATCH4"
    assert hdrs["anthropic-version"] == "2023-06-01"


# --------------------------------------------------------------------------- 2. SSRF policy


@pytest.mark.parametrize("url", [
    "http://127.0.0.1:1234/v1",
    "http://127.0.0.2:1234",
    "http://localhost:11434/v1",
    "http://LOCALHOST:1234/",
    "http://foo.localhost:1234/",
    "http://[::1]:1234/",
])
def test_loopback_literals_and_fixed_local_hostnames_are_allowed(monkeypatch, url):
    from api.routes import config as cfg
    monkeypatch.delenv("KAIROS_ALLOW_PRIVATE_CONFIG_URL", raising=False)
    assert cfg._config_url_is_loopback(url) is True
    assert cfg._config_allows_private(url) is True


def test_loopback_ip_literal_passes_the_shared_validation(monkeypatch):
    from api.routes import config as cfg
    monkeypatch.delenv("KAIROS_ALLOW_PRIVATE_CONFIG_URL", raising=False)
    # A local Ollama / LM Studio endpoint must keep working (no DNS involved).
    cfg._validate_config_target("http://127.0.0.1:1234/v1/models",
                                what="base_url")


@pytest.mark.parametrize("url", [
    "http://192.168.1.10:1234/v1",
    "http://10.0.0.5:1234/",
    "http://172.16.0.1:1234/",
    "http://100.64.0.1:1234/",
    "http://169.254.169.254/latest/meta-data/",
    "http://[fd00::1]:1234/",
    "http://metadata.google.internal/",
])
def test_private_lan_and_metadata_are_refused_by_default(monkeypatch, url):
    from api.routes import config as cfg
    monkeypatch.delenv("KAIROS_ALLOW_PRIVATE_CONFIG_URL", raising=False)
    assert cfg._config_url_is_loopback(url) is False
    assert cfg._config_allows_private(url) is False
    with pytest.raises(ValueError):
        cfg._validate_config_target(url, what="base_url")


def test_explicit_env_escape_hatch_still_allows_lan_but_not_metadata(monkeypatch):
    from api.routes import config as cfg
    monkeypatch.setenv("KAIROS_ALLOW_PRIVATE_CONFIG_URL", "1")
    assert cfg._config_allows_private("http://192.168.1.10:1234/") is True
    cfg._validate_config_target("http://192.168.1.10:1234/", what="base_url")
    with pytest.raises(ValueError):
        cfg._validate_config_target("http://169.254.169.254/", what="base_url")


def test_config_safe_fetch_grants_allow_private_only_for_loopback(monkeypatch):
    import kairos.netsec as netsec
    from api.routes import config as cfg
    monkeypatch.delenv("KAIROS_ALLOW_PRIVATE_CONFIG_URL", raising=False)
    seen = []

    def fake_safe_fetch(url, **kw):
        seen.append((url, kw.get("allow_private"), kw.get("follow_redirects")))
        return (200, {}, b"{}")

    monkeypatch.setattr(netsec, "safe_fetch", fake_safe_fetch)
    cfg._config_safe_fetch("http://127.0.0.1:1234/v1/models", {})
    cfg._config_safe_fetch("https://api.example.com/v1/models", {})
    cfg._config_safe_fetch("http://192.168.1.10:1234/v1/models", {})
    assert seen == [
        ("http://127.0.0.1:1234/v1/models", True, False),
        ("https://api.example.com/v1/models", False, False),
        ("http://192.168.1.10:1234/v1/models", False, False),
    ]


# --------------------------------------------------------------------------- 3. get_project


class _FakeProject:
    def __init__(self, **kw):
        self.__dict__.update(kw)


class _Self:
    """Minimal stand-in for ``Orchestrator`` for the unbound method call."""

    def __init__(self, database):
        self._projects = {}
        self._db = database

    def _attach_agents_once(self, project):
        self.attached = project


def _project_row(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir(exist_ok=True)
    return {"id": "p1", "name": "demo", "description": "",
            "workspace": str(ws), "work_dir": str(tmp_path),
            "requirements": "", "status": "active"}


def test_get_project_uses_single_row_lookup_not_full_scan(monkeypatch, tmp_path):
    import kairos.core.orchestrator as orch_mod
    monkeypatch.setattr(orch_mod, "Project", _FakeProject)
    row = _project_row(tmp_path)

    class SingleRowDB:
        def __init__(self, result):
            self.result = result
            self.lookups = []
            self.scans = 0

        def load_project(self, pid):
            self.lookups.append(pid)
            return self.result

        def load_projects(self, include_archived=False):
            self.scans += 1
            raise AssertionError("full-table scan must not run")

    db = SingleRowDB(row)
    self_obj = _Self(db)
    got = orch_mod.Orchestrator.get_project(self_obj, "p1")
    assert got is not None and got.name == "demo"
    assert db.lookups == ["p1"]
    assert db.scans == 0
    assert self_obj._projects["p1"] is got          # cache behaviour preserved
    assert self_obj.attached is got                  # attach behaviour preserved


def test_get_project_definitive_miss_never_scans(monkeypatch, tmp_path):
    import kairos.core.orchestrator as orch_mod
    monkeypatch.setattr(orch_mod, "Project", _FakeProject)
    _project_row(tmp_path)

    class SingleRowDB:
        def __init__(self):
            self.scans = 0

        def load_project(self, pid):
            return None

        def load_projects(self, include_archived=False):
            self.scans += 1
            raise AssertionError("full-table scan must not run")

    db = SingleRowDB()
    assert orch_mod.Orchestrator.get_project(_Self(db), "ghost") is None
    assert db.scans == 0


def test_get_project_legacy_store_and_magicmock_still_rehydrate(monkeypatch,
                                                              tmp_path):
    """Existing suites inject rows via ``load_projects`` only; keep that path."""
    import kairos.core.orchestrator as orch_mod
    monkeypatch.setattr(orch_mod, "Project", _FakeProject)
    row = _project_row(tmp_path)

    mm = MagicMock()
    mm.load_projects.return_value = [row]
    got = orch_mod.Orchestrator.get_project(_Self(mm), "p1")
    assert got is not None
    mm.load_projects.assert_called_once_with(include_archived=True)

    class LegacyDB:
        def load_projects(self, include_archived=False):
            return [row]

    got2 = orch_mod.Orchestrator.get_project(_Self(LegacyDB()), "p1")
    assert got2 is not None


def test_get_project_does_not_resurrect_an_archived_project(monkeypatch,
                                                            tmp_path):
    """A soft-deleted project must stay out of the in-memory list.

    ``load_project`` deliberately returns archived rows (the restore path
    rehydrates by id), but ``get_project`` writes what it loads straight into
    ``_projects``, and ``list_projects`` reads that dict — so a single stray
    request for a just-deleted id (a chat page still polling the project it was
    on) put the deleted project back in the sidebar. Archived means gone until
    restored.
    """
    import kairos.core.orchestrator as orch_mod
    monkeypatch.setattr(orch_mod, "Project", _FakeProject)
    row = dict(_project_row(tmp_path), archived_at=123.0)

    class SingleRowDB:
        def load_project(self, pid):
            return row

        def load_projects(self, include_archived=False):
            raise AssertionError("full-table scan must not run")

    self_obj = _Self(SingleRowDB())
    assert orch_mod.Orchestrator.get_project(self_obj, "p1") is None
    assert self_obj._projects == {}
    assert not hasattr(self_obj, "attached")


def test_persistence_load_project_is_a_single_row_query(tmp_path):
    from kairos.core.persistence import Persistence
    from kairos.core import db_pool
    db_path = tmp_path / "single.db"
    db = Persistence(db_path)
    try:
        db.save_project(_SimpleProject("p1", str(tmp_path / "ws")))
        assert db.load_project("p1")["name"] == "demo"
        assert db.load_project("missing") is None
        # Archived rows are still rehydratable by id.
        db.archive_project("p1")
        assert db.load_project("p1")["id"] == "p1"
    finally:
        db_pool.shutdown(db_path)


class _SimpleProject:
    def __init__(self, pid, workspace):
        self.id = pid
        self.name = "demo"
        self.description = ""
        self.workspace = workspace
        self.work_dir = workspace
        self.requirements = ""
        self.status = "active"
        self.created_at = 0.0


# --------------------------------------------------------------------------- 4. market sha256


def _market_tarball() -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        data = b'{"id":"airtable"}'
        info = tarfile.TarInfo(
            "marketplace-main/registry/mcps/airtable/entry.json")
        info.size = len(data)
        tf.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def _cline_archive(fetch):
    from kairos.extensions import market_sources as ms
    ms.clear_cache()
    return ms._repo_archive("cline", "marketplace", "main", fetch, timeout=1.0)


def test_market_archive_matching_sha256_is_accepted(monkeypatch):
    blob = _market_tarball()
    digest = hashlib.sha256(blob).hexdigest()
    monkeypatch.setenv("KAIROS_MARKET_SHA256_CLINE_MARKETPLACE", digest)
    files = _cline_archive(lambda url, timeout=None: blob)
    assert "registry/mcps/airtable/entry.json" in files


def test_market_archive_sha256_mismatch_is_refused(monkeypatch):
    blob = _market_tarball()
    monkeypatch.setenv("KAIROS_MARKET_SHA256_CLINE_MARKETPLACE", "0" * 64)
    with pytest.raises(ValueError, match="sha256 mismatch"):
        _cline_archive(lambda url, timeout=None: blob)


def test_market_default_ref_and_offline_flow_are_unchanged(monkeypatch):
    from kairos.extensions import market_sources as ms
    monkeypatch.delenv("KAIROS_MARKET_SHA256_CLINE_MARKETPLACE", raising=False)
    monkeypatch.delenv("KAIROS_MARKET_REF_CLINE", raising=False)
    # Offline fixtures pass "main" explicitly to _repo_archive; the module
    # default is now a reviewed 40-hex sha (supply-chain pin).
    assert ms.market_ref("CLINE") == ms.DEFAULT_CLINE_REF
    blob = _market_tarball()
    files = _cline_archive(lambda url, timeout=None: blob)
    assert "registry/mcps/airtable/entry.json" in files


# --------------------------------------------------------------------------- 5. terminal docstring


def test_inline_refusal_docstring_no_longer_promises_approval(tmp_path):
    from kairos.tools.terminal import TerminalTool
    doc = TerminalTool._inline_execution_refusal.__doc__ or ""
    assert "higher layer" not in doc
    assert "demand approval" not in doc
    assert "NOT escalated" in doc
    assert "audit" in doc.lower()
    # Behaviour is unchanged: an opaque inline script still yields a reason.
    term = TerminalTool(allowed_cwd=str(tmp_path))
    reason = term._inline_execution_refusal('python -c "print(1)"')
    assert reason and "unprovable-inline-script" in reason


# --------------------------------------------------------------------------- 6. DAO pooling


def test_dao_mixins_use_the_pooled_connection():
    from kairos.core.db_pool import connection
    from kairos.core.persistence_parts import reviews, artifacts, rounds
    for mod in (reviews, artifacts, rounds):
        assert mod.connection is connection
        assert "sqlite3.connect(" not in inspect.getsource(mod)


def test_pooled_dao_crud_behaviour_is_preserved(tmp_path):
    from kairos.core.persistence import Persistence
    from kairos.core import db_pool
    db_path = tmp_path / "dao.db"
    db = Persistence(db_path)
    try:
        db.save_review_comments("p1", 1, [{"line": 3, "body": "x"}])
        assert db.load_review_comments("p1", 1) == [{"line": 3, "body": "x"}]
        db.record_ask("p1", 1, "why?", "ctx")
        assert len(db.load_ask_history("p1")) == 1

        db.add_artifact({
            "id": "a1", "project_id": "p1", "kind": "note",
            "title": "T", "body": "B", "meta": {"k": 1},
        })
        got = db.get_artifact("a1")
        assert got["title"] == "T" and got["meta"] == {"k": 1}

        db.save_loop_round("p1", "s1", 1, "summary-1",
                           {"summary": "ok", "score": 90, "approve": True})
        loaded = db.load_loop_rounds("p1")
        assert loaded[0]["coder_summary"] == "summary-1"
        assert db.load_last_loop_summary("p1").startswith("R1 approved")
    finally:
        db_pool.shutdown(db_path)
