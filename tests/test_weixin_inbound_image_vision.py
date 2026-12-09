"""微信入站【图片】必须作为图像 content part 交给模型 —— 全链路、全离线。

背景（用户原话）：多模态输入是**必须功能**。修前的现状：入站图片真的下载到了
项目的 ``attachments/`` 目录，也被折成了一个 ``[附件]`` 文本块进提示词，但模型
**只看到一段“有个图在某某路径”的文字**——``kairos/multimodal.py`` 里
``build_multimodal_message`` / ``load_images`` / ``estimate_openai_tokens`` 全部
写好了却没有任何调用点，图片从没作为图像 part 喂给模型。

这份测试钉四件事（都在**真实的**微信入口 ``api/routes/weixin.py::make_dispatch``
上跑，不 mock 路由本身）：

① 带图消息 → 模型实际收到的消息里**含图像 part**（不只是文本）；
② 非图附件（文件 / 视频）→ 行为**逐字不变**：只有文本块，没有图像 part；
③ 图太多 / 超预算 → **确定行为**（只传前 N 张）+ 一条点名的 WARNING，**不静默**；
④ 模型不支持视觉 → **明确降级**：只发文本 + 一条 WARNING，绝不假装看见了。

外加工具路径兼容（④ 的一部分）：无论是否注入了图像 part，提示词里那份**路径**
都在，模型仍能用工具按相对路径打开文件。

不联网、不碰真微信：假 CDN 取字节、假账号库、假项目、假模型客户端。
"""
from __future__ import annotations

import asyncio
import base64
import logging
import struct
import sys
import zlib
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import api.routes.weixin as wx  # noqa: E402
import kairos.skeleton.service as svc  # noqa: E402
import kairos.multimodal as mm  # noqa: E402
from kairos.llm.base import LLMConfig, LLMResponse  # noqa: E402
from kairos.weixin_ilink import (  # noqa: E402
    WeixinAccountStore,
    download_media_to,
    extract_media_refs,
)

# ---------------------------------------------------------------------------
# 一张真 PNG（stdlib 生成：zlib + 手写 IHDR/IDAT/IEND；不用 PIL、不用用户数据）
# ---------------------------------------------------------------------------

PNG_BYTES = 64 * 1024      # ~64 KiB：够大到 token 预算能算出来，仍是“小图”


def make_png(w: int = 64, h: int = 64) -> bytes:
    raw = b""
    for _y in range(h):
        row = bytes([(_y * 3) % 256]) * (w * 3)
        raw += b"\x00" + row                       # filter 0, RGB

    def chunk(tag: bytes, data: bytes) -> bytes:
        body = tag + data
        return struct.pack(">I", len(data)) + body + struct.pack(
            ">I", zlib.crc32(body) & 0xFFFFFFFF)

    ihdr = struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr)
            + chunk(b"IDAT", zlib.compress(raw, 9)) + chunk(b"IEND", b""))


PNG = make_png()
assert len(PNG) > 200 and PNG.startswith(b"\x89PNG\r\n\x1a\n")
KEY = bytes(range(16))
KEY_HEX = KEY.hex()

#: A message text with **no coding-intent word** (the router's vocabulary has
#: 「文件」/「代码」/「脚本」… — any of those would send the turn to the Coder lane,
#: which is text-only by design). Keeps these tests on the general lane.
NEUTRAL_TEXT = "帮我看看这份资料"


def _aes_ecb_encrypt(data: bytes, key: bytes = KEY) -> bytes:
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    pad = 16 - (len(data) % 16)
    body = data + bytes([pad]) * pad
    enc = Cipher(algorithms.AES(key), modes.ECB()).encryptor()
    return enc.update(body) + enc.finalize()


class _Fetcher:
    """假 CDN：按 URL 返回预置字节（同样的密文就够，落盘内容一致）。"""

    def __init__(self, payload: bytes) -> None:
        self.payload = payload
        self.urls: List[str] = []

    async def __call__(self, url: str, max_bytes: int) -> bytes:
        self.urls.append(url)
        return self.payload


def _image_msg(n: int = 1) -> Dict[str, Any]:
    items = []
    for i in range(n):
        items.append({"type": 2, "image_item": {
            "aeskey": KEY_HEX,
            "media": {"encrypt_query_param": f"EQP-IMG-{i}"}}})
    return {"message_type": 1, "from_user_id": "user-1", "to_user_id": "bot",
            "item_list": items}


def _file_msg(name: str = "季度报告.pdf", eqp: str = "EQP-FILE") -> Dict[str, Any]:
    return {"message_type": 1, "from_user_id": "user-1", "to_user_id": "bot",
            "item_list": [{"type": 4, "file_item": {
                "file_name": name,
                "media": {"encrypt_query_param": eqp,
                          "aes_key": base64.b64encode(KEY_HEX.encode()).decode()}}}]}


# ---------------------------------------------------------------------------
# 捕获模型客户端 / 假项目
# ---------------------------------------------------------------------------

class CapturingClient:
    """记录模型实际收到什么消息的假客户端（带视觉能力广告位）。"""

    def __init__(self, *, model: str, vision: Optional[bool] = None) -> None:
        self.model = model
        self.provider_name = "openai"
        if vision is not None:
            self.supports_vision = vision
        self.calls: List[Any] = []

    async def complete(self, messages, tools=None):
        self.calls.append(messages)
        return LLMResponse(content="（测试回复）", model=self.model)

    @property
    def user_content(self):
        """本轮第一条 user 消息的 content（str 或 content parts 列表）。"""
        for m in self.calls[0]:
            if getattr(m, "role", "") == "user":
                return m.content
        raise AssertionError("no user message captured")


class _FakeCoder:
    def __init__(self) -> None:
        self.seen: List[str] = []

    async def chat(self, text: str, **kw: Any) -> str:
        self.seen.append(text)
        return f"coder: {text}"


class _FakeProject:
    def __init__(self, work_dir: Path) -> None:
        self.id = "p1"
        self.name = "微信 · vision 测试"
        self.work_dir = str(work_dir)
        self.workspace = work_dir
        self.coder = _FakeCoder()
        self.runtime = None
        self.loop_task = None


class _FakeOrch:
    def __init__(self, project: _FakeProject) -> None:
        self._p = project
        self._db = None
        self.message_bus = None

    def get_project(self, pid: str):
        return self._p if pid == self._p.id else None

    def create_project(self, name: str, description: str = "", work_dir: str = ""):
        return self._p

    def list_projects(self):
        return [self._p]


def _run(coro):
    return asyncio.run(coro)


class Harness:
    """真 dispatch + 假 CDN + 捕获模型；一个场景一次构造。"""

    def __init__(self, tmp_path: Path, monkeypatch, *, model: str,
                 vision: Optional[bool] = None) -> None:
        self.root = tmp_path / "ws"
        self.root.mkdir()
        self.project = _FakeProject(self.root)
        self.client = CapturingClient(model=model, vision=vision)
        self.store = WeixinAccountStore(tmp_path / "wx.db")
        _run(self.store.init())
        _run(self.store.upsert_account("acct-1", token="T", status="online"))
        # 假 CDN：路由里的真 download_media_to 用注入的取字节函数。
        real = download_media_to
        fetcher = _Fetcher(_aes_ecb_encrypt(PNG))

        async def _patched(ref, dest_dir, **kw):
            return await real(ref, dest_dir, fetcher=fetcher, **kw)

        monkeypatch.setattr(wx, "download_media_to", _patched)
        monkeypatch.setattr(svc, "default_tool_client", lambda: self.client)
        self.dispatch = wx.make_dispatch(_FakeOrch(self.project), self.store)

    def send(self, msg: Dict[str, Any], text: str = "这张图片里有什么？") -> None:
        _run(self.dispatch("acct-1", "user-1", text,
                           extract_media_refs(msg)))

    def attachments_on_disk(self) -> List[Path]:
        d = self.root / "attachments"
        return list(d.iterdir()) if d.exists() else []


# ===========================================================================
# ① 带图消息 → 模型收到图像 content part
# ===========================================================================

def test_inbound_image_reaches_the_model_as_an_image_part(tmp_path, monkeypatch):
    """红→绿主用例：微信来一张图，模型这一轮实际收到的消息里必须有图像 part。"""
    h = Harness(tmp_path, monkeypatch, model="gpt-4o", vision=True)
    h.send(_image_msg())

    # 真图落盘了
    saved = h.attachments_on_disk()
    assert len(saved) == 1 and saved[0].read_bytes() == PNG

    # 模型收到的是 content parts（不是纯文本），且含 image_url
    content = h.client.user_content
    assert isinstance(content, list), \
        f"模型仍只收到文本（content={type(content).__name__}）—— 图没被看见"
    types = [p.get("type") for p in content if isinstance(p, dict)]
    assert "text" in types and "image_url" in types, types

    # 图像 part 是真实的 data: URL，且是我们那张真 PNG
    img_part = next(p for p in content if p.get("type") == "image_url")
    url = img_part["image_url"]["url"]
    assert url.startswith("data:image/png;base64,")
    assert base64.b64decode(url.split(",", 1)[1]) == PNG


def test_the_image_part_carries_the_users_text_too(tmp_path, monkeypatch):
    h = Harness(tmp_path, monkeypatch, model="gpt-4o", vision=True)
    h.send(_image_msg(), text="这张图片里有什么？")

    parts = h.client.user_content
    text_part = next(p for p in parts if p.get("type") == "text")
    assert "这张图片里有什么？" in text_part["text"]


# ===========================================================================
# ④(工具路径兼容) 路径仍在 —— 模型仍可用工具去读
# ===========================================================================

def test_the_prompt_keeps_the_image_path_even_when_injected(tmp_path, monkeypatch):
    """注入图像 part 的同时，提示词里的 [附件] 路径块**不变**（工具仍可读）。"""
    h = Harness(tmp_path, monkeypatch, model="gpt-4o", vision=True)
    h.send(_image_msg())

    text_part = next(p for p in h.client.user_content if p.get("type") == "text")
    assert "[附件" in text_part["text"]              # Web 同一套附件块
    assert "- attachments/" in text_part["text"]     # 相对路径仍在
    rel = text_part["text"].split("- attachments/")[1].split(" ")[0].strip()
    assert (h.root / "attachments" / rel).is_file()  # 工具按相对路径能读到


# ===========================================================================
# ② 非图附件 → 行为逐字不变（没有图像 part）
# ===========================================================================

def test_a_non_image_attachment_stays_text_only(tmp_path, monkeypatch, caplog):
    """文件/视频附件：只走「路径 + 附件文本块」，**绝不**出现图像 part。"""
    h = Harness(tmp_path, monkeypatch, model="gpt-4o", vision=True)
    with caplog.at_level(logging.WARNING):
        h.send(_file_msg("季度报告.pdf"), text=NEUTRAL_TEXT)

    content = h.client.user_content
    assert isinstance(content, str), "非图附件不该产生 content parts"
    assert NEUTRAL_TEXT in content
    assert "[附件" in content and "- attachments/" in content
    # 文件真的落盘
    names = [p.name for p in h.attachments_on_disk()]
    assert names == ["季度报告.pdf"]
    # 没有任何“图片”相关的告警
    assert not any("inbound image" in r.message for r in caplog.records)


def test_fold_of_a_non_image_is_byte_for_byte_the_prompt(tmp_path, monkeypatch):
    """模型收到的文本 == 直接调 fold 得到的文本（fold 没被上层改写）。"""
    h = Harness(tmp_path, monkeypatch, model="gpt-4o", vision=True)
    h.send(_file_msg(), text=NEUTRAL_TEXT)

    # Same fold, once, in a pristine workspace (so no collision-suffix in the
    # filename) -- the model must have received exactly that text.
    other = tmp_path / "other"
    other.mkdir()
    prompt, images = _run(wx._fold_inbound_media(
        _FakeProject(other), NEUTRAL_TEXT, extract_media_refs(_file_msg())))
    assert images == []                              # 非图 → 没有 ImageAttachment
    assert h.client.user_content == prompt            # 逐字一致


# ===========================================================================
# ③ 图太多 / 超预算 → 确定行为 + 点名告知（不许静默）
# ===========================================================================

def test_too_many_images_is_bounded_and_reported(tmp_path, monkeypatch, caplog):
    """超过数量上限 → 只传前 N 张，并在 WARNING 里点名丢了几张。"""
    n = mm.MAX_PROMPT_IMAGES + 2
    h = Harness(tmp_path, monkeypatch, model="gpt-4o", vision=True)
    with caplog.at_level(logging.WARNING, logger="kairos.skeleton.service"):
        h.send(_image_msg(n))

    parts = h.client.user_content
    images = [p for p in parts if p.get("type") == "image_url"]
    assert len(images) == mm.MAX_PROMPT_IMAGES       # 确定的截断：前 N 张

    joined = "\n".join(r.message for r in caplog.records)
    assert "2 of %d inbound image(s) dropped" % n in joined
    assert "数量上限" in joined                       # 说清为什么丢


def test_budget_selection_is_deterministic():
    """单元级：select_images_within_budget 只取前 N 张，且给出丢弃原因。"""
    def _att(name: str, size: int) -> mm.ImageAttachment:
        return mm.ImageAttachment(mime_type="image/png", base64_data="x",
                                  size_bytes=size, filename=name)

    imgs = [_att(f"i{i}.png", 1000) for i in range(5)]
    kept, dropped = mm.select_images_within_budget(imgs, max_images=2)
    assert [i.filename for i in kept] == ["i0.png", "i1.png"]
    assert [i.filename for i, _ in dropped] == ["i2.png", "i3.png", "i4.png"]
    assert all("数量上限" in reason for _, reason in dropped)

    # token 预算：第一张永远保留（否则一张都看不见），之后超预算的丢并说明
    big = [_att("a.png", 1024 * 1024) for _ in range(3)]   # 每张 ~835 tokens
    kept2, dropped2 = mm.select_images_within_budget(big, budget_tokens=1500)
    assert len(kept2) == 1
    assert len(dropped2) == 2 and all("token 预算" in r for _, r in dropped2)
    assert mm.describe_image_drops(dropped2)             # 有可读的一句话


# ===========================================================================
# ④ 模型不支持视觉 → 明确降级 + 报告（绝不假装看见了）
# ===========================================================================

def test_a_text_only_model_gets_text_and_a_clear_warning(tmp_path, monkeypatch,
                                                         caplog):
    h = Harness(tmp_path, monkeypatch, model="deepseek-chat", vision=False)
    with caplog.at_level(logging.WARNING, logger="kairos.skeleton.service"):
        h.send(_image_msg())

    content = h.client.user_content
    assert isinstance(content, str), "不支持视觉的模型不该收到 content parts"
    assert "[附件" in content                        # 路径块照旧（可被工具读）

    joined = "\n".join(r.message for r in caplog.records)
    assert "NOT injected" in joined and "deepseek-chat" in joined
    assert "not vision-capable" in joined            # 说清原因，不静默


def test_model_supports_vision_is_a_fail_closed_allowlist():
    assert mm.model_supports_vision("gpt-4o") is True
    assert mm.model_supports_vision("claude-sonnet-4-20250514") is True
    assert mm.model_supports_vision("deepseek-flash") is True       # 官方 Vision 模型
    assert mm.model_supports_vision("deepseek-chat") is False
    assert mm.model_supports_vision("deepseek-reasoner") is False
    assert mm.model_supports_vision("") is False
    assert mm.model_supports_vision("totally-unknown-model") is False


def test_an_explicit_config_flag_can_opt_a_custom_endpoint_in():
    """显式 supports_vision=True 覆盖名字推断 —— 自定义端点也能开视觉。"""
    provider = type("P", (), {"config": LLMConfig(
        provider="openai", model="my-corp-model", api_key="k",
        supports_vision=True)})()
    client = svc._provider_tool_client(provider)
    assert client.model == "my-corp-model"
    assert client.supports_vision is True

    provider2 = type("P", (), {"config": LLMConfig(
        provider="openai", model="my-corp-model", api_key="k",
        supports_vision=False)})()
    assert svc._provider_tool_client(provider2).supports_vision is False

    # 未设置 → 按名字推断（未知模型 → False，fail-closed）
    provider3 = type("P", (), {"config": LLMConfig(
        provider="openai", model="my-corp-model", api_key="k")})()
    assert svc._provider_tool_client(provider3).supports_vision is False


# ===========================================================================
# 接线守卫：所有路径都真的把 images 串起来了
# ===========================================================================

def test_the_entry_threads_images_all_the_way():
    import inspect
    wx_src = inspect.getsource(wx)
    assert "images=images" in wx_src                     # dispatch → _answer_message
    assert "images=images, project_id=project.id" in wx_src   # → run_chat_reply
    svc_src = inspect.getsource(svc)
    assert "_prepare_inbound_images" in svc_src
    assert "images=images, image_provider=image_provider" in svc_src
    gsrc = inspect.getsource(svc.run_chat_reply)
    assert "_prepare_inbound_images" in gsrc


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(pytest.main([__file__, "-v"]))
