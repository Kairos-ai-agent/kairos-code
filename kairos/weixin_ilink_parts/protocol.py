"""iLink 协议层：常量、消息类型、错误与纯函数。

从 ``kairos/weixin_ilink.py`` 拆出（原本 2917 行 / 134 KB 的单文件）。这里
只放**不碰网络、不碰磁盘**的东西：网关常量、``MessageType`` 这类枚举、错误
类型、客户端版本与 UIN 的编码、以及出站文本的构造与分段。

为什么单独一层：这些定义是「腾讯插件源码怎么说」的唯一副本，改协议时只需要
看这一个文件；而通道（长轮询、登录、投递）动的是流程，两者混在一起时任何
一次协议改动都要在一个 3000 行的文件里找。
"""
from __future__ import annotations

import base64
import inspect
import json
import logging
import os
import re
import secrets
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

__all__ = [
    "API_TIMEOUT",
    "DEFAULT_BOT_AGENT",
    "DEFAULT_BOT_TYPE",
    "ILINK_APP_ID",
    "ILINK_BASE_URL",
    "ILINK_CHANNEL_VERSION",
    "ILINK_CLIENT_VERSION",
    "ILinkApiError",
    "ILinkAuthError",
    "ILinkError",
    "ILinkTimeoutError",
    "LIGHT_TIMEOUT",
    "LOGIN_STATUSES",
    "LONG_POLL_TIMEOUT",
    "MessageItemType",
    "MessageState",
    "MessageType",
    "TypingStatus",
    "WEIXIN_CDN_BASE_URL",
    "WEIXIN_MEDIA_MAX_BYTES",
    "WEIXIN_STREAM_DELAY_ENV",
    "WEIXIN_STREAM_DELAY_MS",
    "WEIXIN_STREAM_ENV",
    "WEIXIN_STREAM_MAX_CHUNKS",
    "WEIXIN_STREAM_MAX_CHUNKS_HARD_LIMIT",
    "WEIXIN_STREAM_REMAINDER_RETRIES",
    "WEIXIN_STREAM_SHORT_MAX_CHARS",
    "_ASCII_SENTENCE_END",
    "_CJK_SENTENCE_END",
    "_FENCE_RE",
    "_LOSSLESS_ID_FIELDS",
    "_MEDIA_ITEM_FIELDS",
    "_MEDIA_LABELS",
    "_callable_accepts_media",
    "_line_cut_allowed",
    "_normalize_base_url",
    "_pick_cut",
    "_scan_cut_positions",
    "_stream_delay_seconds",
    "build_client_id",
    "build_client_version",
    "build_text_message",
    "extract_text",
    "is_user_message",
    "parse_weixin_api_json",
    "random_wechat_uin",
    "split_reply_for_delivery",
    "stream_max_chunks",
]

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

#: iLink 网关根地址（协议里叫 baseUrl）。
ILINK_BASE_URL = "https://ilinkai.weixin.qq.com"

#: ``iLink-App-Id``。官方插件 package.json 顶层 ``ilink_appid`` 字段。
ILINK_APP_ID = "bot"

#: ``base_info.channel_version`` —— 对齐官方插件版本。
ILINK_CHANNEL_VERSION = "2.4.9"

#: ``iLink-App-ClientVersion``：uint32 ``0x00MMNNPP``，2.4.9 → 0x00020409。
ILINK_CLIENT_VERSION = 0x00020409

#: 扫码接口的 bot_type（本通道用的类型）。
DEFAULT_BOT_TYPE = "3"

#: 没有配置时的 ``base_info.bot_agent``（仅用于服务端观测，不参与鉴权）。
DEFAULT_BOT_AGENT = "Kairos"

#: 三类超时（秒）。长轮询请求服务端会压住连接，客户端到点自己放行。
LONG_POLL_TIMEOUT = 35.0
API_TIMEOUT = 15.0
LIGHT_TIMEOUT = 10.0

#: 扫码状态机取值，来自 ``login-qr.ts``。
LOGIN_STATUSES = (
    "wait",              # 等待扫码
    "scaned",            # 已扫码，等待确认
    "confirmed",         # 已确认，返回 token
    "expired",           # 二维码过期
    "scaned_but_redirect",  # 已扫码，需要切到 redirect_host 继续轮询
    "need_verifycode",   # 需要用户输入配对数字
    "verify_code_blocked",  # 多次输错被锁
    "binded_redirect",   # 该 bot 已绑定过
)

#: proto: MessageType
MessageType = {"NONE": 0, "USER": 1, "BOT": 2}
#: proto: MessageItemType
MessageItemType = {
    "NONE": 0, "TEXT": 1, "IMAGE": 2, "VOICE": 3, "FILE": 4, "VIDEO": 5,
    "TOOL_CALL_START": 11, "TOOL_CALL_RESULT": 12,
}
#: proto: MessageState
MessageState = {"NEW": 0, "GENERATING": 1, "FINISH": 2}
#: proto: TypingStatus
TypingStatus = {"TYPING": 1, "CANCEL": 2}

_MEDIA_LABELS = {
    MessageItemType["IMAGE"]: "[图片]",
    MessageItemType["VIDEO"]: "[视频]",
    MessageItemType["FILE"]: "[文件]",
    MessageItemType["VOICE"]: "[语音]",
}

# ---------------------------------------------------------------------------
# 入站媒体（图片 / 文件 / 视频）—— 协议常量
# ---------------------------------------------------------------------------
#
# 事实来源：官方 MIT 许可插件 ``@tencent-weixin/openclaw-weixin@2.4.9`` 的
# TypeScript 源码（本地只读副本，**代码不搬进本仓库**）：
#
# * item 形状 / 字段名        ``media/media-download.js``
# * CDN 下载 URL 形状         ``cdn/cdn-url.js`` + ``auth/accounts.js:CDN_BASE_URL``
# * AES-128-ECB + key 解析    ``cdn/aes-ecb.js`` + ``cdn/pic-decrypt.js``
# * 单媒体大小上限            ``channel.js`` configSchema ``maxSingleMediaBytes``
#                             （默认 26214400 = 25 MiB）
#
# 我们**没有**真实 iLink 入站响应样本：以上是照源码推断的字段名/形状，
# 与真实网关是否逐字一致未经实测（见模块末的“未经真样本验证”说明）。

#: 微信 CDN 根地址（官方 ``auth/accounts.js:9`` 的 ``CDN_BASE_URL``）。
WEIXIN_CDN_BASE_URL = "https://novac2c.cdn.weixin.qq.com/c2c"

#: 单个媒体文件大小上限：25 MiB（官方 ``maxSingleMediaBytes`` 默认值）。
WEIXIN_MEDIA_MAX_BYTES = 26214400

#: 我们要下载的媒体类型 → (分类名, item 里的子对象字段名)。
#: VOICE 不在本轮范围：语音已有转写文本兜底（``voice_item.text``）。
#: Typed explicitly: the lookup below passes the raw JSON ``type`` value,
#: which is optional, and an inferred dict would demand a plain ``int`` key.
_MEDIA_ITEM_FIELDS: Dict[Optional[int], Tuple[str, str]] = {
    MessageItemType["IMAGE"]: ("image", "image_item"),
    MessageItemType["VIDEO"]: ("video", "video_item"),
    MessageItemType["FILE"]: ("file", "file_item"),
}


# ---------------------------------------------------------------------------
# 错误
# ---------------------------------------------------------------------------

class ILinkError(RuntimeError):
    """iLink 通道的通用错误。"""


class ILinkTimeoutError(ILinkError):
    """请求超时（长轮询里属正常控制流，由调用方决定怎么处理）。"""


class ILinkAuthError(ILinkError):
    """鉴权失败：HTTP 401/403，或服务端 ``errcode=-14``（session timeout）。"""


class ILinkApiError(ILinkError):
    """服务端返回了非零 ``ret`` / ``errcode``。"""

    def __init__(self, message: str, *, ret: Optional[int] = None,
                 errcode: Optional[int] = None) -> None:
        super().__init__(message)
        self.ret = ret
        self.errcode = errcode


# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------

def build_client_version(version: str) -> int:
    """把 ``"2.4.9"`` 编成 uint32 ``0x00MMNNPP``（高 8 位固定为 0）。"""
    parts = (version or "0.0.0").split(".")
    nums = []
    for p in parts[:3]:
        try:
            nums.append(int(p))
        except (TypeError, ValueError):
            nums.append(0)
    while len(nums) < 3:
        nums.append(0)
    major, minor, patch = nums
    return ((major & 0xFF) << 16) | ((minor & 0xFF) << 8) | (patch & 0xFF)


def random_wechat_uin() -> str:
    """``X-WECHAT-UIN``：随机 uint32 → 十进制字符串 → base64。"""
    return base64.b64encode(str(secrets.randbits(32)).encode("utf-8")).decode("ascii")


def _normalize_base_url(url: str) -> str:
    url = (url or ILINK_BASE_URL).strip()
    return url if url.endswith("/") else url + "/"


# 需要原样保留（不丢精度）的 uint64 字段名。跟官方 parseWeixinApiJson 一致。
_LOSSLESS_ID_FIELDS = frozenset({"message_id", "msg_id", "svr_id"})


def parse_weixin_api_json(raw_text: str) -> Any:
    """容忍腾讯非标准 JSON 的解析器。

    腾讯偶尔把 uint64 消息 ID 直接当 JSON number 返回，超过 JS/Python 的
    安全整数范围就会丢精度。这里先把 ``message_id`` / ``msg_id`` /
    ``svr_id`` 的裸数字**包成字符串**，再交给 ``json.loads``。只会改写
    真正的对象属性，绝不会命中 JSON 字符串里的同名文本。

    解析失败时抛 ``ILinkError``（不把原文塞进异常，避免意外带出敏感数据）。
    """
    out: List[str] = []
    index = 0
    n = len(raw_text)
    while index < n:
        ch = raw_text[index]
        if ch != '"':
            out.append(ch)
            index += 1
            continue

        string_start = index
        index += 1
        escaped = False
        while index < n:
            c = raw_text[index]
            index += 1
            if escaped:
                escaped = False
            elif c == "\\":
                escaped = True
            elif c == '"':
                break
        string_token = raw_text[string_start:index]
        out.append(string_token)

        cursor = index
        while cursor < n and raw_text[cursor].isspace():
            cursor += 1
        if cursor >= n or raw_text[cursor] != ":":
            continue
        try:
            key = json.loads(string_token)
        except (ValueError, TypeError):
            continue
        if not isinstance(key, str) or key not in _LOSSLESS_ID_FIELDS:
            continue

        out.append(raw_text[index:cursor + 1])  # 冒号
        cursor += 1
        while cursor < n and raw_text[cursor].isspace():
            out.append(raw_text[cursor])
            cursor += 1
        number_start = cursor
        if cursor < n and raw_text[cursor] == "-":
            cursor += 1
        while cursor < n and raw_text[cursor].isdigit():
            cursor += 1
        if cursor > number_start and not (
                cursor == number_start + 1 and raw_text[number_start] == "-"):
            out.append('"' + raw_text[number_start:cursor] + '"')
            index = cursor
        else:
            index = number_start

    try:
        return json.loads("".join(out))
    except ValueError as exc:  # 不把原文放进异常
        raise ILinkError("iLink 返回了无法解析的 JSON") from exc


def build_client_id() -> str:
    """出站消息的 ``client_id``（本地唯一，服务端用来去重）。"""
    return f"kairos-weixin-{secrets.token_hex(8)}"


# ---------------------------------------------------------------------------
# 出站：分段渐进投递（**不是 token 级流式** —— 务必先读这段）
# ---------------------------------------------------------------------------
#
# 实话实说：本通道拿到回复时，它已经是一个**完整字符串**了。依据：
#
#   * ``api/routes/weixin.py:_answer_message`` 调 ``kairos.skeleton.service.
#     run_chat_reply`` —— 它返回 ``Optional[str]``（``kairos/skeleton/service.py``
#     第 273/281 行前后），不是异步生成器；
#   * 同一条路径上的 ``project.coder.chat(text)`` 也返回 ``str``
#     （``kairos/agents/agent_parts/chat.py`` 的 ``async def chat(...) -> str``）。
#
# 所以这里做的**不是**「逐字吐出」，而是**把最终文本按自然边界切成几段、分几条
# 消息先后发出去**。用户能看到的是「分段到达」，**看不到**「打字机逐字」。这是
# 当前架构下能达到的真实感上限，请勿在文档/UI 里宣称它是流式。
#
# 本仓库**确实**存在 token 级流式，但只在 Coder/agent 内部：``kairos/agents/
# agent_parts/llm.py`` 的 ``_stream_complete`` 把每个 delta 发布成消息总线上的
# ``stream.chunk`` 事件（供网页端渲染打字机）。那是**推送式事件**，不是能
# ``await`` 出来的生成器，而且 ``agents/base.py``/``agents/roles/`` 属本轮红线、
# 不改。要让它驱动微信，得有一条「订阅总线 → 按段发微信」的桥且不碰红线，本轮
# 不做（见下）。
#
# 设计纪律（微信不是浏览器 —— 每发一条都可能给对方推提醒）：
#
#   1. 回复短 → **只发一条**，与改动前逐字一致，不做任何「打字机」；
#   2. 回复长 → 最多 N 条（默认 3，env 可调，另有硬上限），逐条发出；
#   3. 所有分段拼起来**逐字等于**最终回复（不重复、不丢字、不另补一条完整版）；
#   4. 只在自然边界（空行 / 换行 / 句末）切，**不切进代码块、不在字中间切**，
#      找不到合适边界就宁可不拆；
#   5. 中途发送失败 → 把**剩下的**拼成一条至少再投一次；仍失败则**明确报错**，
#      绝不静默截断（见 :class:`ReplyDelivery` 的 ``ok`` / ``failed_at``）。

#: 长回复默认最多拆成几条（env ``KAIROS_WEIXIN_STREAM_CHUNKS`` 可覆盖）。
WEIXIN_STREAM_MAX_CHUNKS = 3
#: 总条数**硬上限**：即使 env 要更多也不超过它，防止把聊天窗口刷爆。
WEIXIN_STREAM_MAX_CHUNKS_HARD_LIMIT = 6
#: 短回复阈值（字符）：``len(text) <= 此值`` 只发一条。依据：微信一个文本气泡
#: 舒适显示约 6 行，按每行 ~60 字符估约 360 字符；短于它的回复再拆，只会多推
#: 一条提醒而不增加可读性 —— 所以阈值取 360，宁少拆。
WEIXIN_STREAM_SHORT_MAX_CHARS = 360
#: 中途失败后，把「剩余部分」整体重投的次数（≥1，见模块顶部纪律 5）。
WEIXIN_STREAM_REMAINDER_RETRIES = 2
#: 段与段之间的停顿毫秒（env ``KAIROS_WEIXIN_STREAM_DELAY_MS``）。默认 0（不停顿）；
#: 给一个正值（如 400）能让分段**到达得更错落**，但**不改变条数、不改变内容**。
WEIXIN_STREAM_DELAY_MS = 0

#: env 名：最多拆几条。
WEIXIN_STREAM_ENV = "KAIROS_WEIXIN_STREAM_CHUNKS"
#: env 名：段间停顿毫秒。
WEIXIN_STREAM_DELAY_ENV = "KAIROS_WEIXIN_STREAM_DELAY_MS"


def stream_max_chunks() -> int:
    """最多拆几条：读 env ``KAIROS_WEIXIN_STREAM_CHUNKS``，夹在 ``1..硬上限``。

    取值非整数时退回 :data:`WEIXIN_STREAM_MAX_CHUNKS`。置 **1 即完全关闭分段**
    （永远单条，与改动前逐字一致）。每次调用都重新读 env，便于运行期调整/测试。
    """
    raw = os.environ.get(WEIXIN_STREAM_ENV, "").strip()
    try:
        n = int(raw)
    except (TypeError, ValueError):
        n = WEIXIN_STREAM_MAX_CHUNKS
    return max(1, min(n, WEIXIN_STREAM_MAX_CHUNKS_HARD_LIMIT))


def _stream_delay_seconds() -> float:
    """段间停顿（秒），读 env ``KAIROS_WEIXIN_STREAM_DELAY_MS``，默认 0。"""
    raw = os.environ.get(WEIXIN_STREAM_DELAY_ENV, "").strip()
    try:
        ms = int(raw)
    except (TypeError, ValueError):
        ms = WEIXIN_STREAM_DELAY_MS
    return max(0, ms) / 1000.0


#: 代码围栏（````` ``` ````` 或 ``~~~``，允许前导空格）。
_FENCE_RE = re.compile(r"^\s*(?:```|~~~)")
#: 中文句末标点：本身即句子边界，可切。
_CJK_SENTENCE_END = "。！？；"
#: 英文句末标点：只在**后面是空白 / 串尾**、且前一个字符不是数字时才当边界，
#: 避免把 ``3.14``、``file.py``、``e.g.`` 拦腰切断。
_ASCII_SENTENCE_END = ".!?;"


def _line_cut_allowed(is_delim: bool, in_fence_before: bool) -> bool:
    """「这一行的行末能不能作为切点」——用来保护代码块。

    * 普通行：只有**不在围栏内部**才能切（围栏内部的代码行被保护）；
    * 围栏分隔行：**开**围栏的那一行行末不能切（否则把围栏与代码切开），
      **闭**围栏的那一行行末可以切（切在整段代码块之后是安全的）。
    """
    if is_delim:
        return in_fence_before
    return not in_fence_before


def _scan_cut_positions(text: str) -> List[Tuple[int, int]]:
    """扫出所有**安全**切点 ``(pos, rank)``（切在 ``pos`` 之前，左段 = ``text[:pos]``）。

    ``rank`` 越小越自然：0=空行、1=换行、2=句末；列表按 ``pos`` 升序、同一 ``pos``
    取最小 rank。安全 = 不在代码块内部、不在字中间：**代码块内部的换行 / 句号
    一律不作为切点**（``_line_cut_allowed`` 保证）。
    """
    n = len(text)
    cuts: Dict[int, int] = {}

    def _add(pos: int, rank: int) -> None:
        # 端点不作为切点：pos<=0 会切出空左段；pos>=n 会切出空右段。
        if pos <= 0 or pos >= n:
            return
        if pos not in cuts or rank < cuts[pos]:
            cuts[pos] = rank

    offset = 0
    in_fence = False
    for line in text.splitlines(keepends=True):
        is_delim = bool(_FENCE_RE.match(line))
        in_fence_before = in_fence
        line_start = offset
        line_end = offset + len(line)
        ends_nl = line.endswith(("\n", "\r"))

        # 行末切点：空行 → rank 0（段落），其余换行 → rank 1。
        if ends_nl and _line_cut_allowed(is_delim, in_fence_before):
            is_blank = line.strip("\r\n") == ""
            _add(line_end, 0 if is_blank else 1)

        # 行内句末切点：只在**普通、且在围栏外**的行里找。
        if (not is_delim) and (not in_fence_before):
            for j, ch in enumerate(line):
                after = line_start + j + 1
                if ch in _CJK_SENTENCE_END:
                    _add(after, 2)
                elif ch in _ASCII_SENTENCE_END:
                    nxt = text[after] if after < n else ""
                    prev = text[after - 2] if after >= 2 else ""
                    if (nxt == "" or nxt.isspace()) and not prev.isdigit():
                        _add(after, 2)

        if is_delim:
            in_fence = not in_fence
        offset = line_end

    return sorted(cuts.items())


def _pick_cut(cuts: List[Tuple[int, int]], start: int, target: int,
              min_left: int) -> Optional[int]:
    """在 ``(start, ...)`` 里挑一个切点，避免切出**过小的左段**。

    优先 ``<= target`` 的**最靠后**者（切得匀）；若它相对 ``start`` 还不够长
    （``< min_left``）且后方还有更远的自然边界，就改用 ``> target`` 的**最靠前**者
    —— 宁可这一段切长一点，也不要在开头切出一个 5 个字的小气泡。都没有 → ``None``。
    """
    last_le: Optional[int] = None
    first_gt: Optional[int] = None
    for pos, _rank in cuts:
        if pos <= start:
            continue
        if pos <= target:
            last_le = pos
        else:
            first_gt = pos
            break
    if last_le is not None and (last_le - start) >= min_left:
        return last_le
    if first_gt is not None:
        return first_gt
    return last_le


def split_reply_for_delivery(text: str, *,
                             max_chunks: Optional[int] = None,
                             short_max: Optional[int] = None) -> List[str]:
    """把**完整回复**切成 ≤N 段（拼接逐字等于原文），供分段投递使用。

    * 空串 → ``[]``；短回复（``len <= short_max``）或 ``max_chunks <= 1`` →
      ``[text]``（单段，调用方据此走与改动前一致的「一条」路径）；
    * 只切在 :func:`_scan_cut_positions` 给出的自然边界上；找不到边界就
      **不拆**（宁可单条，也不在字中间 / 代码块里切）。

    **逐字保证**：返回的是 ``text`` 的连续切片 ``[0:c1], [c1:c2], ...`` 且每个切点
    都 ``> 上一个切点``，故 ``"".join(result) == text`` 恒成立（不重复、不丢字）。
    """
    text = "" if text is None else str(text)
    if not text:
        return []
    if max_chunks is None:
        max_chunks = stream_max_chunks()
    max_chunks = max(1, min(int(max_chunks), WEIXIN_STREAM_MAX_CHUNKS_HARD_LIMIT))
    if short_max is None:
        short_max = WEIXIN_STREAM_SHORT_MAX_CHARS

    n = len(text)
    if max_chunks <= 1 or n <= short_max:
        return [text]

    cuts = _scan_cut_positions(text)
    if not cuts:
        return [text]

    chunks: List[str] = []
    start = 0
    remaining = max_chunks
    min_left = max(1, short_max // 3)     # 左段最小长度，避免切出小气泡
    while remaining > 1 and (n - start) > short_max:
        left = n - start
        target = start + -(-left // remaining)          # ceil(left / remaining)
        cut = _pick_cut(cuts, start, target, min_left)
        if cut is None:
            break                                        # 找不到自然边界 → 不拆
        chunks.append(text[start:cut])
        start = cut
        remaining -= 1
    if start < n:
        chunks.append(text[start:])
    return chunks if chunks else [text]


def build_text_message(to_user_id: str, text: str, *,
                       context_token: Optional[str] = None,
                       run_id: Optional[str] = None,
                       client_id: Optional[str] = None) -> Dict[str, Any]:
    """构造 ``sendmessage`` 需要的那条 ``WeixinMessage``。

    字段照 ``messaging/send.ts`` 的 ``buildTextMessageReq``：``from_user_id``
    为空串（服务端按 token 填），``message_type`` = BOT，``message_state`` =
    FINISH，正文放在 ``item_list[0].text_item.text``。``context_token`` 是
    收消息时下发的、必须原样回带。
    """
    item_list = [{"type": MessageItemType["TEXT"], "text_item": {"text": text}}] \
        if text else []
    msg: Dict[str, Any] = {
        "from_user_id": "",
        "to_user_id": to_user_id,
        "client_id": client_id or build_client_id(),
        "message_type": MessageType["BOT"],
        "message_state": MessageState["FINISH"],
        "item_list": item_list or None,
    }
    if context_token:
        msg["context_token"] = context_token
    if run_id:
        msg["run_id"] = run_id
    return msg


def extract_text(msg: Dict[str, Any]) -> str:
    """从一条 ``WeixinMessage`` 里取正文。

    优先文本项；语音自带 ``text``（语音转文字）时用它；否则退回媒体占位符
    ``[图片]`` 等。取不到返回空串。与 ``inbound.ts:bodyFromItemList`` 对齐。
    """
    for item in (msg.get("item_list") or []):
        itype = item.get("type")
        if itype == MessageItemType["TEXT"]:
            text_item = item.get("text_item") or {}
            if text_item.get("text") is not None:
                return str(text_item["text"])
        elif itype == MessageItemType["VOICE"]:
            voice = item.get("voice_item") or {}
            if voice.get("text"):
                return str(voice["text"])
        elif itype in _MEDIA_LABELS:
            return _MEDIA_LABELS[itype]
    return ""


def is_user_message(msg: Dict[str, Any]) -> bool:
    """这条消息是否值得交给 agent 处理。

    跳过 bot 自己发的（``message_type==2``）、没有发送者的、以及解析不出
    正文的。群消息（``group_id``）目前不做特殊处理，仍按发送者会话。
    """
    if not isinstance(msg, dict):
        return False
    if msg.get("message_type") == MessageType["BOT"]:
        return False
    if not (msg.get("from_user_id") or "").strip():
        return False
    return bool(extract_text(msg))


def _callable_accepts_media(fn: Any) -> bool:
    """dispatch 回调是否愿意接收第 4 个参数（入站媒体引用）。

    老的三参 ``dispatch(account_id, chat_id, text)`` 仍然完全可用——这条通道
    只在回调**声明了**第 4 个位置参数（或关键字 ``media``）时才把媒体交给它，
    否则退回原来的三参调用，保证既有注入的假 dispatch 不被破坏。
    """
    if fn is None:
        return False
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    positional = 0
    for p in sig.parameters.values():
        if p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD):
            positional += 1
        elif p.kind == p.KEYWORD_ONLY and p.name == "media":
            return True
    return positional >= 4


