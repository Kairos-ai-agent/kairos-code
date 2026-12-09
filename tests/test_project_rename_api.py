"""R38.10 — renaming a project from the sidebar.

Same shape as the other route tests: a fake orchestrator behind
``_projects_routes._orch``, so the route runs end to end and the write is
asserted against a recording "database".
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from api.app import app
from api.routes import projects as _projects_routes
from api.routes import projects_plan as _projects_plan_routes


class FakeDb:
    def __init__(self):
        self.saved = []

    def save_project(self, project):
        self.saved.append((project.id, project.name, project.description))


class FakeProject:
    def __init__(self, pid="p1", name="未命名"):
        self.id = pid
        self.name = name
        self.description = ""
        self.work_dir = ""
        self.metadata = {}


class FakeOrchestrator:
    def __init__(self):
        self._db = FakeDb()
        self.projects = {"p1": FakeProject()}

    def get_project(self, project_id):
        return self.projects.get(project_id)


@pytest.fixture
def orch():
    # The PATCH handler lives in projects_plan.py after the router split and
    # calls that module's own _orch (imported from projects_common), not the
    # one re-exported by the projects shim. Patch the handler's module or the
    # request reaches the real orchestrator and SQLite chokes on a MagicMock.
    real_plan = _projects_plan_routes._orch
    real_shim = _projects_routes._orch
    fake = FakeOrchestrator()
    fake_orch = lambda: fake
    _projects_plan_routes._orch = fake_orch
    _projects_routes._orch = fake_orch
    try:
        yield fake
    finally:
        _projects_plan_routes._orch = real_plan
        _projects_routes._orch = real_shim


@pytest.fixture
def client():
    return TestClient(app)


def test_rename_updates_the_name_and_persists_it(client, orch):
    r = client.patch("/api/projects/p1", json={"name": "  抽卡拉到最底  "})
    assert r.status_code == 200
    assert r.json()["name"] == "抽卡拉到最底"           # trimmed
    assert orch.projects["p1"].name == "抽卡拉到最底"
    # Written through, not just held in memory.
    assert orch._db.saved == [("p1", "抽卡拉到最底", "")]


def test_an_untitled_project_can_be_renamed(client, orch):
    assert orch.projects["p1"].name == "未命名"
    r = client.patch("/api/projects/p1", json={"name": "正经名字"})
    assert r.status_code == 200
    assert orch.projects["p1"].name == "正经名字"


@pytest.mark.parametrize("payload", [{"name": ""}, {"name": "   "}, {"name": None}])
def test_empty_names_are_refused(client, orch, payload):
    r = client.patch("/api/projects/p1", json=payload)
    assert r.status_code == 400
    assert orch.projects["p1"].name == "未命名"          # untouched
    assert orch._db.saved == []                          # and nothing written


def test_a_too_long_name_is_refused(client, orch):
    r = client.patch("/api/projects/p1", json={"name": "x" * 121})
    assert r.status_code == 400
    assert orch.projects["p1"].name == "未命名"


def test_unknown_project_is_a_404(client, orch):
    assert client.patch("/api/projects/nope", json={"name": "x"}).status_code == 404


def test_an_empty_patch_is_refused(client, orch):
    assert client.patch("/api/projects/p1", json={}).status_code == 400


def test_the_description_can_be_updated_too(client, orch):
    r = client.patch("/api/projects/p1", json={"description": "说明"})
    assert r.status_code == 200
    assert r.json()["description"] == "说明"
    assert orch._db.saved[-1][2] == "说明"

def test_the_working_directory_can_be_repointed(client, orch, tmp_path):
    """repointing work_dir is what lets the agent work in a real folder."""
    target = tmp_path / "erp"
    target.mkdir()
    r = client.patch("/api/projects/p1", json={"work_dir": str(target)})
    assert r.status_code == 200
    assert r.json()["work_dir"] == str(target)
    assert orch.projects["p1"].work_dir == str(target)
    assert orch._db.saved[-1][0] == "p1"          # written through


def test_a_missing_working_directory_is_refused(client, orch, tmp_path):
    r = client.patch("/api/projects/p1",
                     json={"work_dir": str(tmp_path / "does-not-exist")})
    assert r.status_code == 400
    assert "工作目录不可访问" in r.json()["detail"]
    assert orch._db.saved == []                    # nothing written


def test_an_empty_working_directory_falls_back_to_the_workspace(client, orch, tmp_path):
    target = tmp_path / "erp"
    target.mkdir()
    client.patch("/api/projects/p1", json={"work_dir": str(target)})
    r = client.patch("/api/projects/p1", json={"work_dir": ""})
    assert r.status_code == 200
    assert orch.projects["p1"].work_dir == ""


def test_a_work_dir_only_patch_is_not_nothing_to_update(client, orch, tmp_path):
    target = tmp_path / "x"
    target.mkdir()
    r = client.patch("/api/projects/p1", json={"work_dir": str(target)})
    assert r.status_code == 200                    # not the 400 "Nothing to update"


def test_a_rename_still_leaves_work_dir_alone(client, orch, tmp_path):
    target = tmp_path / "erp"
    target.mkdir()
    client.patch("/api/projects/p1", json={"work_dir": str(target)})
    client.patch("/api/projects/p1", json={"name": "新名字"})
    assert orch.projects["p1"].work_dir == str(target)
    assert orch.projects["p1"].name == "新名字"
