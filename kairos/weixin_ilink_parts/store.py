"""iLink 账号与账号存储（token 只走 ``get_credentials()``）。

从 ``kairos/weixin_ilink.py`` 拆出。``list_accounts()`` 的 SELECT 列显式排除
token，这条约定和表结构放在同一个文件里，改的人不会只看到一半。
"""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional

import aiosqlite

from kairos.weixin_ilink_parts.protocol import (
    ILinkError,
)

logger = logging.getLogger(__name__)

__all__ = [
    "WeixinAccount",
    "WeixinAccountStore",
]

# ---------------------------------------------------------------------------
# 账号 / 账号存储
# ---------------------------------------------------------------------------

@dataclass
class WeixinAccount:
    """一个微信账号的公开视图（**没有** token 字段）。"""

    account_id: str
    name: str = ""
    user_id: str = ""
    base_url: str = ""
    enabled: bool = True
    status: str = "offline"          # online | offline | error
    last_error: str = ""
    created_at: float = 0.0

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.account_id,
            "account_id": self.account_id,
            "name": self.name,
            "user_id": self.user_id,
            "base_url": self.base_url,
            "enabled": self.enabled,
            "status": self.status,
            "online": self.status == "online",
            "last_error": self.last_error,
            "created_at": self.created_at,
        }


class WeixinAccountStore:
    """多账号的 SQLite 存储（每个账号一个 token + 自己的游标）。

    四张表：账号（含 token）、同步游标、context_token、会话绑定。所有查询
    都显式带 ``account_id`` 谓词，所以两个账号即使撞上同一个 chat id 也不会
    互相覆盖（绑定主键是 ``(account_id, chat_id)``）。

    token 只通过 :meth:`get_credentials` 单独取；:meth:`list_accounts` /
    :meth:`get_account` 的 SELECT 列显式排除它。
    """

    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path)

    async def init(self) -> None:
        async with aiosqlite.connect(self.db_path) as db:
            await db.execute("""
                CREATE TABLE IF NOT EXISTS weixin_accounts (
                    account_id TEXT PRIMARY KEY,
                    token      TEXT NOT NULL DEFAULT '',
                    user_id    TEXT NOT NULL DEFAULT '',
                    base_url   TEXT NOT NULL DEFAULT '',
                    name       TEXT NOT NULL DEFAULT '',
                    enabled    INTEGER NOT NULL DEFAULT 1,
                    status     TEXT NOT NULL DEFAULT 'offline',
                    last_error TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                )
            """)
            # 游标与账号分开存：get_credentials 不该顺手把游标拖出来。
            await db.execute("""
                CREATE TABLE IF NOT EXISTS weixin_sync (
                    account_id      TEXT PRIMARY KEY,
                    get_updates_buf TEXT NOT NULL DEFAULT '',
                    updated_at      REAL NOT NULL
                )
            """)
            await db.execute("""
                CREATE TABLE IF NOT EXISTS weixin_context_tokens (
                    account_id    TEXT NOT NULL,
                    user_id       TEXT NOT NULL,
                    context_token TEXT NOT NULL DEFAULT '',
                    updated_at    REAL NOT NULL,
                    PRIMARY KEY (account_id, user_id)
                )
            """)
            await db.execute("""
                CREATE TABLE IF NOT EXISTS weixin_bindings (
                    account_id TEXT NOT NULL,
                    chat_id    TEXT NOT NULL,
                    project_id TEXT NOT NULL,
                    updated_at REAL NOT NULL,
                    PRIMARY KEY (account_id, chat_id)
                )
            """)
            await db.commit()

    # -- 账号 -----------------------------------------------------------

    async def upsert_account(self, account_id: str, *, token: Optional[str] = None,
                             user_id: str = "", base_url: str = "",
                             name: str = "", enabled: bool = True,
                             status: str = "offline") -> WeixinAccount:
        """新增或更新一个账号。``token`` 为空字符串时保留原值。"""
        account_id = (account_id or "").strip()
        if not account_id:
            raise ILinkError("account_id 不能为空")
        now = time.time()
        async with aiosqlite.connect(self.db_path) as db:
            await db.execute(
                "INSERT INTO weixin_accounts"
                " (account_id, token, user_id, base_url, name, enabled,"
                "  status, last_error, created_at, updated_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, '', ?, ?)"
                " ON CONFLICT(account_id) DO UPDATE SET"
                "  token = CASE WHEN excluded.token = ''"
                "               THEN weixin_accounts.token"
                "               ELSE excluded.token END,"
                "  user_id = CASE WHEN excluded.user_id = ''"
                "                 THEN weixin_accounts.user_id"
                "                 ELSE excluded.user_id END,"
                "  base_url = CASE WHEN excluded.base_url = ''"
                "                  THEN weixin_accounts.base_url"
                "                  ELSE excluded.base_url END,"
                "  name = CASE WHEN excluded.name = ''"
                "              THEN weixin_accounts.name"
                "              ELSE excluded.name END,"
                "  enabled = excluded.enabled,"
                "  status = excluded.status,"
                "  updated_at = excluded.updated_at",
                (account_id, (token or "").strip(), user_id, base_url, name,
                 1 if enabled else 0, status, now, now),
            )
            if not token:
                # 新账号且没给 token：补一条同步游标行。
                await db.execute(
                    "INSERT OR IGNORE INTO weixin_sync"
                    " (account_id, get_updates_buf, updated_at) VALUES (?, '', ?)",
                    (account_id, now))
            await db.commit()
        acct = await self.get_account(account_id)
        if acct is None:  # pragma: no cover - 上面的插入保证存在
            raise ILinkError(f"账号 {account_id!r} 写入后消失了")
        return acct

    @staticmethod
    def _to_account(row: Any) -> WeixinAccount:
        # 注意 row 的列顺序与下方 SELECT 对齐，**不含 token**。
        return WeixinAccount(
            account_id=row[0], name=row[1] or "", user_id=row[2] or "",
            base_url=row[3] or "", enabled=bool(row[4]), status=row[5] or "offline",
            last_error=row[6] or "", created_at=row[7] or 0.0,
        )

    _PUBLIC_COLUMNS = ("account_id, name, user_id, base_url, enabled,"
                       " status, last_error, created_at")

    async def list_accounts(self) -> List[WeixinAccount]:
        """所有账号，**不含 token**。"""
        async with aiosqlite.connect(self.db_path) as db:
            cursor = await db.execute(
                f"SELECT {self._PUBLIC_COLUMNS} FROM weixin_accounts"
                " ORDER BY created_at DESC")
            rows = await cursor.fetchall()
        return [self._to_account(r) for r in rows]

    async def get_account(self, account_id: str) -> Optional[WeixinAccount]:
        async with aiosqlite.connect(self.db_path) as db:
            cursor = await db.execute(
                f"SELECT {self._PUBLIC_COLUMNS} FROM weixin_accounts"
                " WHERE account_id = ?", (account_id,))
            row = await cursor.fetchone()
        return self._to_account(row) if row else None

    async def get_credentials(self, account_id: str) -> Optional[Dict[str, Any]]:
        """账号的**凭据**：token + base_url。单独调用，别处不外传。"""
        async with aiosqlite.connect(self.db_path) as db:
            cursor = await db.execute(
                "SELECT account_id, token, user_id, base_url, enabled"
                " FROM weixin_accounts WHERE account_id = ?", (account_id,))
            row = await cursor.fetchone()
        if not row:
            return None
        return {"account_id": row[0], "token": row[1] or "",
                "user_id": row[2] or "", "base_url": row[3] or "",
                "enabled": bool(row[4])}

    async def set_status(self, account_id: str, status: str,
                         error: str = "") -> None:
        async with aiosqlite.connect(self.db_path) as db:
            await db.execute(
                "UPDATE weixin_accounts SET status = ?, last_error = ?,"
                " updated_at = ? WHERE account_id = ?",
                (status, error, time.time(), account_id))
            await db.commit()

    async def delete_account(self, account_id: str) -> None:
        """删除账号及其游标 / context_token / 绑定。"""
        async with aiosqlite.connect(self.db_path) as db:
            for table in ("weixin_accounts", "weixin_sync",
                          "weixin_context_tokens", "weixin_bindings"):
                await db.execute(
                    f"DELETE FROM {table} WHERE account_id = ?", (account_id,))
            await db.commit()

    # -- 游标 -----------------------------------------------------------

    async def save_cursor(self, account_id: str, get_updates_buf: str) -> None:
        async with aiosqlite.connect(self.db_path) as db:
            await db.execute(
                "INSERT INTO weixin_sync (account_id, get_updates_buf, updated_at)"
                " VALUES (?, ?, ?)"
                " ON CONFLICT(account_id) DO UPDATE SET"
                "  get_updates_buf = excluded.get_updates_buf,"
                "  updated_at = excluded.updated_at",
                (account_id, get_updates_buf or "", time.time()))
            await db.commit()

    async def load_cursor(self, account_id: str) -> str:
        async with aiosqlite.connect(self.db_path) as db:
            cursor = await db.execute(
                "SELECT get_updates_buf FROM weixin_sync WHERE account_id = ?",
                (account_id,))
            row = await cursor.fetchone()
        return (row[0] or "") if row else ""

    # -- context_token --------------------------------------------------

    async def set_context_token(self, account_id: str, user_id: str,
                                context_token: str) -> None:
        async with aiosqlite.connect(self.db_path) as db:
            await db.execute(
                "INSERT INTO weixin_context_tokens"
                " (account_id, user_id, context_token, updated_at)"
                " VALUES (?, ?, ?, ?)"
                " ON CONFLICT(account_id, user_id) DO UPDATE SET"
                "  context_token = excluded.context_token,"
                "  updated_at = excluded.updated_at",
                (account_id, user_id, context_token or "", time.time()))
            await db.commit()

    async def get_context_token(self, account_id: str,
                                user_id: str) -> Optional[str]:
        async with aiosqlite.connect(self.db_path) as db:
            cursor = await db.execute(
                "SELECT context_token FROM weixin_context_tokens"
                " WHERE account_id = ? AND user_id = ?", (account_id, user_id))
            row = await cursor.fetchone()
        return (row[0] or None) if row else None

    # -- 绑定 -----------------------------------------------------------

    async def bind(self, account_id: str, chat_id: str, project_id: str) -> None:
        async with aiosqlite.connect(self.db_path) as db:
            await db.execute(
                "INSERT INTO weixin_bindings"
                " (account_id, chat_id, project_id, updated_at)"
                " VALUES (?, ?, ?, ?)"
                " ON CONFLICT(account_id, chat_id) DO UPDATE SET"
                "  project_id = excluded.project_id,"
                "  updated_at = excluded.updated_at",
                (account_id, chat_id, project_id, time.time()))
            await db.commit()

    async def lookup(self, account_id: str, chat_id: str) -> Optional[str]:
        """一个账号下、一个聊天对象绑定的项目。"""
        async with aiosqlite.connect(self.db_path) as db:
            cursor = await db.execute(
                "SELECT project_id FROM weixin_bindings"
                " WHERE account_id = ? AND chat_id = ?", (account_id, chat_id))
            row = await cursor.fetchone()
        return (row[0] or None) if row else None

    async def list_bindings(self, account_id: Optional[str] = None) -> List[Dict[str, Any]]:
        async with aiosqlite.connect(self.db_path) as db:
            if account_id:
                cursor = await db.execute(
                    "SELECT account_id, chat_id, project_id, updated_at"
                    " FROM weixin_bindings WHERE account_id = ?"
                    " ORDER BY updated_at DESC", (account_id,))
            else:
                cursor = await db.execute(
                    "SELECT account_id, chat_id, project_id, updated_at"
                    " FROM weixin_bindings ORDER BY updated_at DESC")
            rows = await cursor.fetchall()
        return [{"account_id": r[0], "chat_id": r[1], "project_id": r[2],
                 "updated_at": r[3]} for r in rows]

    async def unbind(self, account_id: str, chat_id: str) -> None:
        async with aiosqlite.connect(self.db_path) as db:
            await db.execute(
                "DELETE FROM weixin_bindings"
                " WHERE account_id = ? AND chat_id = ?", (account_id, chat_id))
            await db.commit()


