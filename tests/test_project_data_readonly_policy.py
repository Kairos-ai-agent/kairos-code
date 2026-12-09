"""The project-level **data read-only** policy (the IM / WeChat bot's data档).

The requirement, verbatim from the user: a WeChat chatbot must not be able to
change *any* form of database data, must be able to query / view it, and must
still be able to turn what it read into md / Excel / PDF documents.

What is pinned here:

1. a read-only project **refuses** ``sqlcmd -Q "UPDATE ..."`` at the real
   execution path (``TerminalTool.execute``), through the real screen -- not by
   asserting on a helper;
2. a read-only project **allows** the same client to run a ``SELECT`` (the
   screen's ``DATA_GUARD_ALLOW`` line is the proof it reached the decision);
3. a project *without* the policy behaves exactly as before (the refusal is the
   pre-existing command allow-list, and the guard has no opinion);
4. the policy is per project: A being read-only does not constrain B, and a
   concurrent turn on B sees B's policy;
5. the **Coder lane** is constrained too (switching lanes is not an escape
   hatch) -- driven through ``KairosAgent._dispatch_tool_with_args``;
6. md / xlsx / pdf are really produced from a real (temporary) SQLite database,
   and the xlsx is read back by an independent reader;
7. Kairos' own persistence is untouched (messages and projects still save);
8. the pre-existing red lines and the default approval tier are unchanged;
9. the policy survives a restart (a fresh store reads the same answer), and the
   HTTP API can query and set it.

Offline throughout: no network, no real database, no real WeChat message.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import sqlite3
import zipfile
from pathlib import Path

import pytest

from kairos import data_guard
from kairos.data_guard import (
    classify_db_command,
    classify_sql_statement,
    deny_reason_for_command,
    mark_im_project,
    use_project,
)
from kairos.skeleton.general_tools import general_tools

# ---------------------------------------------------------------------------
# fixtures
# ---------------------------------------------------------------------------

READ_ONLY_PID = "aaaa1111"
OTHER_PID = "bbbb2222"


@pytest.fixture
def policy_home(tmp_path, monkeypatch):
    """A private data directory + a fresh store (never the developer's)."""
    data = tmp_path / "data"
    data.mkdir()
    monkeypatch.setenv("KAIROS_DATA_DIR", str(data))
    monkeypatch.delenv(data_guard.POLICY_ENV, raising=False)
    data_guard.reset_store()
    yield data
    data_guard.reset_store()


@pytest.fixture
def project_root(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    return root


@pytest.fixture
def sales_db(project_root):
    """A temporary SQLite database with data. Never a user database."""
    db = project_root / "sales.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE sales (region TEXT, qty INTEGER, amount REAL)")
    con.executemany("INSERT INTO sales VALUES (?, ?, ?)",
                    [("East", 12, 120.5), ("West", 7, 77.25),
                     ("North", 3, 31.0)])
    con.commit()
    con.close()
    return db


def _tools(root):
    return {t.name: t for t in general_tools(root)}


def _term(root):
    return _tools(root)["terminal"]


def _run(coro):
    return asyncio.run(coro)


async def _run_as(pid, tool, **kwargs):
    with use_project(pid):
        return await tool.execute(**kwargs)


def _call(pid, tool, **kwargs):
    """Sync wrapper around :func:`_run_as` for the non-async tests."""
    return _run(_run_as(pid, tool, **kwargs))


# ---------------------------------------------------------------------------
# (1) the hard refusal -- and the raw text it produces
# ---------------------------------------------------------------------------


def test_read_only_project_refuses_a_sql_update_at_the_real_execution_path(
        policy_home, project_root, caplog):
    """RED: `sqlcmd -Q "UPDATE ..."` under the read-only policy is refused.

    The call goes through ``TerminalTool.execute`` -- the same method the agent
    calls -- with the project bound the way both lanes bind it. The assertion
    is on the *refusal text the agent would read*, and on the log marker, so a
    screen that silently allowed the command could not pass this.
    """
    mark_im_project(READ_ONLY_PID)
    tool = _term(project_root)
    with caplog.at_level("INFO"):
        result = _call(READ_ONLY_PID, tool,
                       command='sqlcmd -S srv -Q "UPDATE sales SET qty=0"')
    raw = f"success={result.success} error={result.error}"
    assert result.success is False, raw
    assert "read-only data policy" in (result.error or ""), raw
    assert "read_only_data=true" in (result.error or ""), raw
    assert "UPDATE is a write statement" in (result.error or ""), raw
    assert "gate=data-read-only" in (result.error or ""), raw
    assert any("DATA_GUARD_DENY" in r.message for r in caplog.records)


@pytest.mark.parametrize("command,needle", [
    ('sqlcmd -S srv -Q "DELETE FROM sales"', "DELETE"),
    ('sqlcmd -S srv -Q "DROP TABLE sales"', "DROP"),
    ('sqlcmd -S srv -Q "TRUNCATE TABLE sales"', "TRUNCATE"),
    ('sqlcmd -S srv -Q "INSERT INTO sales VALUES (1,2,3)"', "INSERT"),
    ('sqlcmd -S srv -Q "ALTER TABLE sales ADD COLUMN x INT"', "ALTER"),
    ('osql -Q "UPDATE sales SET qty=1"', "UPDATE"),
    ('sqlcmd -S srv -Q "EXEC sp_executesql N\'DROP TABLE sales\'"', "EXEC"),
    ('sqlcmd -S srv -Q "GRANT SELECT ON sales TO public"', "GRANT"),
    ('sqlite3 sales.db "UPDATE sales SET qty=0"', "UPDATE"),
    ('mysql -u root -e "DELETE FROM sales"', "DELETE"),
    ('psql -c "DROP TABLE sales"', "DROP"),
    ('mongosh --eval "db.sales.drop()"', "drop"),
    ('redis-cli FLUSHALL', "FLUSHALL"),
    ('clickhouse-client -q "ALTER TABLE sales DELETE WHERE 1"', "ALTER"),
    ('Invoke-Sqlcmd -Query "UPDATE sales SET qty=1"', "UPDATE"),
    ('bcp sales out out.csv -c', "bcp"),
])
def test_every_write_shape_is_refused_not_asked(command, needle, policy_home):
    """A refusal (never an ASK) for every write shape, with the verb named."""
    mark_im_project(READ_ONLY_PID)
    reason = deny_reason_for_command(command, READ_ONLY_PID)
    assert reason, f"{command!r} was NOT refused"
    assert "read-only data policy" in reason
    assert needle.lower() in reason.lower(), reason


@pytest.mark.parametrize("command,needle", [
    ('sqlcmd -S srv -Q "SELECT * FROM sales"', "sqlcmd"),
    ('sqlcmd -S srv -Q "WITH t AS (SELECT 1 AS a) SELECT * FROM t"', "sqlcmd"),
    ('sqlcmd -Q "SHOW TABLES"', "sqlcmd"),
    ('psql -c "EXPLAIN SELECT 1"', "psql"),
    ('sqlite3 sales.db "PRAGMA table_info(sales)"', "sqlite3"),
    ('sqlite3 sales.db "SELECT region FROM sales"', "sqlite3"),
    ('mongo --eval "db.sales.find({})"', "mongo"),
    ('redis-cli --scan', "redis-cli"),
    ('clickhouse-client -q "SELECT count() FROM sales"', "clickhouse-client"),
    ('cqlsh -e "SELECT * FROM ks.t"', "cqlsh"),
])
def test_reads_are_allowed_and_logged(command, needle, policy_home, caplog):
    """ALLOW: the read reaches the next layer, and the ALLOW line is logged."""
    mark_im_project(READ_ONLY_PID)
    with caplog.at_level("INFO"):
        reason = deny_reason_for_command(command, READ_ONLY_PID)
    assert reason is None, f"{command!r} was refused: {reason}"
    allowed = [r.message for r in caplog.records if "DATA_GUARD_ALLOW" in r.message]
    assert allowed, f"no DATA_GUARD_ALLOW log for {command!r}"
    assert needle in allowed[0]


def test_script_files_are_undecidable_and_refused(policy_home):
    """A script the screen cannot read is refused, not guessed at."""
    mark_im_project(READ_ONLY_PID)
    for command in ('sqlcmd -S srv -i load.sql',
                    'psql -f dump.sql',
                    'sqlcmd -S srv @script.sql',
                    'sqlcmd -S srv < script.sql',
                    'sqlite3 sales.db'):
        reason = deny_reason_for_command(command, READ_ONLY_PID)
        assert reason, f"{command!r} was NOT refused"
        assert "undecidable" in reason or "script" in reason.lower(), reason


def test_sql_whitelist_arguments():
    """The per-verb reasoning, asserted directly (WHY each verb sits where)."""
    # WITH ... SELECT reads; WITH ... DELETE writes (PostgreSQL allows it).
    assert classify_sql_statement("WITH a AS (SELECT 1) SELECT * FROM a").kind == "read"
    assert classify_sql_statement("WITH a AS (SELECT 1) DELETE FROM t").kind == "write"
    # EXPLAIN is a plan; EXPLAIN ANALYZE executes.
    assert classify_sql_statement("EXPLAIN SELECT 1").kind == "read"
    assert classify_sql_statement("EXPLAIN ANALYZE SELECT 1").kind == "write"
    # PRAGMA without '=' reads; with '=' rewrites the file header.
    assert classify_sql_statement("PRAGMA table_info(t)").kind == "read"
    assert classify_sql_statement("PRAGMA journal_mode=WAL").kind == "write"
    # ANALYZE / VACUUM rewrite statistics or the file.
    assert classify_sql_statement("ANALYZE").kind == "write"
    assert classify_sql_statement("VACUUM").kind == "write"
    # SET changes state; refused (in Redis it changes data).
    assert classify_sql_statement("SET x = 1").kind == "write"
    # Multi-statement payloads are judged statement by statement.
    assert classify_sql_statement("SELECT 1; DROP TABLE t").kind == "write"
    # Unknown verbs fail closed.
    assert classify_sql_statement("frobnicate the database").kind == "undecidable"
    # ...and so does an empty one.
    assert classify_sql_statement("").kind == "undecidable"


def test_non_database_commands_have_no_opinion(policy_home):
    """The screen is scoped to database clients: `ls` is not its business."""
    mark_im_project(READ_ONLY_PID)
    for command in ("ls -la", "git status", "grep -rn sales .",
                    'python -c "print(1)"',
                    'python -c "print(\'mysql note\')"'):
        assert classify_db_command(command).kind == "none", command
        assert deny_reason_for_command(command, READ_ONLY_PID) is None, command


def test_wrapper_commands_are_unwrapped(policy_home):
    """`powershell -Command "Invoke-Sqlcmd ..."` is judged on what it runs."""
    mark_im_project(READ_ONLY_PID)
    assert "UPDATE" in (deny_reason_for_command(
        'powershell -Command "Invoke-Sqlcmd -Query \'UPDATE sales SET a=1\'"',
        READ_ONLY_PID) or "")
    assert deny_reason_for_command(
        'bash -lc \'sqlcmd -Q "SELECT 1"\'', READ_ONLY_PID) is None


# ---------------------------------------------------------------------------
# (3) a project without the policy behaves exactly as before
# ---------------------------------------------------------------------------


def test_project_without_the_policy_is_untouched(policy_home, project_root):
    """No policy => the guard has no opinion and logs nothing."""
    tool = _term(project_root)
    with use_project(OTHER_PID):
        result = _run(tool.execute(
            command='sqlcmd -S srv -Q "UPDATE sales SET qty=0"'))
    assert result.success is False
    # The refusal is the pre-existing allow-list, not the data policy.
    assert "not on the command allowlist" in (result.error or ""), result.error
    assert "read-only data policy" not in (result.error or "")


def test_unknown_project_defaults_to_off(policy_home):
    assert data_guard.is_data_read_only("nobody-has-heard-of-this") is False
    assert data_guard.is_data_read_only("") is False
    assert deny_reason_for_command('sqlcmd -Q "DROP TABLE t"', "unknown") is None


def test_env_switch_only_tightens(policy_home, monkeypatch):
    """KAIROS_DATA_READ_ONLY=1 forces the档 on; nothing turns it back off."""
    assert deny_reason_for_command('sqlcmd -Q "DROP TABLE t"', OTHER_PID) is None
    monkeypatch.setenv(data_guard.POLICY_ENV, "1")
    assert deny_reason_for_command('sqlcmd -Q "DROP TABLE t"', OTHER_PID) is not None
    monkeypatch.setenv(data_guard.POLICY_ENV, "0")
    assert deny_reason_for_command('sqlcmd -Q "DROP TABLE t"', OTHER_PID) is None


# ---------------------------------------------------------------------------
# (2)+(4) reads pass; projects are isolated
# ---------------------------------------------------------------------------


def test_the_screen_allows_a_read_without_touching_the_sandbox(
        policy_home, project_root, caplog):
    """A read passes the *screen*; the ordinary allow-list still decides.

    The point: the policy refused neither `SELECT` nor the command, so whatever
    happens next is the pre-existing behaviour, not the data档.
    """
    mark_im_project(READ_ONLY_PID)
    tool = _term(project_root)
    with caplog.at_level("INFO"):
        with use_project(READ_ONLY_PID):
            result = _run(tool.execute(
                command='sqlcmd -S srv -Q "SELECT * FROM sales"'))
    assert "read-only data policy" not in (result.error or "")
    assert any("DATA_GUARD_ALLOW" in r.message for r in caplog.records)
    # `sqlcmd` is not on the sandbox allow-list, so the sandbox says so.
    assert "not on the command allowlist" in (result.error or ""), result.error


def test_the_policy_is_per_project(policy_home, project_root):
    """A read-only project does not constrain its neighbour."""
    mark_im_project(READ_ONLY_PID)
    tool = _term(project_root)
    with use_project(OTHER_PID):
        other = _run(tool.execute(
            command='sqlcmd -S srv -Q "UPDATE sales SET qty=0"'))
    with use_project(READ_ONLY_PID):
        mine = _run(tool.execute(
            command='sqlcmd -S srv -Q "UPDATE sales SET qty=0"'))
    assert "read-only data policy" not in (other.error or "")
    assert "read-only data policy" in (mine.error or "")
    assert data_guard.is_data_read_only(READ_ONLY_PID) is True
    assert data_guard.is_data_read_only(OTHER_PID) is False


def test_concurrent_turns_on_two_projects_do_not_see_each_other(
        policy_home, project_root):
    """The binding is a ContextVar: two tasks, two policies, no bleed."""
    mark_im_project(READ_ONLY_PID)
    tool = _term(project_root)

    async def turn(pid, command):
        # A fresh task copies the context, exactly like a second request.
        return await asyncio.create_task(_run_as(pid, tool, command=command))

    async def both():
        return await asyncio.gather(
            turn(READ_ONLY_PID, 'sqlcmd -Q "DELETE FROM sales"'),
            turn(OTHER_PID, 'sqlcmd -Q "DELETE FROM sales"'),
        )

    mine, other = _run(both())
    assert "read-only data policy" in (mine.error or "")
    assert "read-only data policy" not in (other.error or "")


# ---------------------------------------------------------------------------
# (5) the Coder lane is constrained too
# ---------------------------------------------------------------------------


def _coder_agent(project_root, pid):
    """A real KairosAgent wired with a real TerminalTool, no model needed."""
    from kairos.agents.base import KairosAgent
    from kairos.core.message_bus import MessageBus
    from kairos.llm.base import LLMConfig
    from kairos.tools.terminal import TerminalTool

    agent = KairosAgent(
        agent_id=f"{pid}.coder", name="coder", role="coder",
        system_prompt="sys",
        llm_config=LLMConfig(provider="openai", model="test", api_key="sk-test"),
        message_bus=MessageBus(),
        tools=[TerminalTool(allowed_cwd=str(project_root))],
    )
    agent._current_project_id = pid
    return agent


def test_the_coder_lane_is_constrained_too(policy_home, project_root):
    """Switching to the Coder lane must not walk around the policy."""
    from kairos.llm.base import ToolCall

    mark_im_project(READ_ONLY_PID)
    agent = _coder_agent(project_root, READ_ONLY_PID)
    call = ToolCall(id="c1", name="terminal",
                    arguments={"command": 'sqlcmd -Q "UPDATE sales SET qty=0"'})
    result = _run(agent._dispatch_tool_with_args(call, None))
    assert result.success is False, result
    assert "read-only data policy" in (result.error or ""), result.error


def test_the_coder_lane_without_the_policy_is_untouched(policy_home,
                                                       project_root):
    from kairos.llm.base import ToolCall

    agent = _coder_agent(project_root, OTHER_PID)
    call = ToolCall(id="c1", name="terminal",
                    arguments={"command": 'sqlcmd -Q "UPDATE sales SET qty=0"'})
    result = _run(agent._dispatch_tool_with_args(call, None))
    assert "read-only data policy" not in (result.error or ""), result.error


def test_both_lanes_consult_the_same_module():
    """Structural: the two lanes bind the same policy, not a copy each."""
    repo = Path(__file__).resolve().parents[1]
    general = (repo / "kairos" / "skeleton" / "general_tools.py").read_text(
        encoding="utf-8")
    # The dispatch moved into the tools mixin part (base.py stays a facade).
    tools_part = (repo / "kairos" / "agents" / "agent_parts"
                  / "tools.py").read_text(encoding="utf-8")
    terminal = (repo / "kairos" / "tools" / "terminal.py").read_text(
        encoding="utf-8")
    assert "data_guard.use_project(project_id)" in general
    assert "data_guard.use_project(pid)" in tools_part
    assert "_data_guard_denial(command)" in terminal


# ---------------------------------------------------------------------------
# (6) md / xlsx / pdf really come out of a real database
# ---------------------------------------------------------------------------


def test_three_documents_are_really_produced_from_the_database(
        policy_home, project_root, sales_db):
    """A read-only project still builds md, xlsx and pdf from what it read."""
    mark_im_project(READ_ONLY_PID)
    tool = _tools(project_root)["make_document"]
    query = ("SELECT region, qty, amount FROM sales ORDER BY qty DESC")
    made = {}
    for fmt, name in (("md", "report.md"), ("xlsx", "report.xlsx"),
                      ("pdf", "report.pdf")):
        result = _call(READ_ONLY_PID, tool, path=name, format=fmt,
                         db=str(sales_db), query=query,
                         title="Sales by region")
        assert result.success, f"{fmt}: {result.error}"
        path = project_root / name
        assert path.is_file() and path.stat().st_size > 0
        made[fmt] = path

    # md: the table and the values are there.
    text = made["md"].read_text(encoding="utf-8")
    assert "# Sales by region" in text
    assert "| region | qty | amount |" in text
    assert "| East | 12 | 120.5 |" in text
    assert "SELECT region, qty, amount FROM sales" in text

    # xlsx: a real OOXML package -- zip magic, and the parts Excel needs.
    raw = made["xlsx"].read_bytes()
    assert raw[:4] == b"PK\x03\x04", raw[:8]
    with zipfile.ZipFile(made["xlsx"]) as z:
        names = set(z.namelist())
    assert {"[Content_Types].xml", "xl/workbook.xml",
            "xl/worksheets/sheet1.xml"} <= names, names

    # pdf: a real PDF -- header, trailer, and a page tree. The source note the
    # tool stamps on the page contains an em dash (U+2014, outside Latin-1), so
    # this one takes the embedded-font path; its text is read back through the
    # document's own /ToUnicode CMap rather than grepped out of raw bytes.
    from tests.test_pdf_cjk_font_embedding import pdf_text_layer

    pdf = made["pdf"].read_bytes()
    assert pdf.startswith(b"%PDF-"), pdf[:12]
    assert pdf.rstrip().endswith(b"%%EOF"), pdf[-16:]
    assert b"/Type /Page" in pdf and b"/Type /Catalog" in pdf
    text = pdf_text_layer(pdf)
    assert "Sales by region" in text, text
    assert "East" in text and "120.5" in text, text


def test_the_xlsx_is_readable_by_an_independent_reader(policy_home,
                                                       project_root, sales_db):
    """The strongest available check: a third-party library reads it back.

    ``openpyxl`` is used *only* as a verifier here -- it is not a Kairos
    dependency, which is exactly why ``kairos.docgen`` does not import it.
    """
    openpyxl = pytest.importorskip("openpyxl")
    mark_im_project(READ_ONLY_PID)
    tool = _tools(project_root)["make_document"]
    result = _call(READ_ONLY_PID, tool, path="x.xlsx", format="xlsx",
                     db=str(sales_db),
                     query="SELECT region, qty FROM sales ORDER BY qty DESC")
    assert result.success, result.error
    ws = openpyxl.load_workbook(project_root / "x.xlsx").active
    rows = [[c.value for c in row] for row in ws.iter_rows()]
    assert rows == [["region", "qty"], ["East", 12], ["West", 7],
                    ["North", 3]], rows
    # Numbers stay numbers (not text), which is what makes the sheet useful.
    assert isinstance(rows[1][1], int)


def test_make_document_refuses_to_run_a_write_statement(policy_home,
                                                        project_root, sales_db):
    """The document path uses the same whitelist: no write, ever."""
    mark_im_project(READ_ONLY_PID)
    tool = _tools(project_root)["make_document"]
    result = _call(READ_ONLY_PID, tool, path="evil.md", format="md",
                     db=str(sales_db), query="DELETE FROM sales")
    assert result.success is False
    assert "write statement" in (result.error or ""), result.error
    assert not (project_root / "evil.md").exists()
    # ...and the rows are still there, so nothing ran.
    con = sqlite3.connect(sales_db)
    try:
        assert con.execute("SELECT COUNT(*) FROM sales").fetchone()[0] == 3
    finally:
        con.close()


def test_make_document_writes_md_pdf_and_xlsx_from_inline_rows(
        policy_home, project_root):
    """The tool also takes rows directly (no database involved)."""
    tool = _tools(project_root)["make_document"]
    rows = [{"region": "East", "qty": 12}, {"region": "West", "qty": 7}]
    for fmt in ("md", "xlsx", "pdf"):
        result = _call(READ_ONLY_PID, tool, path=f"inline.{fmt}",
                         format=fmt, rows=rows, title="Inline")
        assert result.success, f"{fmt}: {result.error}"
        assert (project_root / f"inline.{fmt}").stat().st_size > 0


@pytest.mark.skipif(
    os.name != "nt", reason="needs the Windows CJK font set to embed a font")
def test_a_cjk_pdf_embeds_a_real_font_instead_of_replacing_characters(
        policy_home, project_root):
    """CJK in a PDF is now *drawn*, and the text layer can be read back.

    This replaces the earlier pin, which recorded the old limit honestly (base-14
    Helvetica substituted ``?`` and reported ``non_latin1_replaced``). The limit
    is gone, so the assertion is the stronger one: the characters are in the PDF.
    """
    from tests.test_pdf_cjk_font_embedding import pdf_text_layer

    tool = _tools(project_root)["make_document"]
    result = _call(READ_ONLY_PID, tool, path="cjk.pdf", format="pdf",
                     rows=[{"name": "北京", "qty": 1}], title="销量")
    assert result.success, result.error
    raw = (project_root / "cjk.pdf").read_bytes()
    # A real embedded font + a ToUnicode CMap: '?' substitution is gone.
    assert b"/FontFile2" in raw and b"/ToUnicode" in raw, raw[:200]
    assert "non_latin1_replaced" not in result.metadata, result.metadata
    text = pdf_text_layer(raw)
    assert "销量" in text and "北京" in text, text
    assert "?" not in text, text
    # The xlsx keeps the full text (and always did).
    x = _call(READ_ONLY_PID, tool, path="cjk.xlsx", format="xlsx",
                rows=[{"name": "北京", "qty": 1}])
    assert x.success
    with zipfile.ZipFile(project_root / "cjk.xlsx") as z:
        assert "北京" in z.read("xl/worksheets/sheet1.xml").decode("utf-8")


def test_the_document_writer_refuses_rather_than_writing_question_marks(
        policy_home, project_root, monkeypatch):
    """With no CJK font the PDF is refused, not degraded to '?'."""
    from kairos import docgen

    monkeypatch.setattr(docgen, "find_cjk_font", lambda *a, **k: None)
    tool = _tools(project_root)["make_document"]
    result = _call(READ_ONLY_PID, tool, path="cjk2.pdf", format="pdf",
                     rows=[{"name": "北京", "qty": 1}], title="销量")
    assert result.success is False, result
    assert docgen.PDF_FONT_ENV in (result.error or ""), result.error
    assert not (project_root / "cjk2.pdf").exists()


def test_the_document_writer_declares_the_one_third_party_import_it_uses():
    """Why the PDF dependency had to become *declared*, not accidental.

    The old pin here said "stdlib only" -- which was true, and was the reason a
    CJK PDF could not be written at all. The PDF path now uses ``fpdf2``, so the
    pin moves to where the real risk is: a library the source checkout happens to
    have but the frozen binary does not. ``openpyxl``/``pandas``/``reportlab``
    stay banned (none of them is declared or collected), and ``fpdf2`` must be in
    both metadata files *and* in the PyInstaller build.
    """
    repo = Path(__file__).resolve().parents[1]
    source = (repo / "kairos" / "docgen.py").read_text(encoding="utf-8")
    for banned in ("import openpyxl", "import reportlab", "import pandas"):
        assert banned not in source, banned
    assert "import zipfile" in source

    requirements = (repo / "requirements.txt").read_text(encoding="utf-8")
    build = (repo / "scripts" / "build_binary.py").read_text(encoding="utf-8")
    assert re.search(r"(?m)^fpdf2[><=]", requirements), requirements
    assert '"--collect-all", "fpdf"' in build, build


# ---------------------------------------------------------------------------
# (7) Kairos' own persistence is not affected
# ---------------------------------------------------------------------------


def test_kairos_own_persistence_works_under_the_policy(policy_home, tmp_path):
    """Messages and projects still save with a read-only project bound."""
    from kairos.core.message_bus import Message
    from kairos.core.orchestrator import Project
    from kairos.core.persistence import Persistence

    mark_im_project(READ_ONLY_PID)
    db = Persistence(tmp_path / "kairos.db")
    with use_project(READ_ONLY_PID):
        project = Project(READ_ONLY_PID, "wechat bot", "d",
                          tmp_path / "ws", db=db)
        project.workspace.mkdir(parents=True, exist_ok=True)
        db.save_project(project)
        db.save_message(Message(sender="user", receiver="a.coder",
                                topic="user.chat", content="hi",
                                metadata={"project_id": READ_ONLY_PID}))
        rows = db.load_projects(include_archived=True)
        got = db.load_messages(limit=10, project_id=READ_ONLY_PID)
    assert [r["id"] for r in rows] == [READ_ONLY_PID]
    assert [m["content"] for m in got] == ["hi"]


# ---------------------------------------------------------------------------
# (8) red lines and the default tier are untouched
# ---------------------------------------------------------------------------


def test_red_lines_still_fire_under_the_policy(policy_home, project_root):
    """A read-only project keeps every pre-existing refusal."""

    mark_im_project(READ_ONLY_PID)
    tool = _term(project_root)
    for command, needle in (("rm -rf /", "deny list"),
                            ("format C:", "deny list"),
                            ("shutdown /s", "deny list"),
                            ("dd if=/dev/zero of=/dev/sda", "deny")):
        with use_project(READ_ONLY_PID):
            result = _run(tool.execute(command=command))
        assert result.success is False, (command, result)
        assert needle in (result.error or "").lower() or \
            "blocked" in (result.error or "").lower(), (command, result.error)


def test_the_shipped_sets_are_unchanged():
    """The deny sets and the default approval tier are not touched by this."""
    from kairos.approval import DEFAULT_MODE, READ_ONLY_TOOLS, ApprovalMode
    from kairos.tools.terminal import TerminalTool

    assert DEFAULT_MODE is ApprovalMode.FULL_AUTO
    assert TerminalTool.ALWAYS_DENY_HEADS == {
        "rm", "del", "rd", "format", "mkfs", "dd", "shred",
        "powershell", "cmd", "reg", "sc", "bcdedit",
        "diskpart", "shutdown", "reboot", "sudo", "su"}
    assert TerminalTool.FULL_ACCESS_ALWAYS_DENY_HEADS == {
        "format", "mkfs", "diskpart", "shred", "bcdedit"}
    # The new tool is not silently blessed as read-only.
    assert "make_document" not in READ_ONLY_TOOLS


def test_the_new_tool_declares_only_read_and_write(tmp_path):
    from kairos.capabilities import Capability, resolve_capabilities
    from kairos.tools.make_document import MakeDocumentTool

    caps = resolve_capabilities("make_document", obj=MakeDocumentTool(tmp_path))
    assert caps == frozenset({Capability.READ_FILE, Capability.WRITE_FILE})


# ---------------------------------------------------------------------------
# (9) storage: survives a restart, and the API can read/write it
# ---------------------------------------------------------------------------


def test_the_policy_survives_a_restart(policy_home):
    """A fresh store (a restarted process) reads the same answer."""
    mark_im_project(READ_ONLY_PID, source="weixin")
    data_guard.reset_store()          # <- "restart"
    assert data_guard.is_data_read_only(READ_ONLY_PID) is True
    entry = data_guard.policy_for(READ_ONLY_PID)
    assert entry["stored"] is True and entry["source"] == "weixin"


def test_writing_the_same_policy_twice_is_idempotent(policy_home):
    store = data_guard.get_store()
    first = store.set(READ_ONLY_PID, True, source="im")
    for _ in range(3):
        store.set(READ_ONLY_PID, True, source="im")
    assert store.stored(READ_ONLY_PID) is True
    assert store.snapshot()[READ_ONLY_PID]["read_only_data"] is True
    assert first["read_only_data"] is True
    # And the file stays valid JSON with one entry.
    raw = json.loads(data_guard.policy_path().read_text(encoding="utf-8"))
    assert list(raw["projects"]) == [READ_ONLY_PID]


def test_the_sidecar_never_touches_the_project_database(policy_home, tmp_path):
    """Storage is additive: a sidecar file, not a schema change."""
    mark_im_project(READ_ONLY_PID)
    assert data_guard.policy_path().name == "project_data_policy.json"
    assert data_guard.policy_path().parent == policy_home
    assert data_guard.policy_path().is_file()
    # No .db anywhere from the policy layer.
    assert not list(policy_home.glob("*.db"))


def test_a_corrupt_policy_file_is_reported_not_swallowed(policy_home, caplog):
    """A broken file reads as 'no policies' and says so in the log."""
    data_guard.reset_store()
    data_guard.policy_path().write_text("{not json", encoding="utf-8")
    with caplog.at_level("WARNING"):
        assert data_guard.is_data_read_only(READ_ONLY_PID) is False
    assert any("DATA_GUARD_POLICY_UNREADABLE" in r.message
               for r in caplog.records), [r.message for r in caplog.records]


def test_an_operators_explicit_choice_survives_the_next_message(policy_home):
    """The IM entrance marks on *every* inbound message; that must not undo an
    operator's API opt-out a second later."""
    mark_im_project(READ_ONLY_PID, source="weixin")
    assert data_guard.is_data_read_only(READ_ONLY_PID) is True
    data_guard.set_read_only_data(READ_ONLY_PID, False, source="api")
    assert data_guard.is_data_read_only(READ_ONLY_PID) is False
    # ...the bot's next message arrives and the entrance marks again
    mark_im_project(READ_ONLY_PID, source="weixin")
    assert data_guard.is_data_read_only(READ_ONLY_PID) is False, "reverted"
    # Re-tightening stays possible deliberately
    mark_im_project(READ_ONLY_PID, source="weixin", force=True)
    assert data_guard.is_data_read_only(READ_ONLY_PID) is True


def test_the_http_api_queries_and_sets_the_policy(policy_home, tmp_path,
                                                  monkeypatch):
    """GET/PUT /api/projects/{id}/data_policy + the settings round-trip."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from api.routes import projects as projects_route
    from api.routes import projects_plan as projects_plan_route

    class _Orch:
        def get_project(self, pid):
            return type("P", (), {"id": pid, "metadata": {}, "runtime": None})()

    app = FastAPI()
    app.include_router(projects_route.router, prefix="/api/projects")
    # data_policy handlers live in projects_plan.py after the router split;
    # they use that module's own _orch, not the shim's. Patch both.
    monkeypatch.setattr(projects_route, "_orch", lambda: _Orch())
    monkeypatch.setattr(projects_plan_route, "_orch", lambda: _Orch())
    client = TestClient(app)

    got = client.get(f"/api/projects/{READ_ONLY_PID}/data_policy")
    assert got.status_code == 200
    assert got.json()["read_only_data"] is False

    put = client.put(f"/api/projects/{READ_ONLY_PID}/data_policy",
                     json={"read_only_data": True})
    assert put.status_code == 200
    assert put.json()["read_only_data"] is True

    settings = client.get(f"/api/projects/{READ_ONLY_PID}/settings")
    assert settings.status_code == 200
    assert settings.json()["read_only_data"] is True

    off = client.post(f"/api/projects/{READ_ONLY_PID}/settings",
                      json={"read_only_data": False})
    assert off.status_code == 200
    assert off.json()["read_only_data"] is False

    bad = client.put(f"/api/projects/{READ_ONLY_PID}/data_policy", json={})
    assert bad.status_code == 400


def test_the_im_entrances_mark_their_projects():
    """Structural: every IM entrance records the default at creation time."""
    repo = Path(__file__).resolve().parents[1]
    for rel, source in (("api/routes/weixin.py", "weixin"),
                        ("api/routes/wecom.py", "wecom"),
                        ("api/routes/im.py", "im")):
        text = (repo / rel).read_text(encoding="utf-8")
        assert 'mark_im_project(' in text, rel
        assert f'source="{source}"' in text, rel
