"""chatbot 通道把本轮产物当**附件**推回：微信入口全链路（全部离线）。

背景（截图里真实发生的事）：用户在微信里要一份表格报告，通用车道（chatbot
车道）真的把 ``erp-market-report.xlsx`` 写出来了，但回复原文是「这个通道不支持
附件推送，所以我放一份到你的桌面」—— 文件于是被丢到了工作区之外（桌面），
用户什么都没收到。

根因两条，这份测试各钉一边：

* **接线上**：chat 车道的产物原本只进了 ``artifacts_out`` / 总线 ``metadata``，
  没有任何「发出去」的步骤。通道那侧的发文件能力（``kairos.weixin_ilink``）只
  靠**快照差集**挑候选 —— 而**本轮第一条消息**（项目/工作树是 dispatch 内才建
  出来的）没有可信基线（``baseline_ok=False``），差集整条路是关的，于是「刚生成
  的文件」发不出去。现在通用车道把 ``run_chat_reply`` 的 artifacts 直接登记给
  通道（``note_round_artifacts``），与差集/启发式**同一套安全门**合并后发送。
* **提示词上**：车道必须知道「产物会自动作为附件推回」，且不许把文件写到工作区
  之外去绕（源码级守卫见最后一段）。

不联网、不碰真微信：CDN 上传注入假 ``poster``，客户端是假的，全部路径在
``tmp_path`` 下。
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
import kairos.skeleton.general_tools as gt  # noqa: E402
import kairos.skeleton.service as svc  # noqa: E402
import kairos.weixin_ilink as wx  # noqa: E402
import kairos.weixin_ilink_parts.media_cdn as mcdn  # noqa: E402  # the CDN seam now lives here
from api.routes.weixin import make_dispatch, make_workspace_resolver  # noqa: E402
from kairos.llm.base import LLMResponse, ToolCall  # noqa: E402
from kairos.weixin_ilink import WeixinAccountStore, WeixinChannel  # noqa: E402

#: 一条会被任务路由器判到**通用车道**的请求（不含编码词表里的词，工作区是空的
#: 文档目录）。就是截图里那类请求的形状。
CHAT_REQUEST = "把上个季度的市场数据整理成一份 Excel 表格报告发我"
#: 通用车道最后给用户的一句话（**不点名文件**，所以文本启发式挑不出任何东西）。
CHAT_ANSWER = "已经生成好了，请查收。"

XLSX = "erp-market-report.xlsx"


# --------------------------------------------------------------------- 假件

class _WriteClient:
    """假 tool client：按脚本回放 ``(tool, args)``，用完就给定一句回答。"""

    def __init__(self, *calls, answer: str = CHAT_ANSWER) -> None:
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


def _write(path: str, content: str = "market,share\nA,10\n"):
    return ("file_write", {"path": path, "content": content})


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

    def __init__(self) -> None:
        self.calls: List[tuple] = []

    async def __call__(self, url: str, ciphertext: bytes) -> str:
        self.calls.append((url, ciphertext))
        return "DL-PARAM"


class _Collector:
    """假「出站发送」捕获器：记每一次真正发出的文件项（猴补在 CDN 上传那一步）。

    与 ``_UploadClient`` 的区别：这里捕的是**发送函数被调用**这件事本身，
    哪怕后面的假客户端行为被改坏了也数得准。
    """

    def __init__(self) -> None:
        self.calls: List[str] = []

    def install(self, monkeypatch) -> "_Collector":
        real = wx.upload_file_to_cdn

        async def _spy(path, **kwargs):
            self.calls.append(str(Path(str(path)).name))
            return await real(path, **kwargs)

        monkeypatch.setattr(wx, "upload_file_to_cdn", _spy)
        return self


def _user_msg(text: str) -> dict:
    return {"message_type": 1, "from_user_id": "user-1", "to_user_id": "bot",
            "context_token": "CTX",
            "item_list": [{"type": 1, "text_item": {"text": text}}]}


def _file_names_messages(client: _UploadClient) -> List[str]:
    out: List[str] = []
    for m in client.sent:
        for it in (m.get("item_list") or []):
            if it.get("type") == 4:
                out.append(it["file_item"]["file_name"])
    return out


def _text_messages(client: _UploadClient) -> List[str]:
    out: List[str] = []
    for m in client.sent:
        for it in (m.get("item_list") or []):
            if it.get("type") == 1:
                out.append(it["text_item"]["text"])
    return out


def _item_type_order(client: _UploadClient) -> List[int]:
    """每条消息第一个 item 的 type（4=文件，1=文本）—— 证明「文件先于文字」。"""
    out: List[int] = []
    for m in client.sent:
        items = m.get("item_list") or []
        if items:
            out.append(items[0].get("type"))
    return out


def _run(coro):
    return asyncio.run(coro)


# --------------------------------------------------------------------- 夹具

class _Harness:
    """一条微信会话：真 dispatch（api/routes/weixin.py）+ 真通道 + 真围墙解析器。

    ``bind=False`` 复刻**本轮第一条消息**：进来时这个聊天对象还没绑定项目，
    项目是 dispatch 内才建出来并绑定的 —— 通道拍基线时拿到的是**空根**，
    于是快照差集这条路整条是关的（生产里就是这样）。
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
        self.bind = bind
        self.dispatch = make_dispatch(self.orch, self.store)
        # 真围墙解析器（读绑定表）—— 生产里 app.py 注入的就是它。
        self.resolver = make_workspace_resolver(self.orch, self.store)
        self.client = _UploadClient()
        self.poster = _Poster()
        monkeypatch.setattr(mcdn, "_httpx_post_cdn", self.poster)
        monkeypatch.setattr(svc, "default_tool_client",
                            lambda: _WriteClient(*calls))
        monkeypatch.setattr(svc, "default_generator", lambda: None)
        self.monkeypatch = monkeypatch

    def send(self, text: str = CHAT_REQUEST,
             client: _UploadClient = None):
        client = client or self.client
        channel = WeixinChannel(self.store, dispatch=self.dispatch,
                                workspace_resolver=self.resolver)
        reply = _run(channel.handle_message("acct", client, _user_msg(text)))
        return reply, client

    def file_on_disk(self, rel: str) -> Path:
        return self.root / rel


@pytest.fixture
def first_message(tmp_path, monkeypatch):
    """本轮第一条消息 + 假 tool client 写一个 .xlsx（截图里的形状）。"""
    return _Harness(tmp_path, monkeypatch, bind=False, calls=[_write(XLSX)])


# ============================================== ① 产出 → 出站发送被调用一次

def test_chat_lane_artifact_is_pushed_back_as_an_attachment(first_message,
                                                            monkeypatch,
                                                            caplog):
    """红→绿的主用例：chat 车道写了文件 ⇒ 出站发送被调用**一次**且带正确路径。

    修前：产物只进了 artifacts（登记没人接），差集又因为「第一条消息没有可信
    基线」整条关掉 ⇒ 一个附件都不发（``_Collector.calls == []``）。
    修后：通用车道把 artifacts 登记给通道 ⇒ 文件真的发出去。
    """
    collector = _Collector().install(monkeypatch)

    with caplog.at_level(logging.INFO, logger="kairos.weixin_ilink"):
        reply, client = first_message.send()

    # 通用车道确实产出了文件，而且落在项目工作区里
    assert first_message.file_on_disk(XLSX).is_file()
    # ① 出站发送被调用一次
    assert collector.calls == [XLSX]
    # ③ 最终发出去的附件列表：就是那份文件，且**先附件、后文字**
    assert _file_names_messages(client) == [XLSX]
    assert _item_type_order(client) == [4, 1]
    # 文字回复照旧，一个字都不变
    assert reply == CHAT_ANSWER
    assert _text_messages(client) == [CHAT_ANSWER]
    # 可判定信号：候选来自**显式产物**这一路（touched=0 —— 第一条消息没有基线）
    joined = "\n".join(r.message for r in caplog.records)
    assert "出站文件候选" in joined and "explicit=1" in joined
    assert "出站文件实发 sent=1/1" in joined


def test_the_bound_chat_still_delivers_the_explicit_artifact(tmp_path,
                                                             monkeypatch):
    """已绑定的会话（有基线）也照旧发 —— 新信号不覆盖旧行为。"""
    h = _Harness(tmp_path, monkeypatch, bind=True, calls=[_write(XLSX)])
    reply, client = h.send()
    assert _file_names_messages(client) == [XLSX]
    assert reply == CHAT_ANSWER


def test_a_text_only_turn_sends_no_attachment(tmp_path, monkeypatch):
    """没有产物的闲聊 ⇒ 不发任何文件，也不多发消息。"""
    h = _Harness(tmp_path, monkeypatch, bind=True, calls=[])
    reply, client = h.send("你好呀")
    assert _file_names_messages(client) == []
    assert client.upload_calls == []
    assert len(client.sent) == 1 and reply


# ============================================== ② 忽略名单里的产物不发

IGNORED_RELS = (
    "runs/run-1.json",            # 运行记录（.kairos 运行时目录）
    "attachments/in.pdf",         # 入站附件暂存（用户自己刚发进来的）
    "scratch.tmp",                # 临时文件后缀
    "node_modules/pkg/index.js",  # 依赖
    ".venv/lib/site.py",          # 虚拟环境
    "dist/bundle.js",             # 构建产物
)


def test_ignored_paths_are_not_sent_even_when_explicitly_reported(tmp_path,
                                                                 monkeypatch):
    """忽略名单是**出站统一门**的一道：显式报上来的产物也要过。

    快照自己会跳过这些目录/后缀，所以差集永远不会给出它们；但「显式产物」是
    另一条路（模型报上来的路径），必须在同一道门里挡掉 —— 否则 ``runs/`` /
    ``attachments/`` / ``*.tmp`` 会被弹回给用户。
    """
    h = _Harness(tmp_path, monkeypatch, bind=True, calls=[])
    good = h.file_on_disk(XLSX)
    good.write_text("market,share\n", encoding="utf-8")
    ignored = []
    for rel in IGNORED_RELS:
        p = h.root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("x", encoding="utf-8")
        ignored.append(str(p))

    # 单元一级：同一道门（select_sendable_paths）对显式路径的判定
    picked = wx.select_sendable_paths(ignored + [str(good)], [str(h.root)])
    assert picked == [good]

    # 端到端一级：通道收下这些显式产物 → 只发那一个合格的
    async def dispatch(account_id, chat_id, text, *args):
        wx.note_round_artifacts(ignored + [str(good)])
        return "已经生成好了，请查收。"

    channel = WeixinChannel(h.store, dispatch=dispatch,
                            workspace_resolver=lambda a, c: [str(h.root)])
    _run(channel.handle_message("acct", h.client, _user_msg("给我报告")))
    assert _file_names_messages(h.client) == [XLSX]


def test_a_reply_that_names_an_ignored_file_does_not_send_it(tmp_path,
                                                             monkeypatch):
    """文本启发式那一路同样过忽略名单（回复里点名 ``runs/`` 里的东西也不发）。"""
    h = _Harness(tmp_path, monkeypatch, bind=True, calls=[])
    (h.root / "runs").mkdir()
    (h.root / "runs" / "run-1.json").write_text("{}", encoding="utf-8")
    (h.root / XLSX).write_text("market\n", encoding="utf-8")

    picked = wx.resolve_sendable_files(f"见 runs/run-1.json 和 {XLSX}，请查收。",
                                       h.root)
    assert [p.name for p in picked] == [XLSX]


# ============================================== ③ 凭据闸：坚决不发

CREDENTIAL_RELS = (".env", "settings.json", "id_rsa", "data/creds.db",
                   "deploy/server.pem")


def test_credential_shaped_artifacts_are_never_sent(tmp_path, monkeypatch):
    """名字/后缀像凭据 ⇒ 一个都不发（文本回复照旧），正常报告照发。"""
    h = _Harness(tmp_path, monkeypatch, bind=True, calls=[])
    good = h.file_on_disk(XLSX)
    good.write_text("market,share\n", encoding="utf-8")
    secrets = []
    for rel in CREDENTIAL_RELS:
        p = h.root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("API_KEY=sk-abcdefghijklmnopqrst\n", encoding="utf-8")
        # 先自证这道闸有牙齿（否则测试本身没有意义）
        assert wx._refuse_to_send(p) is True, f"{rel} 应该被拒"
        secrets.append(str(p))

    assert wx.select_sendable_paths(secrets, [str(h.root)]) == []

    async def dispatch(account_id, chat_id, text, *args):
        wx.note_round_artifacts(secrets + [str(good)])
        return CHAT_ANSWER

    channel = WeixinChannel(h.store, dispatch=dispatch,
                            workspace_resolver=lambda a, c: [str(h.root)])
    _run(channel.handle_message("acct", h.client, _user_msg("给我报告")))
    assert _file_names_messages(h.client) == [XLSX]        # 只有报告出去了
    assert _text_messages(h.client) == [CHAT_ANSWER]


def test_an_artifact_outside_the_wall_is_never_sent(tmp_path, monkeypatch):
    """工作区之外的产物（桌面形状）不进候选 —— 登记的路径也要过围墙。"""
    h = _Harness(tmp_path, monkeypatch, bind=True, calls=[])
    outside = tmp_path / "DESKTOP-LIKE"
    outside.mkdir()
    (outside / XLSX).write_text("x", encoding="utf-8")
    monkeypatch.delenv("KAIROS_FULL_ACCESS", raising=False)
    monkeypatch.setattr("kairos.tools.base.is_full_access", lambda: False)

    assert wx.select_sendable_paths([str(outside / XLSX)], [str(h.root)]) == []


# ============================================== ④ 发送抛异常 ⇒ 文字照发、不崩

def test_upload_failure_still_delivers_the_text_reply(tmp_path, monkeypatch,
                                                      caplog):
    """附件这一步炸了：不抛、不崩，文字回复照常发出（且只有一条）。"""
    h = _Harness(tmp_path, monkeypatch, bind=False, calls=[_write(XLSX)])
    h.client = _UploadClient(upload_error=RuntimeError("boom-getuploadurl"))

    with caplog.at_level(logging.INFO, logger="kairos.weixin_ilink"):
        reply, client = h.send()

    assert reply == CHAT_ANSWER
    assert _file_names_messages(client) == []
    assert _text_messages(client) == [CHAT_ANSWER]         # 文本不丢不重
    joined = "\n".join(r.message for r in caplog.records)
    # 可判定信号：候选有、发出 0 ⇒ 一条 WARNING（不是静默）
    assert "出站文件未全部发出 sent=0/1" in joined


def test_cdn_upload_failure_is_swallowed_too(tmp_path, monkeypatch):
    """CDN 那一步抛：同样只降级为纯文字回复。"""
    h = _Harness(tmp_path, monkeypatch, bind=False, calls=[_write(XLSX)])

    async def boom(url, ciphertext):
        raise RuntimeError("boom-cdn")

    monkeypatch.setattr(mcdn, "_httpx_post_cdn", boom)
    reply, client = h.send()
    assert reply == CHAT_ANSWER
    assert _text_messages(client) == [CHAT_ANSWER]


# ============================================== 登记本身：best-effort

def test_note_round_artifacts_is_a_noop_without_a_listener():
    """没有通道在监听时登记静默失效（返回 0），绝不抛、绝不影响回复。"""
    assert wx.note_round_artifacts(["/tmp/x.xlsx"]) == 0
    assert wx.note_round_artifacts(None) == 0
    assert wx.note_round_artifacts(123) == 0        # 非路径也吞掉


def test_note_round_artifacts_registers_and_dedupes():
    token = wx.round_artifacts.set([])
    try:
        assert wx.note_round_artifacts(["a", "b", "a"]) == 2
        assert wx.round_artifacts.get() == ["a", "b"]
    finally:
        wx.round_artifacts.reset(token)


# ============================================== ⑥ 提示词源码级守卫

#: 「这个通道发不了文件」这一类**错误说法**：一个字都不许再出现在提示词源码里。
FORBIDDEN_CLAIMS = (
    "不支持附件推送", "不支持发送文件", "不支持附件", "不支持上传",
    "无法发送文件", "无法上传文件", "无法发送附件", "不能发送附件",
    "does not support attachments", "no attachment support",
    "attachments are not supported", "attachment delivery is not supported",
)

#: 这类英文说法**只允许**出现在「把它否定掉」的那条规则里（前缀必须是这句）。
NEGATION_PREFIX = "never tell the user that this chat "
_CLAIM_PHRASES = ("cannot send or upload", "cannot send files",
                  "cannot upload files", "can't send files",
                  "cannot push attachments")

PROMPT_MODULES = (svc, gt, wx, wx_routes)


def _module_source(module) -> str:
    return inspect.getsource(module)


def test_no_prompt_claims_the_channel_cannot_send_files():
    for module in PROMPT_MODULES:
        src = _module_source(module).lower()
        for claim in FORBIDDEN_CLAIMS:
            assert claim.lower() not in src, (
                f"{module.__name__} 里还有「{claim}」这类错误说法")


def test_inability_phrases_only_appear_inside_the_negated_rule():
    """「发不了文件」这类字眼只许出现在「不许这么说」的那条规则里。

    逐次出现检查它的上文是不是那道否定前缀：任何**别的位置**出现「本通道发不了
    文件」都是这次修复的回归（模型很可能照着它再编一遍桌面绕法）。
    """
    for module in PROMPT_MODULES:
        src = _module_source(module).lower()
        for phrase in _CLAIM_PHRASES:
            start = 0
            while True:
                idx = src.find(phrase, start)
                if idx < 0:
                    break
                context = src[max(0, idx - len(NEGATION_PREFIX)):idx]
                assert NEGATION_PREFIX in context, (
                    f"{module.__name__} 里「{phrase}」出现在非否定上下文")
                start = idx + len(phrase)


def test_the_lane_is_told_products_go_back_as_attachments():
    prompt = svc._TOOL_CHAT_PROMPT
    assert "ATTACHMENT" in prompt.upper()                  # 产物 = 附件
    assert "automatically" in prompt                      # 自动推回
    # 「不许说发不了文件」与「不许写到工作区之外」必须明写
    assert "cannot send or upload" in prompt
    assert "outside the workspace" in prompt
    assert "desktop" in prompt.lower()

    for nudge in (gt.GENERAL_CHAT_EMPTY_ANSWER_NUDGE,
                  gt.GENERAL_CHAT_PROMISE_NUDGE):
        assert "自动作为附件推回" in nudge
        assert "工作区之外" in nudge
        assert "无法发送" in nudge


def test_the_route_hands_the_chat_artifacts_to_the_outbound_path():
    """接线守卫：路由必须把这一轮的 artifacts 登记给出站发送。"""
    src = inspect.getsource(wx_routes)
    assert "note_round_artifacts" in src
    assert "_note_artifacts_for_delivery(root, artifacts)" in src
    assert "note_round_artifacts" in inspect.getsource(wx)
    assert "artifacts=produced" in inspect.getsource(
        wx.WeixinChannel.handle_message)


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(pytest.main([__file__, "-v"]))
