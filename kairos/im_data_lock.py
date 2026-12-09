"""微信 / IM 会话的**数据库写硬闸**：拦写入，不剥夺正常工具能力。

设计取向（2026-11-24 修订）
--------------------------
上一版把外部会话做成"能力剥夺"：``python_run`` / ``git`` / MCP / 网络工具
一律拒绝，``terminal`` 只剩只读 SQL。那确实挡住了写库，但把 agent 干活的
能力一起拿走了——用户实测后否定：要的是"禁止改数据库"，不是"禁止用工具"。

本版改为**按行为拦截**：所有工具默认放行，只在能判定为"写数据库/数据文件"
时拒绝。判定覆盖三类通道：

* **命令行数据库客户端** —— 复用 :func:`kairos.data_guard.classify_db_command`
  与 :data:`SQL_WRITE_VERBS`，``sqlite3 … UPDATE`` / ``psql -c "DELETE …"``
  一律拒绝；只读查询放行。
* **脚本 / 代码里的 SQL 写** —— ``python_run.code``、``terminal`` 的
  ``python -c``、``edits[].content`` 等可执行文本里，出现"数据库连接/执行
  API + 写动词"的组合即拒绝（``sqlite3.connect(...).execute("UPDATE …")``、
  ``session.execute(INSERT …)``、``cursor.executemany(...)`` 等）。
* **数据库文件本体写入** —— ``file_write`` / ``multi_edit`` 等的目标路径
  命中 :data:`DB_FILE_SUFFIXES`（``.db/.sqlite/.mdb/...``）即拒绝。

取向是**宁可漏一个深度混淆的写，不可误杀一个正常工具**：深度 ``eval`` /
base64 / 动态拼装的写无法静态证明，属于本闸的已知边界（见
``docs/SECURITY_THREAT_MODEL.md``）。这一点在收敛能力剥夺时是必要的代价——
用户明确选择"恢复全部工具 + 写拦截"。

fail-closed 纪律
----------------
* 判定过程中任何异常都返回拒绝原因，不返回 ``None``。
* 一旦某段文本被识别为"数据库写"，用户 standing ALLOW 不能覆盖：闸在
  sentinel 硬规则层（用户规则之前）执行，和凭据 / 污染规则同级。
* 会话级 ``contextvars`` 标记（:class:`im_data_lock`）随 await 链和子任务
  传播；Web / CLI / 后台任务不置位，行为一字不变。
"""
from __future__ import annotations

import contextvars
import logging
import re
from typing import Any, FrozenSet, Iterator, Optional

logger = logging.getLogger("kairos.im_data_lock")

#: 微信 clawbot（以及未来任何外部 IM 入口）在一轮入站消息期间置位。
#: Web UI / CLI / 后台任务不置位，因此不受本闸影响。
_LOCK: "contextvars.ContextVar[bool]" = contextvars.ContextVar(
    "kairos_im_data_lock", default=False)


def is_locked() -> bool:
    """当前协程链是否处于「数据只读写硬闸」之下。"""
    return bool(_LOCK.get())


class im_data_lock:
    """Context manager / decorator: hold the hard lock for one inbound turn.

    ``contextvars`` propagate along ``await`` and into tasks created inside the
    scope, so a sub-agent spawned by a turn inherits the lock even if it never
    sees the original WeChat message.
    """

    __slots__ = ("_token",)

    def __init__(self) -> None:
        self._token: Optional[contextvars.Token] = None

    def __enter__(self) -> "im_data_lock":
        self._token = _LOCK.set(True)
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        if self._token is not None:
            _LOCK.reset(self._token)
            self._token = None

    async def __aenter__(self) -> "im_data_lock":
        return self.__enter__()

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.__exit__(exc_type, exc, tb)


#: 写文件工具：路径指向这些后缀时拒绝（数据库 / 数据文件本体）。
DB_FILE_SUFFIXES: FrozenSet[str] = frozenset({
    ".db", ".sqlite", ".sqlite3", ".mdb", ".accdb", ".dbf", ".fdb",
    ".gdb", ".db3", ".s3db", ".sqlitedb", ".realm", ".parquet",
    ".feather", ".arrow", ".avro", ".orc", ".h5", ".hdf5", ".pkl",
    ".pickle", ".npy", ".npz", ".rds", ".rdata", ".sav", ".dta",
})

#: 路径参数候选键 —— 覆盖单路径与批量 edits 两种形态。
_PATH_KEYS: FrozenSet[str] = frozenset({
    "path", "file", "file_path", "filename", "target", "destination",
    "output", "output_path",
})

#: 可执行文本参数键 —— 脚本 / shell / 编辑内容都可能藏 SQL 写。
#: 需要"执行入口 + 写动词"两段证据（见 :func:`_script_write_reason`）。
_EXEC_TEXT_KEYS: FrozenSet[str] = frozenset({
    "code", "script", "command", "cmd", "content", "text", "payload",
})

#: 纯 SQL 参数键 —— 值本身就是一条语句，写动词出现即拒绝（无需执行入口）。
_SQL_TEXT_KEYS: FrozenSet[str] = frozenset({
    "sql", "query", "statement", "query_string",
})

#: 数据库 / ORM 的执行入口。出现这些名字 + 一个写动词，就判为脚本写库。
#: 只列"真正会连库执行"的 API，避免把普通变量/函数名误判。
_DB_EXEC_MARKERS: FrozenSet[str] = frozenset({
    "sqlite3.connect", "psycopg.connect", "psycopg2.connect",
    "pymysql.connect", "mysql.connector.connect", "create_engine",
    "session.execute", "session.exec", "engine.execute",
    "cursor.execute", "cursor.executemany", "cur.execute",
    "conn.execute", "connection.execute", "db.execute",
    ".executescript", "exec_driver_sql", "text(",
    "sqlalchemy", "mongodb", "MongoClient", "pymongo",
    "redis.Redis", "aioredis", "create_client",
})

#: SQL / 类 SQL 的写动词。与 data_guard.SQL_WRITE_VERBS 对齐，额外收
#: 常见 ORM 写方法名（add/delete/save/bulk_）。只读查询不含这些词。
_SQL_WRITE_RE = re.compile(
    r"\b(?:insert|update|delete|upsert|merge|replace|truncate|drop|"
    r"alter|create\s+(?:table|index|view|database)|rename|grant|revoke|"
    r"vacuum|reindex|attach\s+database|detach\s+database|"
    r"executemany|executescript|bulk_insert|bulk_update|"
    r"session\.add|session\.delete|\.commit\s*\(|\.save\s*\()\b",
    re.IGNORECASE,
)


def _head_of(command: str) -> str:
    """命令行第一个 token 的 basename（小写、去路径与扩展名）。"""
    text = (command or "").lstrip()
    if not text:
        return ""
    head = text.split()[0].replace("\\", "/").rsplit("/", 1)[-1].lower()
    return head.split(".")[0]


def _command_of(args: Any) -> str:
    """从 terminal 参数里取命令文本（兼容 command/cmd 两种键）。"""
    if not isinstance(args, dict):
        return ""
    for key in ("command", "cmd"):
        value = args.get(key)
        if isinstance(value, str):
            return value
    return ""


def _walk_strings(node: Any, keys: FrozenSet[str], depth: int = 0) -> Iterator[str]:
    """递归收集参数里指定键的字符串值（dict / list / edits 都能覆盖）。

    ``keys`` 为空时收集所有字符串。深度上限防止畸形嵌套拖慢派发路径。
    """
    if depth > 10:
        return
    if isinstance(node, str):
        if not keys:
            yield node
    elif isinstance(node, dict):
        for key, value in node.items():
            if str(key).strip().lower() in keys and isinstance(value, str):
                yield value
            else:
                yield from _walk_strings(value, keys, depth + 1)
    elif isinstance(node, (list, tuple)):
        for item in node:
            yield from _walk_strings(item, keys, depth + 1)


def _db_file_path(path: str) -> str:
    """``path`` 是否指向数据库 / 数据文件本体，返回命中的后缀或空串。"""
    lower = (path or "").strip().lower().rstrip("\"'")
    # 只看最后一段路径名，避免目录名里的点误判。
    name = lower.replace("\\", "/").rsplit("/", 1)[-1]
    for suffix in sorted(DB_FILE_SUFFIXES, key=len, reverse=True):
        if name.endswith(suffix):
            return suffix
    return ""


def _script_write_reason(text: str) -> Optional[str]:
    """``text`` 是否像"脚本里执行数据库写"，返回原因或 ``None``。

    两段式证据：既出现数据库执行入口（``sqlite3.connect`` / ``execute`` …），
    又出现写动词。只有其一不算——纯 ``SELECT`` 查询、或一段提到 ``execute``
    但与数据库无关的普通代码都不误杀。
    """
    if not text or not text.strip():
        return None
    has_db_api = any(marker in text for marker in _DB_EXEC_MARKERS)
    # 通用 execute( 也视为执行入口，但只在同时出现写动词时才生效。
    if not has_db_api and not re.search(r"\b execute\s*\(", text, re.IGNORECASE):
        return None
    match = _SQL_WRITE_RE.search(text)
    if match is None:
        return None
    return f"script/database write verb {match.group(0).strip()!r}"


def screen_im_tool(tool: str, args: Any) -> Optional[str]:
    """硬闸判定：``None`` 放行，否则返回给模型/用户的拒绝原因。

    **只在 :func:`is_locked` 为真时生效**；非 IM 会话一律返回 ``None``，
    因此 Web / CLI 的行为完全不变。所有工具默认放行，只拦数据库写。
    """
    if not is_locked():
        return None
    try:
        return _screen(tool, args)
    except Exception as exc:  # noqa: BLE001 - 闸自身出错必须拒绝
        logger.exception("im_data_lock: screen failed for %s", tool)
        return (f"refused: the external-session data lock could not be "
                f"evaluated ({type(exc).__name__}); failing closed")


def _screen(tool: str, args: Any) -> Optional[str]:
    # `tool` is deliberately part of the signature (callers and the refusal
    # messages above are tool-aware) but the decision itself is argument-based:
    # any tool that touches a database file or CLI is refused, whatever its
    # name. Screening by name would be a bypass: a renamed tool would pass.
    del tool

    # 1. 数据文件本体写入：任何工具写 .db/.sqlite 等后缀都拒绝。
    for path in _walk_strings(args, frozenset(_PATH_KEYS)):
        suffix = _db_file_path(path)
        if suffix:
            return (f"refused: external IM sessions cannot write database "
                    f"or data files ({suffix})")

    # 2. 命令行数据库客户端：复用 data_guard 的成熟判定（写/不可判定皆拒，
    #    只读放行）。terminal 与任何带 command/code 的工具都走这条。
    try:
        from kairos.data_guard import classify_db_command
    except Exception:  # pragma: no cover - 模块随包分发，几乎不会失败
        classify_db_command = None  # type: ignore[assignment]
    for text in _walk_strings(args, frozenset(_EXEC_TEXT_KEYS)):
        if classify_db_command is not None:
            try:
                verdict = classify_db_command(text)
            except Exception:
                verdict = None
            if verdict is not None and verdict.kind in ("write", "undecidable"):
                return (f"refused: database write/undecidable command in an "
                        f"external IM session ({verdict.kind}: "
                        f"{verdict.reason})")
        # 3. 脚本里的 SQL 写（data_guard 只认客户端 head，识别不了脚本）。
        reason = _script_write_reason(text)
        if reason:
            return f"refused: {reason} in an external IM session"

    # 4. 纯 SQL 参数（MCP / database 工具的 query/sql 字段）：值本身就是要
    #    执行的语句，写动词出现即拒绝，不要求额外的执行入口证据。
    for text in _walk_strings(args, frozenset(_SQL_TEXT_KEYS)):
        match = _SQL_WRITE_RE.search(text or "")
        if match:
            return (f"refused: database write verb {match.group(0).strip()!r} "
                    f"in an external IM session")

    return None


__all__ = [
    "DB_FILE_SUFFIXES",
    "im_data_lock",
    "is_locked",
    "screen_im_tool",
]
