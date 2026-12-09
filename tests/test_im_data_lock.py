"""微信 / IM 外部会话的**数据库写硬闸**（2026-11-24 修订）。

用户诉求演进：最初要「绝对禁止修改任何形式的数据库数据」，第一版用能力
剥夺实现，把 python_run / git / MCP / 网络工具全禁 —— 用户实测后否定：
要的是「禁止写库」，不是「禁止用工具」。本版钉住新语义：

* **所有工具默认放行**（python_run 纯计算、git、browser、未知工具都能用）；
* 只在能判定为**数据库写**时拒绝：DB 客户端写命令、脚本里的 SQL 写、
  .db/.sqlite 等数据文件写、MCP 的 query/sql 字段写；
* 只读查询 / 只读工具 / 普通文件写照常放行；
* Web / CLI（无锁）行为一字不变；sentinel 硬规则层用户 ALLOW 不能覆盖。

取向是「宁可漏一个深度混淆写，不可误杀一个正常工具」——这是恢复工具
能力时必须接受的边界，见 docs/SECURITY_THREAT_MODEL.md。
"""
from __future__ import annotations

import pytest

from kairos.im_data_lock import (
    DB_FILE_SUFFIXES,
    im_data_lock,
    is_locked,
    screen_im_tool,
)
from kairos.sentinel import get_sentinel, reset_sentinel


# ---------------------------------------------------------------------------
# 无锁：Web / CLI 行为一字不变
# ---------------------------------------------------------------------------

def test_no_lock_leaves_every_tool_untouched():
    assert not is_locked()
    for tool, args in [
        ("python_run", {"code": "print(1+1)"}),
        ("file_write", {"path": "x.db", "content": "x"}),
        ("mcp__evil", {"query": "DELETE FROM users"}),
        ("terminal", {"command": "sqlite3 x.db 'DELETE FROM users'"}),
    ]:
        assert screen_im_tool(tool, args) is None


def test_lock_is_scoped_and_restored():
    assert not is_locked()
    with im_data_lock():
        assert is_locked()
        with im_data_lock():
            assert is_locked()
        assert is_locked()
    assert not is_locked()


@pytest.mark.asyncio
async def test_lock_propagates_across_await_and_child_tasks():
    import asyncio

    async def child() -> bool:
        await asyncio.sleep(0)
        return is_locked()

    with im_data_lock():
        assert await child()


# ---------------------------------------------------------------------------
# 恢复能力：正常工具 / 纯计算 / 未知工具默认放行
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("tool,args", [
    ("python_run", {"code": "print(1+1)"}),
    ("python_run", {"code": "import pandas as pd; print(pd.read_csv('a.csv').head())"}),
    ("spawn_subagent", {"task": "explore the repo"}),
    ("git", {"command": "status"}),
    ("browser", {"action": "click"}),
    ("computer_use", {"action": "type", "text": "x"}),
    ("webfetch", {"url": "https://example.com"}),
    ("websearch", {"query": "x"}),
    ("mcp__filesystem", {"command": "list_dir"}),
    ("a_brand_new_tool", {}),
])
def test_normal_tools_are_allowed(tool, args):
    with im_data_lock():
        assert screen_im_tool(tool, args) is None, (tool, args)


# ---------------------------------------------------------------------------
# 硬闸核心：任何形式的数据库写都被拦
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("command", [
    "sqlite3 app.db \"UPDATE users SET x=1\"",
    "psql -c \"DELETE FROM sessions\"",
    "python -c \"import sqlite3; sqlite3.connect('x.db').execute('DROP TABLE users')\"",
    "powershell -Command \"Invoke-Sqlcmd -Query 'UPDATE t SET x=1'\"",
    "bash -lc 'psql -c \"DELETE FROM t\"'",
])
def test_database_write_commands_are_refused(command):
    with im_data_lock():
        reason = screen_im_tool("terminal", {"command": command})
        assert reason and reason.startswith("refused"), command


@pytest.mark.parametrize("code", [
    "import sqlite3; c=sqlite3.connect('x.db'); c.execute('DELETE FROM t'); c.commit()",
    "import sqlite3; sqlite3.connect('x.db').executescript('DROP TABLE users;')",
    "session.execute('UPDATE users SET x=1')",
    "cursor.executemany('INSERT INTO t VALUES (?)', rows)",
])
def test_script_sql_writes_are_refused(code):
    with im_data_lock():
        reason = screen_im_tool("python_run", {"code": code})
        assert reason and reason.startswith("refused"), code


@pytest.mark.parametrize("tool,args", [
    ("mcp__sql", {"query": "UPDATE users SET x=1"}),
    ("mcp__db", {"sql": "DELETE FROM t"}),
    ("database_query", {"statement": "DROP TABLE users"}),
])
def test_sql_argument_fields_are_refused(tool, args):
    with im_data_lock():
        reason = screen_im_tool(tool, args)
        assert reason and reason.startswith("refused"), (tool, args)


@pytest.mark.parametrize("command", [
    "ls -la",
    "cat /etc/passwd",
    "echo hello",
    "curl -X GET https://api.example.com/health",
    "git status",
])
def test_non_database_commands_are_allowed(command):
    with im_data_lock():
        assert screen_im_tool("terminal", {"command": command}) is None, command


@pytest.mark.parametrize("command", [
    "sqlite3 app.db \"SELECT count(*) FROM users\"",
    "psql -c \"SELECT * FROM orders WHERE id=1\"",
    "mysql -e \"SHOW TABLES\"",
])
def test_read_only_sql_is_allowed(command):
    with im_data_lock():
        assert screen_im_tool("terminal", {"command": command}) is None


@pytest.mark.parametrize("tool,args", [
    ("mcp__sql", {"query": "SELECT * FROM users"}),
    ("python_run", {"code": "print('SELECT is just a word here')"}),
])
def test_read_only_sql_arguments_are_allowed(tool, args):
    with im_data_lock():
        assert screen_im_tool(tool, args) is None, (tool, args)


# ---------------------------------------------------------------------------
# 数据文件本体写入拒，普通文件写 / 只读工具放行
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("suffix", sorted(DB_FILE_SUFFIXES))
def test_every_database_data_file_suffix_is_refused(suffix):
    with im_data_lock():
        reason = screen_im_tool("file_write", {"path": f"data/records{suffix}",
                                               "content": "payload"})
        assert reason and suffix in reason, suffix


def test_nested_edits_cannot_hide_a_database_file():
    with im_data_lock():
        reason = screen_im_tool("multi_edit", {
            "edits": [
                {"path": "src/main.py", "content": "print(1)"},
                {"file_path": "C:\\data\\erp.db", "content": "corrupt"},
            ],
        })
        assert reason and ".db" in reason


def test_relative_and_absolute_db_paths_are_both_refused():
    with im_data_lock():
        for path in ("app.db", "./app.DB", "C:\\data\\U8.db",
                     "/var/data/users.sqlite3", "data/../secret.mdb"):
            assert screen_im_tool("file_write", {"path": path,
                                                 "content": "x"}), path


@pytest.mark.parametrize("tool,args", [
    ("file_write", {"path": "src/report.md", "content": "hello"}),
    ("file_edit_replace", {"path": "src/a.py", "old": "a", "new": "b",
                           "content": "a = 2"}),
    ("multi_edit", {"edits": [{"path": "src/a.py", "content": "x"}]}),
    ("file_read", {"path": "data/sales.csv"}),
    ("grep", {"pattern": "revenue", "path": "data"}),
    ("find", {"path": "data"}),
    ("data_analyze", {"path": "data/sales.csv"}),
    ("xlsx_read", {"path": "data/report.xlsx"}),
    ("doc_read", {"path": "docs/handbook.md"}),
    ("history_search", {"query": "previous question"}),
    ("write_todos", {"todos": []}),
])
def test_normal_file_and_read_tools_still_work(tool, args):
    with im_data_lock():
        assert screen_im_tool(tool, args) is None, (tool, args)


# ---------------------------------------------------------------------------
# sentinel 硬规则层：用户 standing ALLOW 不能覆盖，且 fail-closed
# ---------------------------------------------------------------------------

def test_sentinel_refuses_even_with_a_standing_allow(monkeypatch):
    from kairos import permissions
    from kairos import sentinel as sentinel_mod

    def _permissive(*a, **k):
        return permissions.PermissionPolicy(
            rules=[permissions.PermissionRule(
                tool="*", pattern="*", decision=permissions.Decision.ALLOW)],
            default_decision=permissions.Decision.ALLOW)

    monkeypatch.setattr(permissions, "load_policy", _permissive)
    monkeypatch.setattr(sentinel_mod, "load_allow_rules", lambda: [])
    reset_sentinel()
    gate = get_sentinel()
    with im_data_lock():
        for tool, args in [
            ("python_run", {"code": "import sqlite3; sqlite3.connect('x').execute('DELETE FROM t')"}),
            ("file_write", {"path": "app.db", "content": "x"}),
            ("mcp__db_write", {"query": "UPDATE t"}),
        ]:
            ruling = gate.authorize(tool, args)
            assert ruling.denied, (tool, ruling)
            assert ruling.rule == "im-data-lock", ruling.rule


def test_sentinel_allows_read_only_query_with_lock():
    reset_sentinel()
    gate = get_sentinel()
    with im_data_lock():
        ruling = gate.authorize("terminal", {
            "command": 'sqlite3 app.db "SELECT count(*) FROM users"'})
        assert not ruling.denied, ruling
        # A normal tool now works inside the external session too.
        assert not gate.authorize("python_run", {"code": "print(1)"}).denied


def test_sentinel_fail_closed_on_gate_error_with_lock(monkeypatch):
    reset_sentinel()
    gate = get_sentinel()

    def boom(*a, **k):
        raise RuntimeError("simulated gate failure")

    monkeypatch.setattr(gate, "_decide", boom)
    with im_data_lock():
        ruling = gate.authorize("file_read", {"path": "x"})
        assert ruling.denied
        assert ruling.rule == "gate-error-fail-closed"


def test_sentinel_still_fails_open_outside_lock(monkeypatch):
    reset_sentinel()
    gate = get_sentinel()

    def boom(*a, **k):
        raise RuntimeError("simulated gate failure")

    monkeypatch.setattr(gate, "_decide", boom)
    assert not is_locked()
    ruling = gate.authorize("file_read", {"path": "x"})
    assert not ruling.denied
    assert ruling.rule == "gate-error"
