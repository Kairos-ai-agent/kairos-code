"""「交付文件里一堆 json/svg」回归测试。

背景（2026-11-08）：通用 chat 车道在没有交付清单时，会回退到「整棵工作树
快照差集」猜本轮产物。大工作区里 0.5s 的快照上限会截出**半张** before，
于是 `data/projects/_trash/<20261002-…>/*.json|*.svg` 这类几个月前的旧文件
全被当成「本轮新增」，20 个名额被占满，真正写出来的 `skill-research.md`
反被挤掉；连「研究任务还在继续吗」这种纯问答轮也塞了 20 个卡片。

修法（R1–R4）：
  R1 纯问答轮 `artifacts=[]`；
  R2 只认本轮工具真实写入的路径（声明 > 工具写入 > 严格差集）；
  R3 内部/归档目录与 `.json` / `.svg` 等中间格式进未声明路径过滤；
  R4 快照截断返回 `None`，本轮放弃差集而不是产生半张假差集。

历史 DB 行仍带这些卡片，所以读侧（`chat-messages`）与前端归一化也要过滤。
"""
from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from kairos import delivery
from kairos import file_snapshot as fs
from kairos.llm.base import LLMResponse, ToolCall
from kairos.skeleton import general_tools as gt
from kairos.skeleton import service as svc


def _run(coro):
    return asyncio.run(coro)


def _workspace(tmp_path: Path) -> Path:
    ws = tmp_path / "ws"
    ws.mkdir(exist_ok=True)
    return ws


def _seed_trash_debris(root: Path, count: int = 22) -> None:
    """Months-old internal debris, exactly the shape seen in the real DB."""
    trash = root / "data" / "projects" / "_trash" / "20261002-import"
    trash.mkdir(parents=True, exist_ok=True)
    for i in range(count):
        (trash / f"node_{i:02d}.{'json' if i % 2 else 'svg'}").write_text(
            "{}" if i % 2 else "<svg/>", encoding="utf-8")
    ckpt = root / ".kairos" / "autocheckpoints" / "run-77"
    ckpt.mkdir(parents=True, exist_ok=True)
    (ckpt / ".manifest.json").write_text("{}", encoding="utf-8")


class _ScriptedClient:
    """Offline stand-in: serves a fixed list of tool calls, then an answer."""

    def __init__(self, *calls, answer: str = "已完成"):
        self._calls = list(calls)
        self.answer = answer
        self._served = 0

    async def complete(self, messages, tools=None):
        if self._served < len(self._calls):
            name, args = self._calls[self._served]
            self._served += 1
            return LLMResponse(
                content="", model="fake",
                tool_calls=[ToolCall(id=f"c{self._served}", name=name,
                                     arguments=args)])
        return LLMResponse(content=self.answer, model="fake")


# ---------------------------------------------------------------------------
# R1: a question is not a deliverable
# ---------------------------------------------------------------------------

def test_a_pure_question_round_reports_no_artifacts_even_with_stale_debris(
        tmp_path):
    root = _workspace(tmp_path)
    _seed_trash_debris(root)
    (root / "skill-research.md").write_text("# 研究笔记\n", encoding="utf-8")

    arts: list = []
    reply = _run(svc.run_chat_reply(
        kind="repo", root=root, message="研究skill的任务还在继续吗",
        tool_client=_ScriptedClient(answer="还在继续，稍等一下"),
        artifacts_out=arts))
    assert reply == "还在继续，稍等一下"
    assert arts == [], arts


def test_collect_artifacts_with_no_writes_and_no_diff_is_empty(tmp_path):
    root = _workspace(tmp_path)
    _seed_trash_debris(root)
    before = fs.snapshot_tree_files([root])
    after = fs.snapshot_tree_files([root])
    assert gt.collect_artifacts(root, before, after, round_writes=[],
                                  allow_diff=False) == []


# ---------------------------------------------------------------------------
# R2: only this round's real tool writes count
# ---------------------------------------------------------------------------

def test_the_round_only_reports_the_file_it_actually_wrote(tmp_path):
    root = _workspace(tmp_path)
    _seed_trash_debris(root)

    arts: list = []
    _run(svc.run_chat_reply(
        kind="repo", root=root, message="把研究结论写成 md",
        tool_client=_ScriptedClient(
            ("file_write", {"path": "skill-research.md",
                            "content": "# 结论\n"})),
        artifacts_out=arts))
    assert [a["path"] for a in arts] == ["skill-research.md"], arts
    assert (root / "skill-research.md").exists()


def test_round_writes_beat_a_stale_diff_before_the_cap(tmp_path):
    """The real report used to be crowded out of the 20 slots by data/… junk."""
    root = _workspace(tmp_path)
    _seed_trash_debris(root)
    (root / "report.md").write_text("report", encoding="utf-8")
    before = fs.snapshot_tree_files([root])

    got = gt.collect_artifacts(
        root, before, fs.snapshot_tree_files([root]),
        round_writes=["report.md"], allow_diff=True, max_files=1)
    assert [a["path"] for a in got] == ["report.md"], got


def test_a_declared_json_is_still_deliverable(tmp_path):
    """Filtering machine formats must not break a script the user asked for."""
    root = _workspace(tmp_path)
    (root / "config.json").write_text("{}", encoding="utf-8")
    before = fs.snapshot_tree_files([root])
    got = gt.collect_artifacts(
        root, before, fs.snapshot_tree_files([root]),
        declared=["config.json"])
    assert [a["path"] for a in got] == ["config.json"], got


def test_a_tool_written_svg_is_deliverable_without_a_declaration(tmp_path):
    """A write tool chose this file; shape-filtering it would be a regression."""
    root = _workspace(tmp_path)
    (root / "logo.svg").write_text("<svg/>", encoding="utf-8")
    before = fs.snapshot_tree_files([root])
    got = gt.collect_artifacts(
        root, before, fs.snapshot_tree_files([root]),
        round_writes=["logo.svg"], allow_diff=False)
    assert [a["path"] for a in got] == ["logo.svg"], got


def test_the_loop_records_writes_and_exec_flag(tmp_path):
    root = _workspace(tmp_path)
    tools = gt.general_tools(root)
    out: dict = {}
    _run(gt.run_general_tool_loop(
        client=_ScriptedClient(
            ("file_write", {"path": "note.md", "content": "hi"}),
            ("terminal", {"command": "echo ok"})),
        tools=tools, system_prompt="s", message="m", round_out=out))
    assert out["writes"] == ["note.md"], out
    assert out["ran_exec"] is True, out


def test_the_loop_records_no_writes_for_a_read_only_round(tmp_path):
    root = _workspace(tmp_path)
    (root / "note.md").write_text("hi", encoding="utf-8")
    out: dict = {}
    _run(gt.run_general_tool_loop(
        client=_ScriptedClient(("file_read", {"path": "note.md"})),
        tools=gt.general_tools(root), system_prompt="s", message="m",
        round_out=out))
    assert out["writes"] == [], out
    assert out["ran_exec"] is False, out


# ---------------------------------------------------------------------------
# R3: internal / archive trees and intermediate formats
# ---------------------------------------------------------------------------

def test_snapshot_prunes_internal_and_archive_dirs(tmp_path):
    root = _workspace(tmp_path)
    _seed_trash_debris(root)
    (root / "keep.md").write_text("x", encoding="utf-8")
    snap = fs.snapshot_tree_files([root])
    assert any(k.endswith("keep.md") for k in snap)
    assert not any("_trash" in k or "autocheckpoints" in k or ".kairos" in k
                   for k in snap), list(snap)[:5]


def test_self_use_filter_covers_json_and_svg(tmp_path):
    assert fs.self_use_tooling_file("state.json") is True
    assert fs.self_use_tooling_file("icon.svg") is True
    assert fs.self_use_tooling_file("report.md") is False
    assert fs.self_use_tooling_file("data.xlsx") is False


def test_diff_fallback_drops_undeclared_json_svg_and_internal_paths(tmp_path):
    root = _workspace(tmp_path)
    before = fs.snapshot_tree_files([root])
    _seed_trash_debris(root)
    (root / "state.json").write_text("{}", encoding="utf-8")
    (root / "icon.svg").write_text("<svg/>", encoding="utf-8")
    (root / "answer.md").write_text("answer", encoding="utf-8")
    after = fs.snapshot_tree_files([root])

    got = gt.collect_artifacts(root, before, after,
                                round_writes=[], allow_diff=True)
    assert [a["path"] for a in got] == ["answer.md"], got


def test_shallow_files_are_ordered_before_deep_debris(tmp_path):
    root = _workspace(tmp_path)
    before = fs.snapshot_tree_files([root])
    for i in range(6):
        p = root / "data" / "deep" / f"junk_{i}.txt"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("x", encoding="utf-8")
    (root / "answer.md").write_text("answer", encoding="utf-8")
    after = fs.snapshot_tree_files([root])
    got = gt.collect_artifacts(root, before, after,
                               round_writes=[], allow_diff=True, max_files=1)
    assert [a["path"] for a in got] == ["answer.md"], got


# ---------------------------------------------------------------------------
# R4: a truncated snapshot is no baseline at all
# ---------------------------------------------------------------------------

def test_strict_snapshot_returns_none_on_truncation(tmp_path):
    root = _workspace(tmp_path)
    for i in range(12):
        (root / f"f{i}.txt").write_text("x", encoding="utf-8")
    partial = fs.snapshot_tree_files([root], strict=True, max_entries=2)
    assert partial is None
    legacy = fs.snapshot_tree_files([root], max_entries=2)
    assert isinstance(legacy, dict) and 0 < len(legacy) < 12


def test_a_truncated_baseline_yields_no_diff(tmp_path):
    root = _workspace(tmp_path)
    _seed_trash_debris(root)
    for i in range(12):
        (root / f"f{i}.txt").write_text("x", encoding="utf-8")
    got = gt.collect_artifacts(
        root, None, fs.snapshot_tree_files([root], strict=True),
        round_writes=[], allow_diff=True)
    assert got == [], got


def test_a_partial_before_no_longer_invents_phantoms(tmp_path):
    """The old behaviour: partial before + full after = 1500+ fake 'new' files."""
    root = _workspace(tmp_path)
    for i in range(30):
        (root / f"old_{i}.json").write_text("{}", encoding="utf-8")
    partial = fs.snapshot_tree_files([root], max_entries=3)   # legacy partial
    full = fs.snapshot_tree_files([root])
    # The legacy partial dict is exactly what strict mode now refuses to return.
    assert fs.snapshot_tree_files([root], strict=True,
                                   max_entries=3) is None
    # And the diff path is closed when the baseline is None.
    assert gt.collect_artifacts(root, None, full,
                                 round_writes=[], allow_diff=True) == []
    assert len(fs.diff_touched_files(partial, full)) > 20   # the old hazard


# ---------------------------------------------------------------------------
# Read-side / frontend: historical DB rows must not resurrect the debris
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("path", [
    "data/projects/_trash/20261002/a.json",
    "data/projects/_trash/20261002/b.svg",
    r"data\projects\_trash\run\c.svg",
    ".kairos/autocheckpoints/run-1/.manifest.json",
    ".kairos-deliverables.txt.tmp/x.json",
])
def test_internal_paths_are_refused_on_read(path):
    assert delivery.is_internal_artifact_path(path) is True


@pytest.mark.parametrize("path", [
    "skill-research.md", "report.md", "sub/answer.md", "config.json",
])
def test_root_level_paths_survive_the_read_filter(path):
    assert delivery.is_internal_artifact_path(path) is False


def test_sanitize_stored_artifacts_keeps_only_real_cards():
    raw = [
        {"path": "data/projects/_trash/x/a.json", "name": "a.json",
         "size": 2, "mime": "application/json"},
        {"path": "skill-research.md", "name": "skill-research.md",
         "size": 10, "mime": "text/markdown"},
        None, "not-a-dict", {"name": "no path"},
    ]
    out = delivery.sanitize_stored_artifacts(raw)
    assert [a["path"] for a in out] == ["skill-research.md"], out
    assert delivery.sanitize_stored_artifacts(None) == []
