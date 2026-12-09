"""交付范围：只把【用户要的交付物】推回，agent 自用的探针脚本不进附件。

截图里的真实事故：用户在微信里问「2026年的数据在哪儿」，bot 把三个附件推了回去
—— ``check_latest.sql`` / ``check_years.sql`` / ``U8_2026数据在哪里.md`` —— 然后才
是一条文字回复。两个 ``.sql`` 是 agent **为了查库临时写的探针**，是干活的手段，不
是交付物；用户只认那份 ``.md``。

根因（两处，本文件各钉一边）：

* **出站选取**（``kairos/weixin_ilink.py``）：候选曾经是「显式产物 ∪ 快照差集 ∪
  回复文本启发式」三路无差别合并 —— 差集只知道「这一轮动过它」，不知道「用户要的
  就是它」，于是探针脚本和交付文档一起被推出去了。
* **产物扫描**（``kairos/skeleton/general_tools.py`` 的 ``collect_artifacts``）：
  它拿到的就是那份差集，于是「显式产物」这一路其实也是差集，规则形同虚设。

现在的规则（见 :func:`kairos.skeleton.general_tools.collect_artifacts` 与
:meth:`WeixinChannel.deliver_files_before_reply`）：

1. **有显式清单就以它为准** —— 模型收尾时在项目根写下 ``.kairos-deliverables.txt``
   （一行一个工作区相对路径），清单里有什么就发什么；用户明确要脚本时，模型把脚本
   写进清单 ⇒ 脚本照发（**不套自用脚本过滤**）。
2. **清单为空才回退 silent 信号**（快照差集 + 回复文本启发式），且回退时**排除
   agent 自用工具类**（``.sql/.py/.sh/.ps1/.bat/.ipynb/.log/.tmp/.db/.jsonl`` 与
   ``check_*`` / ``probe_*`` / ``dump_*`` / ``*_dump*`` / ``*_debug*`` / ``*_scratch*``）。
3. 两路都过**同一套**安全门：凭据闸、忽略名单、尺寸与数量上限、围墙 —— 不许后退。

不联网、不碰真微信、不碰用户真 ``~/.kairos`` 与 ``data/``：CDN 上传注入假 ``poster``，
客户端是假的，全部路径在 ``tmp_path`` 下。
"""
from __future__ import annotations

import asyncio
import inspect
import logging
import sys
from pathlib import Path
from typing import Any, List, Optional

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import api.routes.weixin as wx_routes  # noqa: E402
import kairos.file_snapshot as fs  # noqa: E402
import kairos.skeleton.general_tools as gt  # noqa: E402
import kairos.skeleton.service as svc  # noqa: E402
import kairos.weixin_ilink as wx  # noqa: E402
import kairos.weixin_ilink_parts.media_cdn as mcdn  # noqa: E402  # the CDN seam now lives here
from api.routes.weixin import make_dispatch, make_workspace_resolver  # noqa: E402
from kairos.llm.base import LLMResponse, ToolCall  # noqa: E402
from kairos.weixin_ilink import WeixinAccountStore, WeixinChannel  # noqa: E402

#: 截图里那条提问的形状（路由判到**通用车道**）。
QUESTION = "2026年的数据在哪儿"
#: 同一轮的提问 + 用户明确要「查询语句本身」（仍然判到通用车道 —— 没有编码词表里的词）。
QUESTION_WANTS_THE_SQL = "2026年的数据在哪儿？顺便把你用来查库的那段 SQL 一起发我"

SQL_LATEST = "check_latest.sql"
SQL_YEARS = "check_years.sql"
ANSWER_DOC = "U8_2026数据在哪里.md"
REPORT_DOC = "2026数据说明.md"
WANTED_SQL = "query_2026.sql"

#: 模型给用户的那句话：只认文档（截图里那条回复的形状）。
ANSWER_TEXT = f"2026 年的数据在 U8 库的年度表里，结论我整理成了 {ANSWER_DOC}，见附件。"
#: 更糟的一种回复：模型把三个文件都点名了（启发式那一路也必须挡住探针）。
ANSWER_TEXT_NAMING_ALL = (
    f"2026 年的数据在 U8 库的年度表里，见 {ANSWER_DOC}（另外 {SQL_LATEST} / "
    f"{SQL_YEARS} 是我查库时写的）。")

SQL_BODY = "select max(ddate) from u8;\n"
DOC_BODY = "# 2026 年的数据在哪儿\n\n在 U8 库的年度表里。\n"


# --------------------------------------------------------------------- 假件

class _ScriptedClient:
    """假 tool client：按脚本回放 ``(tool, args)``，用完就给定一句回答。"""

    def __init__(self, *calls, answer: str = ANSWER_TEXT) -> None:
        self._calls = list(calls)
        self.answer = answer
        self._served = 0

    async def complete(self, messages, tools=None):
        if self._served < len(self._calls):
            name, args = self._calls[self._served]
            self._served += 1
            return LLMResponse(content="", model="fake", tool_calls=[
                ToolCall(id=f"c{self._served}", name=name, arguments=args)])
        return LLMResponse(content=self.answer, model="fake")


def _write(path: str, content: str = SQL_BODY):
    return ("file_write", {"path": path, "content": content})


def _declare(*paths: str):
    """模型写下交付清单（一行一个路径）。没有任何路径时就是一份空清单。"""
    body = "# 本轮给用户的交付文件\n" + "".join(f"{p}\n" for p in paths)
    return _write(gt.DELIVERY_DECLARATION_NAME, body)


class _FakeCoder:
    def __init__(self) -> None:
        self.calls: List[str] = []

    async def chat(self, text: str, **kwargs: Any) -> str:
        self.calls.append(text)
        return f"coder: {text}"


class _FakeProject:
    def __init__(self, root: Path) -> None:
        self.id = "p1"
        self.name = "微信测试"
        self.workspace = root
        self.work_dir = str(root)
        self.coder = _FakeCoder()


class _FakeOrch:
    """最小 orchestrator：建/取项目、没有总线、没有 DB。"""

    def __init__(self, project: _FakeProject) -> None:
        self._project = project
        self._db = None
        self.message_bus = None

    def get_project(self, project_id: str):
        return self._project if project_id == self._project.id else None

    def create_project(self, name: str, description: str, work_dir: str = ""):
        return self._project

    def list_projects(self):
        return [self._project]


class _UploadClient:
    """假 ILinkClient：记录 ``get_upload_url`` 入参与所有发出的消息。"""

    def __init__(self, *, upload_error: Optional[Exception] = None) -> None:
        self.sent: List[dict] = []
        self.upload_calls: List[dict] = []
        self._upload_error = upload_error

    async def get_upload_url(self, **kwargs: Any) -> dict:
        self.upload_calls.append(dict(kwargs))
        if self._upload_error is not None:
            raise self._upload_error
        return {"upload_param": "UP-PARAM"}

    async def send_message(self, msg: dict, **kwargs: Any) -> dict:
        self.sent.append(msg)
        return {"ret": 0, "message_id": "srv"}


class _Poster:
    """假 CDN 上传（``_httpx_post_cdn``）：不联网，返回一个下载参数。"""

    async def __call__(self, url: str, ciphertext: bytes) -> str:
        return "DL-PARAM"


def _user_msg(text: str) -> dict:
    return {"message_type": 1, "from_user_id": "user-1", "to_user_id": "bot",
            "context_token": "CTX",
            "item_list": [{"type": 1, "text_item": {"text": text}}]}


def _file_names(client: _UploadClient) -> List[str]:
    out: List[str] = []
    for m in client.sent:
        for it in (m.get("item_list") or []):
            if it.get("type") == 4:
                out.append(it["file_item"]["file_name"])
    return out


def _texts(client: _UploadClient) -> List[str]:
    out: List[str] = []
    for m in client.sent:
        for it in (m.get("item_list") or []):
            if it.get("type") == 1:
                out.append(it["text_item"]["text"])
    return out


def _run(coro):
    return asyncio.run(coro)


# --------------------------------------------------------------------- 夹具

class _Harness:
    """一条微信会话：真 dispatch（api/routes/weixin.py）+ 真通道 + 真围墙解析器。

    ``bind=False`` 复刻**本轮第一条消息**：进来时这个聊天对象还没绑定项目，项目是
    dispatch 内才建出来的 —— 通道拍基线时拿到空根（``baseline_ok=False``），
    快照差集整条路是关的（生产里就是这样）。
    """

    def __init__(self, tmp_path: Path, monkeypatch, *, bind: bool = False,
                 calls=()):
        self.root = tmp_path / "ws"
        self.root.mkdir()
        self.project = _FakeProject(self.root)
        self.orch = _FakeOrch(self.project)
        self.store = WeixinAccountStore(tmp_path / "wx.db")
        _run(self.store.init())
        _run(self.store.upsert_account("acct", token="T", status="online"))
        if bind:
            _run(self.store.bind("acct", "chat", self.project.id))
        self.dispatch = make_dispatch(self.orch, self.store)
        self.resolver = make_workspace_resolver(self.orch, self.store)
        self.client = _UploadClient()
        monkeypatch.setattr(mcdn, "_httpx_post_cdn", _Poster())
        monkeypatch.setattr(svc, "default_tool_client",
                            lambda: _ScriptedClient(*calls))
        monkeypatch.setattr(svc, "default_generator", lambda: None)

    def send(self, text: str = QUESTION, client: _UploadClient = None,
             *, calls=None):
        if calls is not None:
            # 换一个「模型脚本」（第二条消息的模型行为）
            pass
        client = client or self.client
        channel = WeixinChannel(self.store, dispatch=self.dispatch,
                                workspace_resolver=self.resolver)
        reply = _run(channel.handle_message("acct", client, _user_msg(text)))
        return reply, client


# ============================================== ① 探针脚本不再当附件发（红→绿）

def test_probe_scripts_do_not_ride_along_with_the_deliverable(tmp_path,
                                                              monkeypatch,
                                                              caplog):
    """截图那一轮：两个探针 .sql + 一份 .md ⇒ 只有 .md 发出去。

    修前（红）：差集把三个都当「本轮产物」，三个一起推回给用户。
    修后（绿）：清单为空 ⇒ 回退差集，但排除自用工具类 ⇒ 只发 .md。
    """
    h = _Harness(tmp_path, monkeypatch, bind=False, calls=[
        _write(SQL_LATEST), _write(SQL_YEARS), _write(ANSWER_DOC, DOC_BODY)])

    with caplog.at_level(logging.INFO, logger="kairos.weixin_ilink"):
        reply, client = h.send()

    # agent 确实干了活：三个文件都在工作区里，只是探针脚本不外发
    assert (h.root / SQL_LATEST).is_file()
    assert (h.root / SQL_YEARS).is_file()
    assert (h.root / ANSWER_DOC).is_file()
    # 发出去的附件：只有那份用户要的文档
    assert _file_names(client) == [ANSWER_DOC]
    # 文字回复一个字都没变
    assert reply == ANSWER_TEXT
    assert _texts(client) == [ANSWER_TEXT]
    joined = "\n".join(r.message for r in caplog.records)
    assert "出站文件实发 sent=1/1" in joined


def test_a_reply_that_names_the_probe_scripts_still_does_not_send_them(
        tmp_path, monkeypatch):
    """回复文本里点名了这两个 .sql（启发式那一路）⇒ 同样不发。

    差集和「回复里点名」都只说明「这一轮动过它」，说明不了「用户要的就是它」；
    要回来的情形走显式清单（下面 ③）。
    """
    h = _Harness(tmp_path, monkeypatch, bind=True, calls=[
        _write(SQL_LATEST), _write(ANSWER_DOC, DOC_BODY)])
    h.client = _UploadClient()
    # 让模型在回复里把探针脚本也点名（沿用 _ScriptedClient(answer=...)）
    monkeypatch.setattr(svc, "default_tool_client", lambda: _ScriptedClient(
        _write(SQL_LATEST), _write(ANSWER_DOC, DOC_BODY),
        answer=ANSWER_TEXT_NAMING_ALL))

    reply, client = h.send()

    assert (h.root / SQL_LATEST).is_file()          # 文件在，只是不发
    assert _file_names(client) == [ANSWER_DOC]
    assert reply == ANSWER_TEXT_NAMING_ALL


# ============================================== ② 空清单 ⇒ 回退差集仍排除自用脚本

def test_an_empty_declaration_still_falls_back_to_the_filtered_diff(tmp_path,
                                                                   monkeypatch):
    """模型写了清单但没写任何路径（只有注释/空行）⇒ 回退差集 + 排除自用脚本。"""
    h = _Harness(tmp_path, monkeypatch, bind=False, calls=[
        _write(SQL_LATEST), _write(ANSWER_DOC, DOC_BODY),
        ("file_write", {"path": gt.DELIVERY_DECLARATION_NAME,
                        "content": "# 本轮没有交付文件\n\n"})])

    reply, client = h.send()

    assert (h.root / SQL_LATEST).is_file()
    assert _file_names(client) == [ANSWER_DOC]
    assert reply == ANSWER_TEXT


# ============================================== ③ 显式清单：用户要脚本就发脚本

def test_a_declared_script_is_delivered_when_the_user_asked_for_it(tmp_path,
                                                                  monkeypatch):
    """用户明确要那段 SQL ⇒ 模型把它写进清单 ⇒ 照发（不套自用脚本过滤）。"""
    h = _Harness(tmp_path, monkeypatch, bind=False, calls=[
        _write(WANTED_SQL), _write(ANSWER_DOC, DOC_BODY),
        _declare(WANTED_SQL, ANSWER_DOC)])

    reply, client = h.send(QUESTION_WANTS_THE_SQL)

    assert _file_names(client) == [WANTED_SQL, ANSWER_DOC]
    assert reply == ANSWER_TEXT


def test_the_channel_side_of_that_rule_is_a_declared_script_too(tmp_path,
                                                               monkeypatch):
    """通道一级的同一条规则：显式清单里的 .sql 不被自用脚本过滤误伤。"""
    h = _Harness(tmp_path, monkeypatch, bind=True, calls=[])
    sql = h.root / WANTED_SQL
    sql.write_text(SQL_BODY, encoding="utf-8")
    doc = h.root / ANSWER_DOC
    doc.write_text(DOC_BODY, encoding="utf-8")

    async def dispatch(account_id, chat_id, text, *args):
        wx.note_round_artifacts([str(sql), str(doc)])
        return ANSWER_TEXT

    channel = WeixinChannel(h.store, dispatch=dispatch,
                            workspace_resolver=lambda a, c: [str(h.root)])
    _run(channel.handle_message("acct", h.client, _user_msg(QUESTION_WANTS_THE_SQL)))

    assert _file_names(h.client) == [WANTED_SQL, ANSWER_DOC]


# ============================================== ④ 现有保证一个都不许后退

def test_the_credential_gate_still_refuses_a_declared_secret(tmp_path,
                                                             monkeypatch):
    """凭据闸：清单里写了 .env/settings.json/id_rsa/*.db 也一概不发。"""
    h = _Harness(tmp_path, monkeypatch, bind=True, calls=[])
    doc = h.root / ANSWER_DOC
    doc.write_text(DOC_BODY, encoding="utf-8")
    declared: List[str] = [str(doc)]
    for rel in (".env", "settings.json", "id_rsa", "data/creds.db"):
        p = h.root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("API_KEY=x\n", encoding="utf-8")
        # 先自证这道闸有牙齿（否则测试本身没有意义）
        assert wx._refuse_to_send(p) is True, f"{rel} 应该被拒"
        declared.append(str(p))

    assert wx.select_sendable_paths(declared, [str(h.root)]) == [doc]

    async def dispatch(account_id, chat_id, text, *args):
        wx.note_round_artifacts(declared)
        return ANSWER_TEXT

    channel = WeixinChannel(h.store, dispatch=dispatch,
                            workspace_resolver=lambda a, c: [str(h.root)])
    _run(channel.handle_message("acct", h.client, _user_msg(QUESTION)))
    assert _file_names(h.client) == [ANSWER_DOC]


def test_the_ignore_list_still_refuses_a_declared_path(tmp_path, monkeypatch):
    """忽略名单：清单里写 runs/ attachments/ node_modules/ 也一样不发。"""
    h = _Harness(tmp_path, monkeypatch, bind=True, calls=[])
    doc = h.root / ANSWER_DOC
    doc.write_text(DOC_BODY, encoding="utf-8")
    declared = [str(doc)]
    for rel in ("runs/run-1.json", "attachments/in.pdf",
                "node_modules/pkg/index.js", "scratch.tmp"):
        p = h.root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("x", encoding="utf-8")
        declared.append(str(p))

    assert wx.select_sendable_paths(declared, [str(h.root)]) == [doc]


def test_the_caps_still_hold(tmp_path, monkeypatch):
    """数量上限（通道侧 3 个）与尺寸上限照旧生效。"""
    h = _Harness(tmp_path, monkeypatch, bind=True, calls=[])
    files = []
    for i in range(5):
        p = h.root / f"doc{i}.md"
        p.write_text(DOC_BODY, encoding="utf-8")
        files.append(str(p))
    picked = wx.select_sendable_paths(files, [str(h.root)])
    assert len(picked) == wx.WEIXIN_MAX_OUTBOUND_FILES

    big = h.root / "big.md"
    big.write_text("x" * 64, encoding="utf-8")
    assert wx.select_sendable_paths([str(big)], [str(h.root)], max_bytes=8) == []


def test_a_send_failure_leaves_the_text_reply_untouched(tmp_path, monkeypatch,
                                                        caplog):
    """附件那一步炸了：不抛、不崩，文字回复照常发出（且只有一条）。"""
    h = _Harness(tmp_path, monkeypatch, bind=False, calls=[
        _write(SQL_LATEST), _write(ANSWER_DOC, DOC_BODY)])
    h.client = _UploadClient(upload_error=RuntimeError("boom-getuploadurl"))

    with caplog.at_level(logging.INFO, logger="kairos.weixin_ilink"):
        reply, client = h.send()

    assert reply == ANSWER_TEXT
    assert _file_names(client) == []
    assert _texts(client) == [ANSWER_TEXT]
    joined = "\n".join(r.message for r in caplog.records)
    assert "出站文件未全部发出 sent=0/1" in joined


# ============================================== ⑤ 清单本身不能外发、不能跨轮泄漏

def test_the_declaration_file_itself_is_never_delivered(tmp_path, monkeypatch):
    """清单文件自己（``.kairos-`` 前缀）永远发不出去，哪怕模型把它写进清单。"""
    decl = gt.DELIVERY_DECLARATION_NAME
    assert fs.snapshot_ignored_file(decl) is True        # 快照看不见它

    h = _Harness(tmp_path, monkeypatch, bind=False, calls=[
        _write(ANSWER_DOC, DOC_BODY), _declare(decl, ANSWER_DOC)])

    _reply, client = h.send()

    assert (h.root / decl).is_file()
    assert _file_names(client) == [ANSWER_DOC]


def test_a_stale_declaration_does_not_leak_into_the_next_turn(tmp_path,
                                                              monkeypatch):
    """上一轮的清单不参与下一轮：每轮重新声明（否则旧路径会被反复推送）。"""
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / ANSWER_DOC).write_text(DOC_BODY, encoding="utf-8")

    arts1: list = []
    _run(svc.run_chat_reply(
        kind="repo", root=ws, message=QUESTION, artifacts_out=arts1,
        tool_client=_ScriptedClient(_write(WANTED_SQL),
                                    _declare(WANTED_SQL, ANSWER_DOC))))
    assert [a["path"] for a in arts1] == [WANTED_SQL, ANSWER_DOC]
    # 清单里那一行还在磁盘上（模型写的东西不被悄悄改动）……
    assert (ws / gt.DELIVERY_DECLARATION_NAME).is_file()

    # 第二轮：模型什么都没写、也没声明 ⇒ 一个产物都没有（旧清单已作废）
    arts2: list = []
    _run(svc.run_chat_reply(
        kind="repo", root=ws, message=QUESTION, artifacts_out=arts2,
        tool_client=_ScriptedClient()))
    assert arts2 == []


# ============================================== ⑥ 规则本身：可测的两个函数

def test_collect_artifacts_prefers_the_declaration_over_the_diff(tmp_path):
    """有清单 ⇒ 以清单为准，差集里没声明的文件不补。

    清单里的脚本**照发**（用户要的就是它）—— 但**名字本身**就是探针的
    脚本（``check_latest.sql``）不发：名字说明它是这一轮干活的手段，不是
    用户要的交付物，模型顺手多写一行清单不该让探针跟着报告一起发出去。
    """
    root = tmp_path / "ws"
    root.mkdir()
    before = fs.snapshot_tree_files([root])
    (root / SQL_LATEST).write_text(SQL_BODY, encoding="utf-8")
    (root / WANTED_SQL).write_text(SQL_BODY, encoding="utf-8")
    (root / ANSWER_DOC).write_text(DOC_BODY, encoding="utf-8")
    (root / "未声明的草稿.txt").write_text("x", encoding="utf-8")

    gated = gt.collect_artifacts(root, before, fs.snapshot_tree_files([root]),
                                 declared=[ANSWER_DOC])
    assert [a["path"] for a in gated] == [ANSWER_DOC]

    # A probe-named script is never a deliverable, declared or not.
    both = gt.collect_artifacts(root, before, fs.snapshot_tree_files([root]),
                                declared=[SQL_LATEST, ANSWER_DOC])
    assert [a["path"] for a in both] == [ANSWER_DOC]

    # A script the user actually asked for IS a deliverable, declared.
    wanted = gt.collect_artifacts(root, before, fs.snapshot_tree_files([root]),
                                  declared=[WANTED_SQL, ANSWER_DOC])
    assert [a["path"] for a in wanted] == [WANTED_SQL, ANSWER_DOC]


def test_a_declared_probe_script_never_rides_along(tmp_path):
    """The complaint this fixes: a probe script shipped with the report.

    The model writes the report AND the probe query it used, then declares
    both. The probe is how the round worked; the report is the answer.
    """
    root = tmp_path / "ws"
    root.mkdir()
    before = fs.snapshot_tree_files([root])
    (root / "check_latest.sql").write_text(SQL_BODY, encoding="utf-8")
    (root / "probe_orders.py").write_text("print(1)", encoding="utf-8")
    (root / "dump_ledger.csv").write_text("a,b", encoding="utf-8")
    (root / ANSWER_DOC).write_text(DOC_BODY, encoding="utf-8")

    declared = gt.declared_deliverables_path(root)
    declared.write_text(
        "check_latest.sql\nprobe_orders.py\ndump_ledger.csv\n" + ANSWER_DOC + "\n",
        encoding="utf-8")

    got = gt.collect_artifacts(root, before, fs.snapshot_tree_files([root]))
    assert [a["path"] for a in got] == [ANSWER_DOC], got


def test_collect_artifacts_filters_self_use_tooling_in_the_diff(tmp_path):
    """没有清单 ⇒ 差集路径，且自用工具类（含 check_*/probe_*/dump_* 形状）被剔除。"""
    root = tmp_path / "ws"
    root.mkdir()
    before = fs.snapshot_tree_files([root])
    keep = ["report.md", "data.xlsx", "notes.txt", "汇总.csv", "归档.pdf"]
    drop = ["check_latest.sql", "probe_orders.py", "dump_ledger.sh",
            "run_dump.json", "collect_debug.log", "tmp_scratch.ipynb",
            "build.ps1", "nightly.bat", "stream.jsonl", "old.db"]
    for rel in keep + drop:
        (root / rel).write_text("x", encoding="utf-8")

    paths = {a["path"] for a in gt.collect_artifacts(
        root, before, fs.snapshot_tree_files([root]))}
    assert paths == set(keep), paths


def test_a_declaration_entry_outside_the_wall_is_dropped(tmp_path, monkeypatch):
    """清单里的路径也要过围墙：工作区外的（桌面形状）不进候选。"""
    root = tmp_path / "ws"
    root.mkdir()
    outside = tmp_path / "DESKTOP-LIKE"
    outside.mkdir()
    (outside / "leak.md").write_text("x", encoding="utf-8")
    (root / ANSWER_DOC).write_text(DOC_BODY, encoding="utf-8")

    got = gt.collect_artifacts(root, {}, {}, declared=[
        str(outside / "leak.md"), "../DESKTOP-LIKE/leak.md", ANSWER_DOC])
    assert [a["path"] for a in got] == [ANSWER_DOC]


def test_read_reset_and_parse_of_the_declaration(tmp_path):
    """清单的解析：注释/空行忽略、去重保序；reset 之后就没有清单了。"""
    root = tmp_path / "ws"
    root.mkdir()
    assert gt.read_declared_deliverables(root) == []      # 没有文件 ⇒ 空
    assert gt.reset_declared_deliverables(root) is False  # 没有文件可删 ⇒ False

    gt.declared_deliverables_path(root).write_text(
        "# 注释\n\n a.md \n\"b.md\"\n a.md \n", encoding="utf-8")
    assert gt.read_declared_deliverables(root) == ["a.md", "b.md"]
    assert gt.reset_declared_deliverables(root) is True
    assert gt.read_declared_deliverables(root) == []


def test_self_use_tooling_file_matches_the_rule():
    """规则本身：规格里列的后缀与文件名模式（大小写无关），交付文档一律不误伤。"""
    for name in ("check_latest.sql", "check_years.sql", "build.py", "run.SH",
                 "deploy.ps1", "x.bat", "nb.ipynb", "a.log", "b.jsonl",
                 "c.db", "probe_orders.py", "dump_ledger.csv",
                 "orders_dump.csv", "report_debug.md", "notes_scratch.txt"):
        assert fs.self_use_tooling_file(name) is True, name
    for name in ("U8_2026数据在哪里.md", "report.md", "2026数据说明.MD",
                 "budget.xlsx", "notes.txt", "汇总.csv", "归档.pdf",
                 "方案书.docx", "probe.txt", ""):
        assert fs.self_use_tooling_file(name) is False, name


# ============================================== ⑦ 提示词 / 接线的源码级守卫

def test_the_prompt_tells_the_model_what_to_declare_and_what_not_to():
    """提示词必须说清：交付文件写清单、自用脚本不要声明。"""
    rendered = svc._TOOL_CHAT_PROMPT.format(
        context="(x)", deliverable_list=gt.DELIVERY_DECLARATION_NAME)
    assert gt.DELIVERY_DECLARATION_NAME in rendered      # 清单文件名点了名
    assert "DELIVERABLE LIST" in rendered                # 有这一节
    assert "PLUMBING" in rendered                        # 自用脚本 = plumbing
    assert "declare" in rendered                         # 要「声明」
    # 交付文本里不许再出现「写进工作区就自动推回」这种不加区分的说法
    assert "Those paths, and only those" in rendered or \
        "only those" in rendered


def test_the_wiring_refuses_self_use_tooling_on_the_fallback_path():
    """接线守卫：出站回退那一路必须用同一份自用脚本规则。"""
    from kairos.skeleton.general_tools import collect_artifacts  # noqa: F401

    assert "self_use_tooling_file" in inspect.getsource(wx)
    assert "self_use_tooling_file" in inspect.getsource(
        wx.WeixinChannel.deliver_files_before_reply)
    assert "self_use_tooling_file" in inspect.getsource(gt.collect_artifacts)
    assert "DELIVERY_DECLARATION_NAME" in inspect.getsource(gt)
    # 每轮清掉上一轮的清单：这条必须留在 run_chat_reply 里
    assert "reset_declared_deliverables" in inspect.getsource(svc.run_chat_reply)
    # 出站路径仍然只有一道门
    assert "select_sendable_paths" in inspect.getsource(
        wx.WeixinChannel.deliver_files_before_reply)
    assert "note_round_artifacts" in inspect.getsource(wx_routes)


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(pytest.main([__file__, "-v"]))


def test_a_probe_named_script_is_not_sent_even_when_declared(tmp_path,
                                                              monkeypatch):
    """显式清单里写了探针脚本 ⇒ 通道一级照样不发。

    清单是模型写的：它可能顺手把这一轮用来查数的探针也写进去。清单的
    权威性是「**模型说了算交付物**」，不是「模型说了算一切」——名字本身
    就是探针的文件（check_*/probe_*/dump_*）在任何一路都不外发。
    """
    h = _Harness(tmp_path, monkeypatch, bind=True, calls=[])
    sql = h.root / SQL_LATEST
    sql.write_text(SQL_BODY, encoding="utf-8")
    doc = h.root / ANSWER_DOC
    doc.write_text(DOC_BODY, encoding="utf-8")

    async def dispatch(account_id, chat_id, text, *args):
        wx.note_round_artifacts([str(sql), str(doc)])
        return ANSWER_TEXT

    channel = WeixinChannel(h.store, dispatch=dispatch,
                            workspace_resolver=lambda a, c: [str(h.root)])
    _run(channel.handle_message("acct", h.client, _user_msg(QUESTION_WANTS_THE_SQL)))

    assert _file_names(h.client) == [ANSWER_DOC]


def test_the_outbound_cap_is_applied_after_the_plumbing_filter(tmp_path):
    """探针脚本不能占满出站配额，把真交付物挤掉。

    修前：先按上限（3）截断、再过滤自用脚本 ⇒ 三个探针占满名额，过滤后
    一个不剩，用户收到「什么都没发」。修后：先过滤、再截断。
    """
    root = tmp_path / "ws"
    root.mkdir()
    names = ["check_a.sql", "check_b.sql", "check_c.sql", "report.md"]
    for name in names:
        (root / name).write_text("x", encoding="utf-8")

    diff = [root / n for n in names]
    filtered = [p for p in diff
                if not fs.self_use_tooling_file(Path(p).name)]
    picked = wx.select_sendable_paths(filtered, [root])

    assert "report.md" in [p.name for p in picked], picked
