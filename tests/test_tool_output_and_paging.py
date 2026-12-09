"""R44: tool-surface fixes that make the model need fewer turns.

* ``terminal`` used to keep only the HEAD of a long output, so the failing
  assertion / compiler error / stack frame at the END was the part that got cut.
  It now keeps both ends and says how much was elided.
* ``grep`` and ``doc_read`` can be paged: the truncation marker reports the
  offset that continues where it stopped, instead of leaving "invent a narrower
  pattern" as the only way forward.
* ``doc_search`` exists as a tool at all — the FTS index over uploaded document
  content had been built, tested and unreachable.
"""
from __future__ import annotations

import pytest

from kairos.core.persistence import Persistence
from kairos.tools.doc_read import _truncate
from kairos.tools.doc_search import DocSearchTool
from kairos.tools.grep_tool import GrepTool
from kairos.tools.terminal import _head_tail


# ---------------------------------------------------------------------------
# terminal: keep both ends
# ---------------------------------------------------------------------------


def test_long_output_keeps_the_tail():
    body = "PASS test_%04d\n" % 0 + "".join(
        f"PASS test_{i:04d}\n" for i in range(1, 2000))
    body += "FAILED tests/test_core.py::test_last - AssertionError: 3 != 4\n"
    clipped = _head_tail(body, 2000)

    assert clipped.startswith("PASS test_0000")
    assert "AssertionError: 3 != 4" in clipped, "the failure line must survive"
    assert "middle elided" in clipped
    assert len(clipped) < len(body)


def test_short_output_is_untouched():
    assert _head_tail("ok\n", 2000) == "ok\n"


# ---------------------------------------------------------------------------
# grep: paging
# ---------------------------------------------------------------------------


@pytest.fixture()
def tree(tmp_path):
    for i in range(12):
        (tmp_path / f"f{i:02d}.py").write_text(
            f"MARKER = {i}\n", encoding="utf-8")
    return tmp_path


@pytest.mark.asyncio
async def test_grep_reports_the_offset_for_the_next_page(tree):
    first = await GrepTool(allowed_root=tree).execute(
        pattern="MARKER", max_results=5)
    assert first.success
    assert first.metadata["returned"] == 5
    assert first.metadata["total_matches"] == 12
    assert first.metadata["next_offset"] == 5
    assert "offset=5" in first.output

    second = await GrepTool(allowed_root=tree).execute(
        pattern="MARKER", max_results=5, offset=5)
    assert second.metadata["offset"] == 5
    assert second.metadata["returned"] == 5
    assert second.metadata["next_offset"] == 10
    # No match line appears on both pages (blank lines and the marker differ).
    first_lines = {ln for ln in first.output.splitlines() if ln.strip()}
    second_lines = {ln for ln in second.output.splitlines() if ln.strip()}
    shared = {ln for ln in first_lines & second_lines if not ln.startswith("[")}
    assert shared == set(), f"pages overlap: {shared}"


@pytest.mark.asyncio
async def test_grep_last_page_has_no_next_offset(tree):
    page = await GrepTool(allowed_root=tree).execute(
        pattern="MARKER", max_results=5, offset=10)
    assert page.metadata["returned"] == 2
    assert page.metadata["next_offset"] is None
    assert "truncated" not in page.output


# ---------------------------------------------------------------------------
# doc_read: paging
# ---------------------------------------------------------------------------


def test_doc_read_truncation_names_the_next_offset():
    text = "\n".join(f"line {i}" for i in range(500))
    shown, truncated, omitted, next_offset = _truncate(text, 500, offset=0)
    assert truncated and omitted > 0
    assert f"offset={next_offset}" in shown

    # Continuing from that offset resumes exactly where the page stopped.
    rest, _, _, _ = _truncate(text[next_offset:], 500, offset=next_offset)
    assert "line 0" not in rest


# ---------------------------------------------------------------------------
# doc_search: the index is reachable from a tool
# ---------------------------------------------------------------------------


@pytest.fixture()
def indexed_db(tmp_path):
    db = Persistence(tmp_path / "k.db")
    db.add_file(
        "f1", "p1", "spec.md", "text/markdown", 100,
        "# Spec\n\nThe retry budget is five attempts per request.\n"
        "Backoff doubles after each failure.\n",
    )
    db.add_file(
        "f2", "p1", "notes.md", "text/markdown", 100,
        "# Notes\n\nThe UI uses a dark theme by default.\n",
    )
    return db


@pytest.mark.asyncio
async def test_doc_search_finds_the_passage(indexed_db):
    tool = DocSearchTool(allowed_root=".", project_id="p1",
                         db_path=indexed_db.db_path)
    r = await tool.execute(query="retry budget")
    assert r.success, r.error
    assert "spec.md" in r.output
    # The snippet is centred on the matched terms and marks them with [...],
    # so the assertion is on the hit, not on the surrounding sentence.
    assert "[retry]" in r.output or "[budg" in r.output
    assert r.metadata["status"] == "ok"


@pytest.mark.asyncio
async def test_doc_search_does_not_cross_projects(indexed_db):
    tool = DocSearchTool(allowed_root=".", project_id="other",
                         db_path=indexed_db.db_path)
    r = await tool.execute(query="retry budget")
    assert r.success
    assert "five attempts" not in r.output
    assert r.metadata["hits"] == 0


@pytest.mark.asyncio
async def test_doc_search_explains_an_empty_index(tmp_path):
    tool = DocSearchTool(allowed_root=".", project_id="p1",
                         db_path=tmp_path / "missing.db")
    r = await tool.execute(query="anything")
    assert r.success
    assert "no document index yet" in r.output
    assert r.metadata["status"] == "empty-index"


@pytest.mark.asyncio
async def test_doc_search_rejects_an_empty_query(indexed_db):
    tool = DocSearchTool(allowed_root=".", project_id="p1",
                         db_path=indexed_db.db_path)
    r = await tool.execute(query="   ")
    assert r.success is False
    assert "query is required" in r.error
