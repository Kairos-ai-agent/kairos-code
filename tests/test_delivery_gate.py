"""The outbound gate -- one set of rules for every file that leaves the workspace.

The complaint this pins down: "交付文件时会交付文件以外的脚本文件" -- the
agent handed back the report **and** the probe script it had written to
produce it, plus the user's own uploaded attachment and a credential file.

Three channels hand files back (the web chat artifacts, the WeChat
attachments, the workbench deliverables panel) and each one used to decide
*what to hand back* on its own, so the same file could be refused by one
channel and delivered by another. These tests pin the shared gate, so the
three cannot drift again.
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

from kairos.delivery import (
    SOURCE_DECLARED,
    SOURCE_DIFF,
    filter_outbound,
    is_credential_like,
    is_ignored_path,
    is_outbound_candidate,
)

REPO = Path(__file__).resolve().parents[1]


def _load_general_tools():
    path = REPO / "kairos" / "skeleton" / "general_tools.py"
    spec = importlib.util.spec_from_file_location(
        "kairos.skeleton.general_tools_probe", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


gt = _load_general_tools()


def _workspace(tmp_path: Path) -> Path:
    root = tmp_path / "ws"
    root.mkdir()
    return root


# --- the ignore list -------------------------------------------------------

def test_runtime_and_inbound_dirs_are_ignored(tmp_path):
    root = _workspace(tmp_path)
    for rel in ("runs/x.json", "attachments/in.pdf", "node_modules/a/b.js",
                ".git/config", "dist/app.js", "sub/.kairos-x/y.txt"):
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("x", encoding="utf-8")
        assert is_ignored_path(target, root), rel


def test_a_normal_file_is_not_ignored(tmp_path):
    root = _workspace(tmp_path)
    target = root / "report.md"
    target.write_text("x", encoding="utf-8")
    assert not is_ignored_path(target, root)


# --- the credential gate ----------------------------------------------------

@pytest.mark.parametrize("name", [
    ".env", "id_rsa", "known_hosts", ".netrc", "credentials.json",
    "secrets.json", "settings.json",
])
def test_credential_shaped_names_are_refused(tmp_path, name):
    target = tmp_path / name
    target.write_text("nothing to see", encoding="utf-8")
    assert is_credential_like(target), name


@pytest.mark.parametrize("name", [
    "server.pem", "private.key", "app.p12", "cache.db", "vault.sqlite3",
])
def test_credential_shaped_suffixes_are_refused(tmp_path, name):
    target = tmp_path / name
    target.write_text("x", encoding="utf-8")
    assert is_credential_like(target), name


def test_a_credential_shaped_directory_is_refused(tmp_path):
    target = tmp_path / ".ssh" / "config"
    target.parent.mkdir(parents=True)
    target.write_text("x", encoding="utf-8")
    assert is_credential_like(target)


def test_content_holding_a_token_is_refused(tmp_path):
    target = tmp_path / "notes.txt"
    target.write_text("api_key=sk-abcdefghijklmnopqrstuvwx\n", encoding="utf-8")
    assert is_credential_like(target)


def test_an_ordinary_text_file_is_not_credential_like(tmp_path):
    target = tmp_path / "report.md"
    target.write_text("季度销售额报告：共 12 个客户。", encoding="utf-8")
    assert not is_credential_like(target)


def test_a_binary_file_is_not_sniffed_as_a_credential(tmp_path):
    """A PDF may contain the literal word "token" in a compressed stream.

    The content sniff is a text rule; running it over binary bytes would
    match by accident and refuse ordinary binary deliverables.
    """
    target = tmp_path / "doc.pdf"
    target.write_bytes(b"%PDF-1.4\n\x00token\x00password\x00binary")
    assert not is_credential_like(target)


# --- the agent's own tooling ------------------------------------------------

def test_the_wall_refuses_a_path_outside_the_project(tmp_path):
    root = _workspace(tmp_path)
    outside = tmp_path / "elsewhere.md"
    outside.write_text("x", encoding="utf-8")
    assert not is_outbound_candidate(outside, root, source=SOURCE_DIFF)


def test_the_diff_path_filters_the_agents_own_tooling(tmp_path):
    root = _workspace(tmp_path)
    probe = root / "check_latest.sql"
    probe.write_text("select 1", encoding="utf-8")
    assert not is_outbound_candidate(probe, root, source=SOURCE_DIFF)


def test_the_declared_path_keeps_a_script_the_user_asked_for(tmp_path):
    root = _workspace(tmp_path)
    wanted = root / "query_2026.sql"
    wanted.write_text("select 1", encoding="utf-8")
    assert is_outbound_candidate(wanted, root, source=SOURCE_DECLARED)


def test_a_probe_named_script_is_never_a_deliverable(tmp_path):
    """Even declared: the name says "how the round worked", not "the answer"."""
    root = _workspace(tmp_path)
    for name in ("check_latest.sql", "probe_orders.py", "dump_ledger.csv",
                 "orders_dump.csv", "run_debug.log", "tmp_scratch.txt"):
        target = root / name
        target.write_text("x", encoding="utf-8")
        assert not is_outbound_candidate(target, root, source=SOURCE_DECLARED), name


# --- the filter -------------------------------------------------------------

def test_filter_outbound_dedupes_and_keeps_order(tmp_path):
    root = _workspace(tmp_path)
    a = root / "a.md"
    b = root / "b.md"
    for target in (a, b):
        target.write_text("x", encoding="utf-8")
    got = filter_outbound([a, b, a], root, source=SOURCE_DIFF)
    assert [p.name for p in got] == ["a.md", "b.md"]


def test_the_cap_is_applied_after_the_gate(tmp_path):
    """A rejected candidate must not consume a slot.

    The bug this pins: the outbound cap (3) was applied BEFORE the
    self-use filter, so three probe scripts filled the quota and the real
    deliverable was pushed out -- the user received nothing at all.
    """
    root = _workspace(tmp_path)
    for name in ("check_a.sql", "check_b.sql", "check_c.sql"):
        (root / name).write_text("x", encoding="utf-8")
    report = root / "report.md"
    report.write_text("x", encoding="utf-8")
    got = filter_outbound(
        [root / "check_a.sql", root / "check_b.sql", root / "check_c.sql", report],
        root, source=SOURCE_DIFF, max_files=3)
    assert [p.name for p in got] == ["report.md"], got


# --- the chat lane's artifact scan uses the same gate ------------------------

def test_collect_artifacts_applies_the_gate_to_both_sources(tmp_path):
    """The declaration path is not a way around the gate."""
    from kairos.file_snapshot import snapshot_tree_files

    root = _workspace(tmp_path)
    before = snapshot_tree_files([root])
    for rel in ("report.md", "check_latest.sql", "run_dump.json",
                "attachments/in.pdf", ".env"):
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("x", encoding="utf-8")
    after = snapshot_tree_files([root])

    declared = gt.declared_deliverables_path(root)
    declared.write_text(
        "report.md\ncheck_latest.sql\nrun_dump.json\nattachments/in.pdf\n.env\n",
        encoding="utf-8")

    got = gt.collect_artifacts(root, before, after)
    assert [a["path"] for a in got] == ["report.md"], got


# --- the workbench panel ----------------------------------------------------

def test_the_workbench_panel_does_not_list_the_agents_own_tooling(tmp_path,
                                                                 monkeypatch):
    """The「交付物」panel listed every changed file, probes included.

    The panel is where a user looks to see "what did the agent actually
    produce for me" -- so a probe script listed there reads as a deliverable
    the user did not ask for and never received.
    """
    import api.routes.workbench as wb

    root = _workspace(tmp_path)
    (root / "report.md").write_text("x", encoding="utf-8")
    (root / "check_latest.sql").write_text("x", encoding="utf-8")
    (root / "build_report.py").write_text("x", encoding="utf-8")

    monkeypatch.setattr(wb, "_resolve_project_root", lambda pid: root)
    monkeypatch.setattr(wb, "_load_manifest", lambda r: {
        "report.md": {"size": 1, "mtime": 0.0, "hash": "other", "existed": False},
        "check_latest.sql": {"size": 1, "mtime": 0.0, "hash": "x", "existed": False},
        "build_report.py": {"size": 1, "mtime": 0.0, "hash": "x", "existed": False},
    })

    import asyncio

    result = asyncio.run(wb.get_deliverables(project_id="p"))
    paths = [d.path for d in result.deliverables]
    assert paths == ["report.md"], paths
