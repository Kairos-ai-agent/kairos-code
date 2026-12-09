"""Read *outside* the workspace, and write *only* inside it -- pinned end to end.

The requirement, verbatim from the user: a WeChat / IM chatbot must be able to
read data that lives outside its own workspace (an ERP data directory, an
exported spreadsheet, a database on another drive) -- **deterministically**, and
not only when the blunt global ``fullAccess`` switch happens to be on.  And that
permission must not become a licence to write anywhere.

The design this file pins (``kairos/read_scope.py`` +
``kairos/tools/base.py::resolve_within_root``): the two questions are split.

* a **read** may cross the workspace boundary when the acting *project*'s read
  scope allows it (per-project, persisted in a sidecar, settable over HTTP);
* a **write** is confined to the workspace in every configuration short of full
  access -- the read scope grants writers nothing;
* the project's read-only *data*档 (``kairos.data_guard``) still refuses
  database writes **before** any of this is consulted;
* a project that is not an IM conversation -- i.e. every project that existed
  before this module -- behaves exactly as it did.

Everything here is offline and self-contained: no network, no real WeChat
message, no user file, no user database.  Every path is under ``tmp_path`` and
every database is a temporary SQLite file.

RED before the change: every test that drives a real read of an outside path
through a real tool fails on the pre-change tree (there, the fence refused
outright -- ``Path outside project directory``), which is exactly the failure
the user reported.  The two tests that assert a *refusal* pass before and after:
they pin what must never be given away.
"""
from __future__ import annotations

import asyncio
import sqlite3
import zipfile
from pathlib import Path

import pytest

from kairos import data_guard, read_scope
from kairos.data_guard import use_project
from kairos.read_scope import ALL_ROOTS
from kairos.skeleton.general_tools import general_tools

#: An IM / WeChat project (gets the read scope by default at the entrance).
IM_PID = "wxread0001"
#: A project that is *not* an IM conversation (never gets anything new).
PLAIN_PID = "plain00002"

OUTSIDE_CSV = "erp_orders.csv"


# --------------------------------------------------------------------------- fixtures


@pytest.fixture
def policy_home(tmp_path, monkeypatch):
    """A private data directory + fresh stores (never the developer's)."""
    data = tmp_path / "data"
    data.mkdir()
    monkeypatch.setenv("KAIROS_DATA_DIR", str(data))
    monkeypatch.delenv(data_guard.POLICY_ENV, raising=False)
    monkeypatch.delenv(read_scope.ENV_ROOTS, raising=False)
    monkeypatch.delenv("KAIROS_FULL_ACCESS", raising=False)
    data_guard.reset_store()
    read_scope.reset_store()
    yield data
    data_guard.reset_store()
    read_scope.reset_store()


@pytest.fixture
def workspace(tmp_path):
    root = tmp_path / "project" / "workspace"
    root.mkdir(parents=True)
    return root


@pytest.fixture
def outside(tmp_path):
    """工作区以外的数据目录 -- a stand-in for ``D:\\sg_erp``."""
    d = tmp_path / "outside_data"
    d.mkdir()
    (d / OUTSIDE_CSV).write_text("region,qty\nEast,42\nWest,7\n",
                                 encoding="utf-8")
    (d / "notes.txt").write_text("OUTSIDE-DATA\n", encoding="utf-8")
    return d


@pytest.fixture
def outside_db(outside):
    """A temporary SQLite database *outside* the workspace. Never a user db."""
    db = outside / "erp.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE sales (region TEXT, qty INTEGER)")
    con.executemany("INSERT INTO sales VALUES (?, ?)", [("East", 42),
                                                        ("West", 7)])
    con.commit()
    con.close()
    return db


def _no_full_access(monkeypatch):
    """Make the *global* switch provably off, so nothing here rides on it."""
    from kairos import access_control

    monkeypatch.delenv("KAIROS_FULL_ACCESS", raising=False)
    monkeypatch.setattr(access_control, "_settings_full_access", lambda: False)
    monkeypatch.setattr(
        "kairos.settings_store.get_store",
        lambda: type("S", (), {"get": staticmethod(
            lambda: type("V", (), {"fullAccess": False})())})())
    assert access_control.is_full_access() is False


def _tools(root):
    return {t.name: t for t in general_tools(root)}


def _run(coro):
    return asyncio.run(coro)


def _call(pid, tool, **kwargs):
    async def go():
        with use_project(pid):
            return await tool.execute(**kwargs)

    return _run(go())


# ---------------------------------------------------------------------------
# (1) the real entrance: api/routes/weixin.py -> run_chat_reply -> real tools
# ---------------------------------------------------------------------------


class _ScriptedClient:
    """A tool-capable model: replay ``calls``, then quote the tool results."""

    def __init__(self, *calls, answer: str = "done"):
        self._calls = list(calls)
        self.answer = answer
        self.turns = 0
        self.tool_outputs: list = []

    async def complete(self, messages, tools=None):
        self.turns += 1
        if self._calls:
            name, args = self._calls.pop(0)
            from kairos.llm.base import LLMResponse, ToolCall

            return LLMResponse(content="", model="fake", tool_calls=[
                ToolCall(id=f"c{self.turns}", name=name, arguments=args)])
        from kairos.llm.base import LLMResponse

        self.tool_outputs = [getattr(m, "content", "") for m in messages
                             if getattr(m, "role", "") == "tool"]
        return LLMResponse(content="TOOL OUT: " + " || ".join(self.tool_outputs),
                           model="fake", tool_calls=None)


class _FakeCoder:
    def __init__(self):
        self.calls: list = []

    async def chat(self, text, **kwargs):
        self.calls.append(text)
        return f"coder: {text}"


class _FakeProject:
    def __init__(self, root: Path, pid: str):
        self.id = pid
        self.name = "微信探针"
        self.workspace = root
        self.work_dir = str(root)
        self.coder = _FakeCoder()


class _FakeOrchestrator:
    def __init__(self, project):
        self._project = project
        self.message_bus = None
        self._db = None

    def get_project(self, pid):
        return self._project if pid == self._project.id else None

    def create_project(self, name, description, work_dir=""):
        return self._project

    def list_projects(self):
        return [self._project]


def _dispatch(project, monkeypatch, client):
    """The WeChat channel's own dispatch, with a scripted model."""
    import kairos.skeleton.service as svc
    from api.routes.weixin import make_dispatch
    from kairos.weixin_ilink import WeixinAccountStore

    store = WeixinAccountStore(Path(str(project.work_dir)).parent / "wx.db")
    _run(store.init())
    monkeypatch.setattr(svc, "default_tool_client", lambda: client)
    monkeypatch.setattr(svc, "load_chat_history", lambda *a, **k: [])
    return make_dispatch(_FakeOrchestrator(project), store)


def test_the_im_entrance_lets_its_bot_read_outside_its_workspace(
        policy_home, workspace, outside, monkeypatch):
    """GREEN (RED before the change): the raw external bytes reach the model.

    The call goes through ``api/routes/weixin.py``'s dispatch -> the general
    lane -> the lane's real ``file_read`` tool, with the project created by the
    entrance itself (so it carries the IM defaults).  The assertion is on the
    *raw tool output the model was handed*, not on a helper.
    """
    _no_full_access(monkeypatch)
    project = _FakeProject(workspace, IM_PID)
    client = _ScriptedClient(("file_read", {"path": str(outside / OUTSIDE_CSV)}),
                             answer="done")
    dispatch = _dispatch(project, monkeypatch, client)

    reply = _run(dispatch("acct", "chat", "随便聊聊，顺便看看我的数据"))

    raw = "\n".join(client.tool_outputs)
    assert "East,42" in raw, f"the external file body never reached the model:\n{raw}"
    assert "Path outside project directory" not in raw, raw
    assert "East,42" in reply, reply


def test_the_same_call_is_refused_for_a_project_without_the_scope(
        policy_home, workspace, outside, monkeypatch, caplog):
    """RED shape, pinned: no scope -> the historical refusal, unchanged.

    Driven through the *web* chat seam (``run_chat_reply``), which is the same
    general lane a non-IM project uses and which marks nothing: the read stays
    refused, exactly as on the pre-change tree.  (The WeChat entrance cannot be
    the vehicle for this: it marks the conversation it resolves, by design --
    see ``test_the_entrance_lets_its_bot_read_outside_its_workspace``.)
    """
    import kairos.skeleton.service as svc

    _no_full_access(monkeypatch)
    client = _ScriptedClient(("file_read", {"path": str(outside / OUTSIDE_CSV)}),
                             answer="done")

    with caplog.at_level("INFO"):
        _run(svc.run_chat_reply(
            kind="repo", root=workspace, message="随便聊聊，顺便看看我的数据",
            history=[], tool_client=client, project_id=PLAIN_PID))

    raw = "\n".join(client.tool_outputs)
    assert "Path outside project directory" in raw, raw
    assert "East,42" not in raw, raw
    # ...and the refusal is logged with a marker an operator can grep.
    assert any("READ_SCOPE_DENY" in r.message for r in caplog.records), \
        [r.message for r in caplog.records]


def test_the_entrance_marks_a_pre_existing_conversation_too(
        policy_home, workspace, outside, monkeypatch):
    """A project bound in the store *before* this default existed still gets it.

    The reported failure is a live bot whose project already exists: marking
    only at creation would leave it blind forever.
    """
    from kairos.weixin_ilink import WeixinAccountStore

    _no_full_access(monkeypatch)
    assert read_scope.read_scope_for("wxread-existing").enabled is False

    project = _FakeProject(workspace, "wxread-existing")
    store = WeixinAccountStore(policy_home / "wx.db")
    _run(store.init())
    _run(store.bind("acct", "chat", project.id))          # bound long ago

    import kairos.skeleton.service as svc
    from api.routes.weixin import make_dispatch

    monkeypatch.setattr(svc, "default_tool_client", lambda: _ScriptedClient(
        ("file_read", {"path": str(outside / "notes.txt")}), answer="ok"))
    monkeypatch.setattr(svc, "load_chat_history", lambda *a, **k: [])
    dispatch = make_dispatch(_FakeOrchestrator(project), store)

    _run(dispatch("acct", "chat", "随便聊聊"))

    scope = read_scope.read_scope_for("wxread-existing")
    assert scope.enabled is True and scope.source == "weixin", scope


# ---------------------------------------------------------------------------
# (2) a write outside the workspace stays refused -- read scope grants nothing
# ---------------------------------------------------------------------------


def test_an_outside_write_is_refused_even_though_the_read_is_allowed(
        policy_home, workspace, outside, monkeypatch, caplog):
    """The whole point of the split: reads widen, writes do not."""
    _no_full_access(monkeypatch)
    read_scope.mark_im_project(IM_PID)
    by = _tools(workspace)
    target = outside / "written_by_bot.txt"

    with caplog.at_level("INFO"):
        read = _call(IM_PID, by["file_read"], path=str(outside / OUTSIDE_CSV))
        write = _call(IM_PID, by["file_write"], path=str(target), content="W\n")

    assert read.success, read.error
    assert write.success is False, write
    assert "Path outside project directory" in (write.error or ""), write.error
    # The refusal says *which* intent the fence refused (the message itself is
    # byte-for-byte the historical one; the intent is in the log).
    denies = [r.message for r in caplog.records if "PATH_FENCE_DENY" in r.message]
    assert any("intent=write" in m for m in denies), denies
    assert not target.exists()


@pytest.mark.parametrize("tool", ["file_edit_replace", "multi_edit"])
def test_every_writer_keeps_the_workspace_as_its_only_root(
        tool, policy_home, workspace, outside, monkeypatch):
    """Editors too -- not just ``file_write``."""
    _no_full_access(monkeypatch)
    read_scope.mark_im_project(IM_PID)
    target = str(outside / "notes.txt")
    edit = {"path": target, "old_text": "OUTSIDE", "new_text": "CHANGED"}
    args = edit if tool == "file_edit_replace" else {"edits": [edit]}
    result = _call(IM_PID, _tools(workspace)[tool], **args)
    assert result.success is False, result
    assert "Path outside project directory" in (result.error or ""), result.error
    assert (outside / "notes.txt").read_text(encoding="utf-8") == "OUTSIDE-DATA\n"


def test_a_write_still_works_inside_the_workspace(policy_home, workspace,
                                                  monkeypatch):
    """The scope must not have broken the ordinary in-workspace write."""
    _no_full_access(monkeypatch)
    read_scope.mark_im_project(IM_PID)
    result = _call(IM_PID, _tools(workspace)["file_write"], path="out.txt",
                   content="inside\n")
    assert result.success, result.error
    assert (workspace / "out.txt").read_text(encoding="utf-8") == "inside\n"


# ---------------------------------------------------------------------------
# (3) the database write is still refused by the read-only data档
# ---------------------------------------------------------------------------


def test_a_database_write_is_still_refused_by_the_data_policy(
        policy_home, workspace, outside_db, monkeypatch, caplog):
    """``read_only_data`` is consulted *before* the read scope, unchanged."""
    _no_full_access(monkeypatch)
    # The IM entrance marks both defaults; do it the way the entrance does.
    data_guard.mark_im_project(IM_PID, source="weixin")
    read_scope.mark_im_project(IM_PID, source="weixin")
    tool = _tools(workspace)["terminal"]

    with caplog.at_level("INFO"):
        with use_project(IM_PID):
            result = _run(tool.execute(
                command=f'sqlite3 {outside_db} "UPDATE sales SET qty=0"'))

    assert result.success is False, result
    assert "read-only data policy" in (result.error or ""), result.error
    assert "UPDATE is a write statement" in (result.error or ""), result.error
    assert any("DATA_GUARD_DENY" in r.message for r in caplog.records)
    con = sqlite3.connect(outside_db)
    try:
        assert con.execute("SELECT COUNT(*) FROM sales").fetchone()[0] == 2
    finally:
        con.close()


def test_a_database_read_outside_the_workspace_is_allowed(
        policy_home, workspace, outside_db, monkeypatch, caplog):
    """Read the outside database, build a document inside the workspace.

    The read half of ``make_document`` is a *read* (the db may be external);
    the write half is a *write* (the document stays in the workspace).
    """
    _no_full_access(monkeypatch)
    data_guard.mark_im_project(IM_PID, source="weixin")
    read_scope.mark_im_project(IM_PID, source="weixin")
    tool = _tools(workspace)["make_document"]

    with caplog.at_level("INFO"):
        result = _call(IM_PID, tool, path="report.xlsx", format="xlsx",
                       db=str(outside_db),
                       query="SELECT region, qty FROM sales ORDER BY qty DESC")

    assert result.success, result.error
    raw = (workspace / "report.xlsx").read_bytes()
    assert raw[:4] == b"PK\x03\x04", raw[:8]
    with zipfile.ZipFile(workspace / "report.xlsx") as z:
        sheet = z.read("xl/worksheets/sheet1.xml").decode("utf-8")
    assert "East" in sheet and "42" in sheet, sheet[:400]
    assert any("READ_SCOPE_ALLOW" in r.message for r in caplog.records)

    # ...while the document itself cannot be written outside the workspace.
    refused = _call(IM_PID, tool, path=str(workspace.parent / "escaped.xlsx"),
                    format="xlsx", rows=[{"a": 1}])
    assert refused.success is False, refused
    assert not (workspace.parent / "escaped.xlsx").exists()


# ---------------------------------------------------------------------------
# (4) a non-IM project is byte-for-byte what it was
# ---------------------------------------------------------------------------


def test_a_project_without_the_scope_behaves_exactly_as_before(
        policy_home, workspace, outside, caplog):
    """No entry + no env => the fence refuses, and the scope says why."""
    by = _tools(workspace)
    with caplog.at_level("INFO"):
        read = _call(PLAIN_PID, by["file_read"], path=str(outside / "notes.txt"))
        write = _call(PLAIN_PID, by["file_write"],
                      path=str(outside / "nope.txt"), content="x\n")
        terminal = _call(PLAIN_PID, by["terminal"],
                         command=f"grep OUTSIDE {outside / 'notes.txt'}")

    assert read.success is False and "Path outside project directory" in read.error
    assert write.success is False and "Path outside project directory" in write.error
    assert terminal.success is False, terminal
    assert "outside the project directory" in (terminal.error or ""), terminal.error
    # The decisions are logged (grep-able), and no policy file was created.
    assert any("READ_SCOPE_DENY" in r.message for r in caplog.records)
    assert read_scope.scope_path().exists() is False
    assert data_guard.policy_path().exists() is False


def test_an_unknown_or_empty_project_is_off(policy_home):
    assert read_scope.read_scope_for("nobody-has-heard-of-this").enabled is False
    assert read_scope.read_scope_for("").enabled is False
    assert read_scope.allows_read("C:/anywhere/x.txt", "") is False


# ---------------------------------------------------------------------------
# (5) per-project isolation + the contextvar binding
# ---------------------------------------------------------------------------


def test_one_projects_scope_does_not_reach_another(
        policy_home, workspace, outside, tmp_path, monkeypatch):
    """A may read outside; B may not -- and vice versa."""
    _no_full_access(monkeypatch)
    other_ws = tmp_path / "other" / "workspace"
    other_ws.mkdir(parents=True)
    read_scope.mark_im_project(IM_PID)

    a = _call(IM_PID, _tools(workspace)["file_read"],
              path=str(outside / "notes.txt"))
    b = _call(PLAIN_PID, _tools(other_ws)["file_read"],
              path=str(outside / "notes.txt"))
    assert a.success, a.error
    assert b.success is False and "Path outside project directory" in b.error

    # ...and the same tool instance flips on the bound project alone.
    narrow = tmp_path / "narrow"
    narrow.mkdir()
    read_scope.set_read_scope(PLAIN_PID, read_external=True, roots=[str(narrow)],
                              source="test")
    tool = _tools(workspace)["file_read"]
    allowed = _call(PLAIN_PID, tool, path=str(narrow / "missing.txt"))
    denied = _call(PLAIN_PID, tool, path=str(outside / "notes.txt"))
    # (a missing file inside the allowed root is "not found", not "outside")
    assert "outside" not in (allowed.error or "").lower(), allowed.error
    assert "Path outside project directory" in (denied.error or ""), denied.error


def test_concurrent_turns_on_two_projects_do_not_see_each_other(
        policy_home, workspace, outside):
    """The binding is a ContextVar: two tasks, two scopes, no bleed."""
    read_scope.mark_im_project(IM_PID)
    tool = _tools(workspace)["file_read"]

    async def turn(pid):
        with use_project(pid):
            return await asyncio.create_task(tool.execute(
                path=str(outside / "notes.txt")))

    async def both():
        return await asyncio.gather(turn(IM_PID), turn(PLAIN_PID))

    mine, other = _run(both())
    assert mine.success is True, mine.error
    assert other.success is False, other


# ---------------------------------------------------------------------------
# (6) the Coder lane is constrained too -- switching lanes is not an escape
# ---------------------------------------------------------------------------


def _coder_agent(workspace, pid):
    from kairos.agents.base import KairosAgent
    from kairos.core.message_bus import MessageBus
    from kairos.llm.base import LLMConfig
    from kairos.tools.file_edit import FileEditTool
    from kairos.tools.file_read import FileReadTool

    agent = KairosAgent(
        agent_id=f"{pid}.coder", name="coder", role="coder",
        system_prompt="sys",
        llm_config=LLMConfig(provider="openai", model="test", api_key="sk-test"),
        message_bus=MessageBus(),
        tools=[FileReadTool(allowed_root=str(workspace)),
               FileEditTool(allowed_root=str(workspace))],
    )
    agent._current_project_id = pid
    return agent


def test_the_coder_lane_reads_outside_and_still_cannot_write_outside(
        policy_home, workspace, outside, monkeypatch):
    """Both lanes bind the same policy; the Coder cannot be the way around it."""
    from kairos.llm.base import ToolCall

    _no_full_access(monkeypatch)
    read_scope.mark_im_project(IM_PID)
    agent = _coder_agent(workspace, IM_PID)
    target = outside / "coder_wrote.txt"

    read = _run(agent._dispatch_tool_with_args(
        ToolCall(id="c1", name="file_read",
                 arguments={"path": str(outside / "notes.txt")}), None))
    write = _run(agent._dispatch_tool_with_args(
        ToolCall(id="c2", name="file_write",
                 arguments={"path": str(target), "content": "W\n"}), None))

    assert read.success is True, read.error
    assert "OUTSIDE-DATA" in read.output, read.output
    assert write.success is False, write
    assert "Path outside project directory" in (write.error or ""), write.error
    assert not target.exists()


def test_the_coder_lane_without_the_scope_is_untouched(policy_home, workspace,
                                                      outside, monkeypatch):
    from kairos.llm.base import ToolCall

    _no_full_access(monkeypatch)
    agent = _coder_agent(workspace, PLAIN_PID)
    result = _run(agent._dispatch_tool_with_args(
        ToolCall(id="c1", name="file_read",
                 arguments={"path": str(outside / "notes.txt")}), None))
    assert result.success is False, result
    assert "Path outside project directory" in (result.error or ""), result.error


def test_both_lanes_consult_the_same_module():
    """Structural: neither lane carries a private copy of the policy."""
    repo = Path(__file__).resolve().parents[1]
    general = (repo / "kairos" / "skeleton" / "general_tools.py").read_text(
        encoding="utf-8")
    # The dispatch moved into the tools mixin part (base.py stays a facade).
    tools_part = (repo / "kairos" / "agents" / "agent_parts"
                  / "tools.py").read_text(encoding="utf-8")
    fence = (repo / "kairos" / "tools" / "base.py").read_text(encoding="utf-8")
    assert "data_guard.use_project(project_id)" in general
    assert "data_guard.use_project(pid)" in tools_part
    # The fence is the single consult point, and it asks read_scope only for a
    # read intent -- a write is never widened here.
    assert "read_scope.allows_read" in fence
    assert 'intent == INTENT_READ and _read_scope_permitted' in fence or \
        "intent == INTENT_READ and _read_scope_permits" in fence


def test_the_intent_default_is_the_narrow_one():
    """A tool that declares nothing must not gain reach by omission."""
    from kairos.tools.base import BaseTool, INTENT_READ, INTENT_WRITE

    assert BaseTool.path_intent == INTENT_WRITE
    assert INTENT_READ != INTENT_WRITE


@pytest.mark.parametrize("tool_name", [
    "file_read", "doc_read", "xlsx_read", "data_analyze", "grep", "find",
])
def test_the_readers_declare_the_read_intent(tool_name, workspace):
    from kairos.tools.base import INTENT_READ

    assert _tools(workspace)[tool_name].path_intent == INTENT_READ


@pytest.mark.parametrize("tool_name", [
    "file_write", "file_edit_replace", "multi_edit", "terminal",
])
def test_the_writers_keep_the_write_intent(tool_name, workspace):
    from kairos.tools.base import INTENT_WRITE

    assert _tools(workspace)[tool_name].path_intent == INTENT_WRITE


# ---------------------------------------------------------------------------
# (7) the terminal classifies itself: read-only heads only
# ---------------------------------------------------------------------------


def test_a_read_only_head_may_read_outside_but_a_writer_head_may_not(
        policy_home, workspace, outside, monkeypatch, caplog):
    _no_full_access(monkeypatch)
    read_scope.mark_im_project(IM_PID)
    terminal = _tools(workspace)["terminal"]

    with caplog.at_level("INFO"):
        read = _call(IM_PID, terminal,
                     command=f"grep East {outside / OUTSIDE_CSV}")
    assert read.success is True, read.error
    assert "East,42" in read.output, read.output
    assert any("READ_SCOPE_ALLOW" in r.message for r in caplog.records)

    # ``git`` is on the allow-list but is NOT a read-only head: it stays fenced.
    other = _call(IM_PID, terminal, command=f"git status {outside}")
    assert other.success is False, other
    assert "outside the project directory" in (other.error or ""), other.error


def test_the_terminal_read_head_set_holds_only_write_impossible_heads(workspace):
    """``find`` / ``rg`` / ``sort`` must not be in it (they can write/execute)."""
    from kairos.tools.terminal import TerminalTool

    assert TerminalTool.READ_ONLY_HEADS <= set(TerminalTool.ALLOWED_COMMANDS)
    for banned in ("find", "rg", "sort", "awk", "sed", "cat", "xargs", "sh",
                   "bash", "python", "tee", "cp", "mv", "rm"):
        assert banned not in TerminalTool.READ_ONLY_HEADS, banned


# ---------------------------------------------------------------------------
# (8) the global switch keeps working, and the policy is per project
# ---------------------------------------------------------------------------


def test_full_access_still_lifts_everything(policy_home, workspace, outside,
                                            monkeypatch):
    """The pre-existing global switch is untouched -- it still widens writes."""
    monkeypatch.setenv("KAIROS_FULL_ACCESS", "1")
    target = outside / "via_full_access.txt"
    write = _call(PLAIN_PID, _tools(workspace)["file_write"],
                  path=str(target), content="W\n")
    assert write.success is True, write.error
    assert target.exists()


def test_the_env_knob_is_the_process_default_and_an_explicit_entry_wins(
        policy_home, workspace, outside, monkeypatch):
    """``KAIROS_READ_ROOTS`` covers projects with no entry; an entry overrides."""
    from kairos import access_control

    monkeypatch.setenv(read_scope.ENV_ROOTS, ALL_ROOTS)
    monkeypatch.setattr(access_control, "_settings_full_access", lambda: False)
    monkeypatch.setattr(
        "kairos.settings_store.get_store",
        lambda: type("S", (), {"get": staticmethod(
            lambda: type("V", (), {"fullAccess": False})())})())
    monkeypatch.delenv("KAIROS_FULL_ACCESS", raising=False)

    read = _call(PLAIN_PID, _tools(workspace)["file_read"],
                 path=str(outside / "notes.txt"))
    assert read.success is True, read.error
    assert read_scope.scope_path().exists() is False      # env only, no file

    # An explicit per-project entry (here: off) always wins over the env.
    read_scope.set_read_scope(PLAIN_PID, read_external=False, source="test")
    denied = _call(PLAIN_PID, _tools(workspace)["file_read"],
                   path=str(outside / "notes.txt"))
    assert denied.success is False, denied
    assert "Path outside project directory" in (denied.error or ""), denied.error

    # A named root list is honoured, and anything else is refused.
    narrowed = read_scope.set_read_scope(
        PLAIN_PID, read_external=True, roots=[str(outside)], source="test")
    assert narrowed["roots"] == [str(outside.resolve())], narrowed
    assert _call(PLAIN_PID, _tools(workspace)["file_read"],
                 path=str(outside / "notes.txt")).success is True
    assert _call(PLAIN_PID, _tools(workspace)["file_read"],
                 path=str(policy_home / "x.txt")).success is False


# ---------------------------------------------------------------------------
# (9) storage + the HTTP API
# ---------------------------------------------------------------------------


def test_the_scope_survives_a_restart(policy_home):
    read_scope.mark_im_project(IM_PID, source="weixin")
    read_scope.reset_store()                    # <- "restart"
    assert read_scope.read_scope_for(IM_PID).enabled is True
    scope = read_scope.scope_view(IM_PID)
    assert scope["read_external"] is True and scope["source"] == "weixin"
    assert scope["explicit"] is True


def test_writing_the_same_scope_twice_is_idempotent(policy_home):
    store = read_scope.get_store()
    store.set(IM_PID, read_external=True, roots=[ALL_ROOTS], source="test")
    for _ in range(3):
        store.set(IM_PID, read_external=True, roots=[ALL_ROOTS], source="test")
    assert store.stored(IM_PID)["read_external"] is True
    raw = read_scope.scope_path().read_text(encoding="utf-8")
    assert list(__import__("json").loads(raw)["projects"]) == [IM_PID]


def test_an_operators_explicit_choice_survives_the_next_message(policy_home):
    """The entrance marks on every inbound message; that must not undo a choice."""
    read_scope.mark_im_project(IM_PID, source="weixin")
    read_scope.set_read_scope(IM_PID, read_external=False, source="api")
    read_scope.mark_im_project(IM_PID, source="weixin")
    assert read_scope.read_scope_for(IM_PID).enabled is False, "reverted"
    read_scope.mark_im_project(IM_PID, source="weixin", force=True)
    assert read_scope.read_scope_for(IM_PID).enabled is True


def test_a_corrupt_scope_file_is_reported_not_swallowed(policy_home, caplog):
    read_scope.reset_store()
    read_scope.scope_path().write_text("{not json", encoding="utf-8")
    with caplog.at_level("WARNING"):
        assert read_scope.read_scope_for(IM_PID).enabled is False
        assert read_scope.allows_read("/anywhere/x", IM_PID) is False
    assert any("READ_SCOPE_UNREADABLE" in r.message for r in caplog.records), \
        [r.message for r in caplog.records]


def test_the_sidecar_never_touches_the_project_database(policy_home):
    read_scope.mark_im_project(IM_PID)
    assert read_scope.scope_path().name == "project_read_scope.json"
    assert read_scope.scope_path().parent == policy_home
    assert not list(policy_home.glob("*.db"))


def test_the_http_api_queries_and_sets_the_scope(policy_home, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from api.routes import projects as projects_route
    from api.routes import projects_plan as projects_plan_route

    class _Orch:
        def get_project(self, pid):
            if pid != IM_PID:
                return None
            return type("P", (), {"id": pid, "metadata": {}, "runtime": None})()
        def list_projects(self):
            return []

    app = FastAPI()
    app.include_router(projects_route.router, prefix="/api/projects")
    # read_scope handlers live in projects_plan.py after the router split;
    # they use that module's own _orch, not the shim's. Patch both.
    monkeypatch.setattr(projects_route, "_orch", lambda: _Orch())
    monkeypatch.setattr(projects_plan_route, "_orch", lambda: _Orch())
    client = TestClient(app)

    got = client.get(f"/api/projects/{IM_PID}/read_scope")
    assert got.status_code == 200
    assert got.json()["read_external"] is False       # unknown project: off
    assert got.json()["roots"] == []

    put = client.put(f"/api/projects/{IM_PID}/read_scope",
                     json={"read_external": True, "roots": ["*"]})
    assert put.status_code == 200
    assert put.json()["read_external"] is True
    assert put.json()["roots"] == ["*"]
    assert put.json()["all_paths"] is True

    named = client.put(f"/api/projects/{IM_PID}/read_scope",
                       json={"read_external": True, "roots": [str(policy_home)]})
    assert named.json()["roots"] == [str(policy_home.resolve())]

    off = client.put(f"/api/projects/{IM_PID}/read_scope",
                     json={"read_external": False})
    assert off.json()["read_external"] is False and off.json()["roots"] == []

    bad = client.put(f"/api/projects/{IM_PID}/read_scope", json={})
    assert bad.status_code == 400

    missing = client.get("/api/projects/does-not-exist/read_scope")
    assert missing.status_code == 404

    # The settings endpoint accepts it too (and does not clear the other key).
    on = client.post(f"/api/projects/{IM_PID}/settings",
                     json={"read_external": True, "roots": ["*"]})
    assert on.status_code == 200 and on.json()["read_scope"]["read_external"] is True
    keep = client.post(f"/api/projects/{IM_PID}/settings",
                       json={"read_external": False})
    assert keep.json()["read_scope"]["read_external"] is False
    again = client.post(f"/api/projects/{IM_PID}/settings",
                        json={"read_external": True})
    assert again.json()["read_scope"]["read_external"] is True
    settings = client.get(f"/api/projects/{IM_PID}/settings")
    assert settings.status_code == 200
    assert settings.json()["read_scope"]["read_external"] is True


def test_the_im_entrances_mark_the_read_scope_too():
    """Structural: every IM entrance records the default, per message."""
    repo = Path(__file__).resolve().parents[1]
    for rel, source in (("api/routes/weixin.py", "weixin"),
                        ("api/routes/wecom.py", "wecom"),
                        ("api/routes/im.py", "im")):
        text = (repo / rel).read_text(encoding="utf-8")
        assert "read_scope.mark_im_project(" in text, rel
        assert f'source="{source}"' in text, rel


# ---------------------------------------------------------------------------
# (10) the ordinary, in-workspace behaviour is not disturbed
# ---------------------------------------------------------------------------


def test_in_workspace_reads_and_writes_are_unchanged(policy_home, workspace,
                                                     monkeypatch):
    _no_full_access(monkeypatch)
    read_scope.mark_im_project(IM_PID)
    (workspace / "note.txt").write_text("hello-inside\n", encoding="utf-8")
    by = _tools(workspace)

    read = _call(IM_PID, by["file_read"], path="note.txt")
    listing = _call(IM_PID, by["file_read"], path=".")
    grep = _call(IM_PID, by["grep"], pattern="hello-inside", path=".")
    write = _call(IM_PID, by["file_write"], path="second.txt", content="2\n")

    assert read.success and "hello-inside" in read.output
    assert listing.success and "note.txt" in listing.output
    assert grep.success and "note.txt" in grep.output
    assert write.success and (workspace / "second.txt").exists()


def test_the_outside_refusal_keeps_its_historical_wording(policy_home,
                                                          workspace, outside,
                                                          monkeypatch):
    """Callers match on the old text; the suffix is additive."""
    _no_full_access(monkeypatch)
    result = _call(PLAIN_PID, _tools(workspace)["file_read"],
                   path=str(outside / "notes.txt"))
    assert (result.error or "").startswith(
        "Path outside project directory: "), result.error
    assert (result.error or "").rstrip().endswith(
        str((outside / "notes.txt").resolve())), result.error


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(pytest.main([__file__, "-q"]))
