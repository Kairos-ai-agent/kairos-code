"""微信官方 ClawBot / iLink 通道（纯 Python 原生实现）。

这条通道把**微信个人号**接进 Kairos：扫码登录后，Kairos 用长轮询从
微信官方 iLink 网关收用户消息，交给 agent 处理，再把回复发回去。整套
实现只用仓库已有的 Python 依赖（``httpx`` / ``aiosqlite``），**不依赖
OpenClaw、npm、node、Docker 或任何第三方服务**。

> 协议参考腾讯官方 MIT 许可插件 ``@tencent-weixin/openclaw-weixin@2.4.9``
> （本地副本 ``weixin-ilink-ref``），按它的 TypeScript 源码重新实现。

协议要点
--------
网关地址 ``https://ilinkai.weixin.qq.com/``，每个请求都带这些头：

===========================  ==============================================
``iLink-App-Id``             ``bot``（取自插件 package.json 的 ilink_appid）
``iLink-App-ClientVersion``  版本号编成 uint32 ``0x00MMNNPP``（2.4.9 →
                             ``0x00020409`` = 132105）
``AuthorizationType``        ``ilink_bot_token``
``X-WECHAT-UIN``             random uint32 的十进制字符串再做 base64
``Authorization``            ``Bearer <token>``，登录后才有
``Content-Type``             ``application/json``
===========================  ==============================================

七个端点（长轮询 35s / 普通 15s / 轻量 10s）::

    GET  ilink/bot/get_bot_qrcode?bot_type=3      取登录二维码
    GET  ilink/bot/get_qrcode_status?qrcode=<id>  长轮询扫码状态
    POST ilink/bot/getupdates                     长轮询收消息（带游标）
    POST ilink/bot/sendmessage                    发消息
    POST ilink/bot/getconfig                      取 typing_ticket
    POST ilink/bot/sendtyping                     发「正在输入」
    POST ilink/bot/msg/notifystart / notifystop   会话开始 / 结束

安全
----
``token`` 是密钥：本模块**绝不**把它写进日志、API 响应或异常信息。
``ILinkClient`` 只在 ``Authorization`` 头里用它；``WeixinAccountStore``
把 token 存在**单独的** ``get_credentials()`` 调用里，``list_accounts()``
的 SELECT 列显式排除 token。
"""
from __future__ import annotations

import asyncio
import inspect
import logging
import time
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple
from urllib.parse import quote, urljoin

logger = logging.getLogger(__name__)

__all__ = [
    "ILINK_BASE_URL",
    "ILINK_APP_ID",
    "ILINK_CHANNEL_VERSION",
    "ILINK_CLIENT_VERSION",
    "DEFAULT_BOT_TYPE",
    "DEFAULT_BOT_AGENT",
    "MessageType",
    "MessageItemType",
    "MessageState",
    "TypingStatus",
    "LOGIN_STATUSES",
    "ILinkError",
    "ILinkTimeoutError",
    "ILinkAuthError",
    "ILinkApiError",
    "build_client_version",
    "random_wechat_uin",
    "parse_weixin_api_json",
    "build_text_message",
    "build_client_id",
    "WEIXIN_STREAM_MAX_CHUNKS",
    "WEIXIN_STREAM_MAX_CHUNKS_HARD_LIMIT",
    "WEIXIN_STREAM_SHORT_MAX_CHARS",
    "WEIXIN_STREAM_ENV",
    "stream_max_chunks",
    "split_reply_for_delivery",
    "extract_text",
    "is_user_message",
    "WEIXIN_CDN_BASE_URL",
    "WEIXIN_MEDIA_MAX_BYTES",
    "MediaRef",
    "MediaDownloadError",
    "extract_media_refs",
    "build_cdn_download_url",
    "parse_aes_key",
    "decrypt_aes_ecb",
    "download_media_to",
    "UploadMediaType",
    "WEIXIN_UPLOAD_MAX_ATTEMPTS",
    "WEIXIN_MAX_OUTBOUND_FILES",
    "MediaUploadError",
    "WeixinMediaUpload",
    "aes_ecb_padded_size",
    "encrypt_aes_ecb",
    "build_cdn_upload_url",
    "upload_file_to_cdn",
    "build_file_media",
    "build_file_message_item",
    "build_file_message",
    "resolve_sendable_files",
    "snapshot_tree_files",
    "diff_touched_files",
    "self_use_tooling_file",
    "select_sendable_paths",
    "merge_sendable_candidates",
    "WEIXIN_SNAPSHOT_IGNORE_DIRS",
    "WEIXIN_SNAPSHOT_IGNORE_PREFIXES",
    "WEIXIN_SNAPSHOT_IGNORE_SUFFIXES",
    "WEIXIN_SNAPSHOT_MAX_ENTRIES",
    "WEIXIN_SNAPSHOT_MAX_SECONDS",
    "round_artifacts",
    "note_round_artifacts",
    "ILinkClient",
    "WeixinLoginSession",
    "WeixinAccount",
    "WeixinAccountStore",
    "WeixinChannel",
    "current_session",
]


from kairos.weixin_ilink_parts.delivery import (  # noqa: F401
    WEIXIN_CONTENT_SNIFF_BYTES,
    WEIXIN_NEVER_SEND_DIRS,
    WEIXIN_NEVER_SEND_NAMES,
    WEIXIN_NEVER_SEND_SUFFIXES,
    WEIXIN_NEVER_SEND_WORDS,
    WEIXIN_SNAPSHOT_IGNORE_DIRS,
    WEIXIN_SNAPSHOT_IGNORE_PREFIXES,
    WEIXIN_SNAPSHOT_IGNORE_SUFFIXES,
    WEIXIN_SNAPSHOT_MAX_ENTRIES,
    WEIXIN_SNAPSHOT_MAX_SECONDS,
    _candidate_path_tokens,
    _delivery_ignored,
    _normalize_roots,
    _path_token_variants,
    _refuse_to_send,
    _resolve_first_within,
    _snapshot_ignored_dir,
    _snapshot_ignored_file,
    always_plumbing_file,
    diff_touched_files,
    merge_sendable_candidates,
    resolve_sendable_files,
    select_sendable_paths,
    self_use_tooling_file,
    snapshot_tree_files,
)
from kairos.file_snapshot import (  # noqa: F401
    SNAPSHOT_STRICT_MAX_ENTRIES,
    SNAPSHOT_STRICT_MAX_SECONDS,
)
from kairos.weixin_ilink_parts.media_cdn import (  # noqa: F401
    _IMAGE_MAGIC,
    _PATH_TOKEN_RE,
    WEIXIN_MAX_OUTBOUND_FILES,
    WEIXIN_UPLOAD_MAX_ATTEMPTS,
    MediaDownloadError,
    MediaRef,
    MediaUploadError,
    UploadMediaType,
    WeixinMediaUpload,
    _ext_from_magic,
    _httpx_fetch_media,
    _httpx_post_cdn,
    _media_filename,
    _pkcs7_unpad,
    _resolve_media_key,
    _safe_media_name,
    _unique_media_path,
    aes_ecb_padded_size,
    build_cdn_download_url,
    build_cdn_upload_url,
    build_file_media,
    build_file_message,
    build_file_message_item,
    decrypt_aes_ecb,
    download_media_to,
    encrypt_aes_ecb,
    extract_media_refs,
    parse_aes_key,
    upload_file_to_cdn,
)
from kairos.weixin_ilink_parts.protocol import (  # noqa: F401
    _ASCII_SENTENCE_END,
    _CJK_SENTENCE_END,
    _FENCE_RE,
    _LOSSLESS_ID_FIELDS,
    _MEDIA_ITEM_FIELDS,
    _MEDIA_LABELS,
    API_TIMEOUT,
    DEFAULT_BOT_AGENT,
    DEFAULT_BOT_TYPE,
    ILINK_APP_ID,
    ILINK_BASE_URL,
    ILINK_CHANNEL_VERSION,
    ILINK_CLIENT_VERSION,
    LIGHT_TIMEOUT,
    LOGIN_STATUSES,
    LONG_POLL_TIMEOUT,
    WEIXIN_CDN_BASE_URL,
    WEIXIN_MEDIA_MAX_BYTES,
    WEIXIN_STREAM_DELAY_ENV,
    WEIXIN_STREAM_DELAY_MS,
    WEIXIN_STREAM_ENV,
    WEIXIN_STREAM_MAX_CHUNKS,
    WEIXIN_STREAM_MAX_CHUNKS_HARD_LIMIT,
    WEIXIN_STREAM_REMAINDER_RETRIES,
    WEIXIN_STREAM_SHORT_MAX_CHARS,
    ILinkApiError,
    ILinkAuthError,
    ILinkError,
    ILinkTimeoutError,
    MessageItemType,
    MessageState,
    MessageType,
    TypingStatus,
    _callable_accepts_media,
    _line_cut_allowed,
    _normalize_base_url,
    _pick_cut,
    _scan_cut_positions,
    _stream_delay_seconds,
    build_client_id,
    build_client_version,
    build_text_message,
    extract_text,
    is_user_message,
    parse_weixin_api_json,
    random_wechat_uin,
    split_reply_for_delivery,
    stream_max_chunks,
)
from kairos.weixin_ilink_parts.store import (  # noqa: F401
    WeixinAccount,
    WeixinAccountStore,
)

# ---------------------------------------------------------------------------
# 当前正在处理的入站会话
# ---------------------------------------------------------------------------
#
# ``WeixinChannel.handle_message`` 在处理一条入站消息期间把它设成
# ``(account_id, from_user_id)``。审批桥（``kairos/weixin_approvals.py``）在闸门
# 把 ASK 变成问题时读它：只有**同一条协程链**里的问题才是这个微信会话发起的，
# 于是「微信发起的问题用微信的等待时限 / 推到微信」这件事是确定的，
# 不会顺手改到 Web 端的审批。
#
# 放进本模块（而不是桥里）是为了不产生循环导入：桥 import 本模块，本模块
# 不该反过来 import 桥。
current_session: ContextVar[Optional[Tuple[str, str]]] = ContextVar(
    "kairos_weixin_current_session", default=None)

#: 本轮 **chat 车道**（``kairos/skeleton``）**显式**产出的文件（绝对路径）。
#: ``WeixinChannel.handle_message`` 在调 ``dispatch`` 之前 set 一个空列表，路由层
#: （``api/routes/weixin.py:_answer_message``）把 ``run_chat_reply(artifacts_out=...)``
#: 收到的产物追进去；通道在发文件前读取它，与「快照差集」「回复文本启发式」用
#: **同一套安全门**（围墙 / 忽略名单 / 凭据闸 / 数量与尺寸上限）合并后发送。
#:
#: 为什么用 ContextVar：``dispatch`` 是被 ``await`` 的同一个任务/上下文，所以两边
#: 拿到的是**同一个列表对象**（与上面的 ``current_session`` 同一套用法，也不需要
#: 改 ``dispatch`` 的签名）。通道之外调用 dispatch（单测、别的入口）时它是 ``None``，
#: 登记静默失效 —— 绝不影响回复。
round_artifacts: ContextVar[Optional[List[str]]] = ContextVar(
    "kairos_weixin_round_artifacts", default=None)


def note_round_artifacts(paths: Any) -> int:
    """把「本轮产物路径」登记到出站候选池；返回真正登记进去的个数。

    **只登记、不发送**：发送仍由通道在回文字**之前**统一做（同一套安全门 +
    凭据闸 + 忽略名单），所以这里不判围墙、不判尺寸、不判名字 —— 没有第二套策略。
    没有通道在监听（``round_artifacts`` 未被 set）时返回 0；任何异常都吞掉：
    登记失败只是一次「不发文件」，绝不该改变这一轮的回复。
    """
    try:
        sink = round_artifacts.get()
    except Exception:  # noqa: BLE001 - 上下文取值失败当「没人监听」
        return 0
    if sink is None:
        return 0
    try:
        items = [paths] if isinstance(paths, (str, Path)) else list(paths or [])
    except TypeError:
        return 0
    added = 0
    for item in items:
        try:
            text = str(item or "").strip()
        except Exception:  # noqa: BLE001
            continue
        if text and text not in sink:
            sink.append(text)
            added += 1
    return added



# ---------------------------------------------------------------------------
# ILinkClient
# ---------------------------------------------------------------------------

class ILinkClient:
    """iLink 七个端点的封装：请求头、超时、重试、错误映射。

    ``token`` 只在 ``Authorization`` 头里出现。任何异常/日志都不含它。
    """

    def __init__(
        self,
        *,
        base_url: str = ILINK_BASE_URL,
        token: Optional[str] = None,
        bot_agent: str = DEFAULT_BOT_AGENT,
        channel_version: str = ILINK_CHANNEL_VERSION,
        client_version: int = ILINK_CLIENT_VERSION,
        long_poll_timeout: float = LONG_POLL_TIMEOUT,
        api_timeout: float = API_TIMEOUT,
        light_timeout: float = LIGHT_TIMEOUT,
    ) -> None:
        self.base_url = _normalize_base_url(base_url)
        self._token = (token or "").strip() or None
        self.bot_agent = bot_agent or DEFAULT_BOT_AGENT
        self.channel_version = channel_version
        self.client_version = client_version
        self.long_poll_timeout = long_poll_timeout
        self.api_timeout = api_timeout
        self.light_timeout = light_timeout

    # -- 内部 -----------------------------------------------------------

    def base_info(self) -> Dict[str, Any]:
        """每个请求都带上的 ``base_info``。"""
        return {"channel_version": self.channel_version,
                "bot_agent": self.bot_agent}

    def _build_headers(self, *, with_auth: bool) -> Dict[str, str]:
        headers = {
            "Content-Type": "application/json",
            "iLink-App-Id": ILINK_APP_ID,
            "iLink-App-ClientVersion": str(self.client_version),
            "AuthorizationType": "ilink_bot_token",
            "X-WECHAT-UIN": random_wechat_uin(),
        }
        if with_auth and self._token:
            headers["Authorization"] = f"Bearer {self._token}"
        return headers

    async def _request(self, method: str, endpoint: str, *,
                       body: Optional[Dict[str, Any]] = None,
                       timeout: float, with_auth: bool) -> str:
        import httpx

        url = urljoin(self.base_url, endpoint)
        headers = self._build_headers(with_auth=with_auth)
        # 只记方法 + 端点（不含 query / header / body），避免任何密钥落日志。
        logger.debug("ilink %s %s", method, endpoint.split("?")[0])
        try:
            async with httpx.AsyncClient(timeout=timeout) as client:
                if method == "GET":
                    resp = await client.get(url, headers=headers)
                else:
                    resp = await client.post(url, headers=headers, json=body)
        except httpx.TimeoutException as exc:
            raise ILinkTimeoutError(
                f"{method} {endpoint.split('?')[0]} 超时") from exc
        except httpx.HTTPError as exc:
            raise ILinkError(
                f"{method} {endpoint.split('?')[0]} 失败: "
                f"{type(exc).__name__}") from exc

        if resp.status_code in (401, 403):
            raise ILinkAuthError(
                f"{method} {endpoint.split('?')[0]} 鉴权失败"
                f" (HTTP {resp.status_code})")
        if resp.status_code >= 400:
            raise ILinkError(
                f"{method} {endpoint.split('?')[0]} HTTP {resp.status_code}")
        return resp.text

    @staticmethod
    def _check_error(data: Any) -> Any:
        """把服务端错误码映射成异常。"""
        if not isinstance(data, dict):
            return data
        errcode = data.get("errcode")
        ret = data.get("ret")
        if errcode in (-14,):
            raise ILinkAuthError("session timeout (errcode -14)")
        if errcode not in (None, 0):
            raise ILinkApiError(f"errcode={errcode} errmsg={data.get('errmsg', '')}",
                                errcode=errcode, ret=ret)
        return data

    # -- 端点 -----------------------------------------------------------

    async def get_bot_qrcode(self, *, bot_type: str = DEFAULT_BOT_TYPE,
                             local_token_list: Optional[Sequence[str]] = None,
                             timeout: Optional[float] = None) -> Dict[str, Any]:
        """取登录二维码。

        返回 ``{"qrcode": "<id>", "qrcode_img_content": "<url>", "ret": 0}``。
        不需要 token（登录前调用）。``local_token_list`` 是本机既有 token，
        服务端用它判断是否已绑定过。
        """
        endpoint = f"ilink/bot/get_bot_qrcode?bot_type={quote(str(bot_type))}"
        body = {"local_token_list": list(local_token_list or [])}
        raw = await self._request("POST", endpoint, body=body,
                                  timeout=timeout or self.api_timeout,
                                  with_auth=False)
        return self._check_error(parse_weixin_api_json(raw))

    async def get_qrcode_status(self, qrcode: str, verify_code: Optional[str] = None,
                                *, timeout: Optional[float] = None) -> Dict[str, Any]:
        """长轮询扫码状态。

        客户端超时返回 ``{"ret": 0, "status": "wait"}``（长轮询的正常控制流）。
        成功时字段见 ``login-qr.ts``：``status`` 取 :data:`LOGIN_STATUSES`；
        ``confirmed`` 时带 ``bot_token`` / ``ilink_bot_id`` / ``ilink_user_id`` /
        ``baseurl``；``scaned_but_redirect`` 时带 ``redirect_host``。
        """
        endpoint = f"ilink/bot/get_qrcode_status?qrcode={quote(qrcode)}"
        if verify_code:
            endpoint += f"&verify_code={quote(verify_code)}"
        try:
            raw = await self._request("GET", endpoint,
                                      timeout=timeout or self.long_poll_timeout,
                                      with_auth=False)
        except ILinkTimeoutError:
            return {"ret": 0, "status": "wait"}
        return self._check_error(parse_weixin_api_json(raw))

    async def get_updates(self, get_updates_buf: str = "", *,
                          timeout: Optional[float] = None) -> Dict[str, Any]:
        """长轮询收消息。

        ``get_updates_buf`` 是**游标**：第一次传空串，之后把上一次响应里的
        ``get_updates_buf`` 原样带回。客户端超时返回空响应（``msgs=[]``、游标
        不变），调用方直接重试即可。鉴权失效（errcode -14）抛
        :class:`ILinkAuthError`。
        """
        body = {"get_updates_buf": get_updates_buf or "",
                "base_info": self.base_info()}
        try:
            raw = await self._request("POST", "ilink/bot/getupdates", body=body,
                                      timeout=timeout or self.long_poll_timeout,
                                      with_auth=True)
        except ILinkTimeoutError:
            return {"ret": 0, "msgs": [], "get_updates_buf": get_updates_buf}
        return self._check_error(parse_weixin_api_json(raw))

    async def send_message(self, msg: Dict[str, Any], *,
                           timeout: Optional[float] = None) -> Dict[str, Any]:
        """发送一条消息（``msg`` 由 :func:`build_text_message` 构造）。

        返回 ``{"ret": 0, "message_id": "<server id>", ...}``；``ret`` 非零抛
        :class:`ILinkApiError`。
        """
        body = {"msg": msg, "base_info": self.base_info()}
        raw = await self._request("POST", "ilink/bot/sendmessage", body=body,
                                  timeout=timeout or self.api_timeout,
                                  with_auth=True)
        data = parse_weixin_api_json(raw)
        if isinstance(data, dict) and data.get("ret"):
            raise ILinkApiError(
                f"sendMessage ret={data.get('ret')} "
                f"errmsg={data.get('errmsg', '')}", ret=data.get("ret"))
        return data

    async def get_upload_url(
        self, *,
        filekey: str,
        media_type: int,
        to_user_id: str,
        rawsize: int,
        rawfilemd5: str,
        filesize: int,
        aeskey: str,
        no_need_thumb: bool = True,
        timeout: Optional[float] = None,
    ) -> Dict[str, Any]:
        """取 CDN 上传参数（``ilink/bot/getuploadurl``）。

        字段照官方 ``api/api.ts:getUploadUrl`` / ``api/types.ts:GetUploadUrlReq``：
        ``filekey``、``media_type``（:data:`UploadMediaType`）、``to_user_id``、
        明文大小 ``rawsize``、明文 md5 ``rawfilemd5``、密文大小 ``filesize``、
        ``no_need_thumb``、``aeskey``（十六进制串）。响应形如
        ``{upload_param?, upload_full_url?, thumb_upload_param?}`` —— 前两者至少
        有一个非空（由 :func:`upload_file_to_cdn` 校验）。

        与 ``send_message`` 一样是**鉴权**请求（带 token）；``aeskey`` 是本条上传
        的临时密钥，除本请求体外绝不外传、不落日志。
        """
        body = {
            "filekey": filekey,
            "media_type": media_type,
            "to_user_id": to_user_id,
            "rawsize": rawsize,
            "rawfilemd5": rawfilemd5,
            "filesize": filesize,
            "no_need_thumb": no_need_thumb,
            "aeskey": aeskey,
            "base_info": self.base_info(),
        }
        raw = await self._request("POST", "ilink/bot/getuploadurl", body=body,
                                  timeout=timeout or self.api_timeout,
                                  with_auth=True)
        return self._check_error(parse_weixin_api_json(raw))

    async def get_config(self, ilink_user_id: str,
                         context_token: Optional[str] = None, *,
                         timeout: Optional[float] = None) -> Dict[str, Any]:
        """取 bot 配置（含 ``typing_ticket``）。"""
        body = {"ilink_user_id": ilink_user_id,
                "context_token": context_token,
                "base_info": self.base_info()}
        raw = await self._request("POST", "ilink/bot/getconfig", body=body,
                                  timeout=timeout or self.light_timeout,
                                  with_auth=True)
        return self._check_error(parse_weixin_api_json(raw))

    async def send_typing(self, ilink_user_id: str, typing_ticket: str,
                          status: int = TypingStatus["TYPING"], *,
                          timeout: Optional[float] = None) -> Dict[str, Any]:
        """发送「正在输入」指示（``status`` 1=typing，2=cancel）。"""
        body = {"ilink_user_id": ilink_user_id,
                "typing_ticket": typing_ticket,
                "status": status,
                "base_info": self.base_info()}
        raw = await self._request("POST", "ilink/bot/sendtyping", body=body,
                                  timeout=timeout or self.light_timeout,
                                  with_auth=True)
        try:
            return parse_weixin_api_json(raw)
        except ILinkError:
            return {"ret": 0}

    async def notify_start(self, *, timeout: Optional[float] = None) -> Dict[str, Any]:
        """通知服务端「本客户端会话开始」。"""
        raw = await self._request("POST", "ilink/bot/msg/notifystart",
                                  body={"base_info": self.base_info()},
                                  timeout=timeout or self.light_timeout,
                                  with_auth=True)
        return parse_weixin_api_json(raw)

    async def notify_stop(self, *, timeout: Optional[float] = None) -> Dict[str, Any]:
        """通知服务端「本客户端会话结束」。"""
        raw = await self._request("POST", "ilink/bot/msg/notifystop",
                                  body={"base_info": self.base_info()},
                                  timeout=timeout or self.light_timeout,
                                  with_auth=True)
        return parse_weixin_api_json(raw)


# ---------------------------------------------------------------------------
# 登录会话
# ---------------------------------------------------------------------------

class WeixinLoginSession:
    """一次扫码登录会话：取二维码 → 轮询状态 → 拿到 token。

    **token 是密钥**：只在 :attr:`token` 这个显式属性上暴露，绝不会出现在
    :meth:`public_state` 的返回值里，路由层应只回传 ``public_state()``。
    """

    def __init__(self, client: ILinkClient, *, bot_type: str = DEFAULT_BOT_TYPE,
                 ttl_seconds: float = 300.0, max_refresh: int = 3,
                 now_fn: Callable[[], float] = time.time) -> None:
        self.client = client
        self.bot_type = bot_type
        self.ttl_seconds = ttl_seconds
        self.max_refresh = max_refresh
        self._now = now_fn

        self.qrcode: Optional[str] = None
        self.qrcode_url: Optional[str] = None
        self.status: str = "wait"
        self.error: str = ""
        self.connected: bool = False
        self.already_connected: bool = False
        self.account_id: Optional[str] = None
        self.user_id: Optional[str] = None
        self.base_url_resolved: Optional[str] = None
        self.pending_verify_code: Optional[str] = None

        self._token: Optional[str] = None
        self.started_at: float = 0.0
        self._refresh_count = 1

    # -- 生命周期 -------------------------------------------------------

    def is_expired(self) -> bool:
        return bool(self.started_at) and \
            (self._now() - self.started_at) > self.ttl_seconds

    async def start(self) -> Dict[str, Any]:
        """取一张二维码，记录会话起点。"""
        resp = await self.client.get_bot_qrcode(bot_type=self.bot_type)
        self.qrcode = resp.get("qrcode")
        self.qrcode_url = resp.get("qrcode_img_content")
        self.started_at = self._now()
        self.status = "wait"
        if not self.qrcode:
            self.status = "error"
            self.error = "服务器未返回二维码"
        return self.public_state()

    async def _refresh(self) -> None:
        if self._refresh_count >= self.max_refresh:
            self.status = "expired"
            self.error = "二维码多次失效"
            return
        self._refresh_count += 1
        resp = await self.client.get_bot_qrcode(bot_type=self.bot_type)
        self.qrcode = resp.get("qrcode")
        self.qrcode_url = resp.get("qrcode_img_content")
        self.started_at = self._now()
        self.status = "wait"
        self.pending_verify_code = None

    def set_verify_code(self, code: str) -> None:
        """登记用户在手机上看到的配对数字，下一次轮询带上。"""
        self.pending_verify_code = (code or "").strip() or None

    async def poll(self) -> str:
        """轮询一次扫码状态，返回当前 ``status``。

        会处理官方状态机里的分支：``scaned_but_redirect`` 切换轮询主机、
        ``expired`` 自动刷新二维码、``confirmed`` 捕获 token 与账号信息、
        ``binded_redirect`` 视为「已连接过」。
        """
        if not self.qrcode:
            raise ILinkError("登录会话尚未取到二维码")
        if self.is_expired() and not self.connected:
            self.status = "expired"
            return self.status

        resp = await self.client.get_qrcode_status(
            self.qrcode, self.pending_verify_code)
        status = str(resp.get("status") or "wait")
        self.status = status

        if status == "wait":
            pass
        elif status == "scaned":
            # 配对码若被接受，服务端不会再要求输入。
            self.pending_verify_code = None
        elif status == "need_verifycode":
            self.pending_verify_code = None  # 等用户下一轮 set_verify_code
        elif status == "expired":
            await self._refresh()
        elif status == "verify_code_blocked":
            self.pending_verify_code = None
            self.error = "多次输入错误"
            await self._refresh()
        elif status == "scaned_but_redirect":
            host = (resp.get("redirect_host") or "").strip()
            if host:
                self.client.base_url = _normalize_base_url(f"https://{host}")
        elif status == "binded_redirect":
            self.already_connected = True
            self.status = "binded_redirect"
        elif status == "confirmed":
            bot_id = (resp.get("ilink_bot_id") or "").strip()
            if not bot_id:
                self.status = "error"
                self.error = "服务器未返回 ilink_bot_id"
            else:
                self._token = (resp.get("bot_token") or "").strip() or None
                self.account_id = bot_id
                self.user_id = (resp.get("ilink_user_id") or "").strip() or None
                self.base_url_resolved = (resp.get("baseurl") or "").strip() or None
                self.connected = True
        return self.status

    # -- 只读视图 -------------------------------------------------------

    @property
    def token(self) -> Optional[str]:
        """bot token（密钥）。只在真正要落盘 / 建客户端时读。"""
        return self._token

    def public_state(self) -> Dict[str, Any]:
        """可以安全回给前端的视图 —— 注意**没有** ``token`` 字段。"""
        return {
            "qrcode": self.qrcode,
            "qrcode_url": self.qrcode_url,
            "status": self.status,
            "connected": self.connected,
            "already_connected": self.already_connected,
            "account_id": self.account_id,
            "user_id": self.user_id,
            "error": self.error,
            "expired": self.is_expired(),
            "need_verifycode": self.status == "need_verifycode",
        }


# ---------------------------------------------------------------------------
# WeixinChannel
# ---------------------------------------------------------------------------

@dataclass
class ReplyDelivery:
    """一次分段投递的结果（给调用方 / 测试看「失败边界」用）。

    **不是 token 流**（见模块顶部说明）：``chunks`` 是对**完整回复**按自然边界
    切出的段，``"".join(chunks)`` 逐字等于原文。

    * ``ok=True`` ⇒ 用户拿到了**完整**回复（可能一条，也可能多条）；
      此时 ``delivered_text == "".join(chunks)``。
    * ``ok=False`` ⇒ 从第 ``failed_at`` 段起投递失败且重投仍失败；
      ``sent_chunks`` 是已成功发出的条数，``delivered_text`` 是**实际已送达**的
      前缀 —— 边界在此**显式可见**，绝不静默截断（日志另有一条 ERROR）。
    """

    chunks: List[str]
    sent_chunks: int
    ok: bool
    failed_at: Optional[int] = None
    error: str = ""
    delivered_text: str = ""

    @property
    def total_chunks(self) -> int:
        return len(self.chunks)


class WeixinChannel:
    """后台编排：每账号一条长轮询协程，收到消息交给 agent 再发回。

    隔离要点：

    * **每账号一个 asyncio 任务 + 一个 ILinkClient**，互不共享；
    * **每账号一个游标**（``weixin_sync`` 表），一个账号推进游标不影响另一个；
    * **每条「账号 + 聊天对象」映射到独立项目**（``weixin_bindings`` 主键
      ``(account_id, chat_id)``），所以同名聊天对象在不同账号下不会串。

    ``dispatch`` 是一个 ``async (account_id, chat_id, text) -> str`` 回调，
    由 ``api/routes/weixin.py`` 注入（负责建项目 / 走 agent / 命令）。测试
    可以注入假实现，从而完全离线。
    """

    def __init__(self, store: WeixinAccountStore, *,
                 dispatch: Optional[Callable[..., Any]] = None,
                 client_factory: Optional[Callable[..., ILinkClient]] = None,
                 base_url: str = ILINK_BASE_URL,
                 bot_agent: str = DEFAULT_BOT_AGENT,
                 poll_interval: float = 0.3,
                 workspace_resolver: Optional[Callable[[str, str], Any]] = None) -> None:
        self.store = store
        self._dispatch = dispatch
        self._client_factory = client_factory
        # 「账号 + 聊天对象 → 该项目工作区根」的解析器（可由路由注入，同步或异步都
        # 行）。**为 None 时完全不发文件**（与改动前逐字一致）——文件发送是可选
        # 能力，且只在能确定围墙根时才启用（见 _resolve_root / deliver_files）。
        self.workspace_resolver = workspace_resolver
        # dispatch 是否声明了第 4 个参数（入站媒体引用）。老的三参回调保持原样。
        self._dispatch_takes_media = _callable_accepts_media(dispatch)
        self.base_url = base_url
        self.bot_agent = bot_agent
        self.poll_interval = poll_interval
        self._clients: Dict[str, ILinkClient] = {}
        self._tasks: Dict[str, asyncio.Task] = {}
        self._stopping: set = set()
        # 正在处理中的入站消息任务。每条消息单独一个任务（而不是在轮询协程里
        # await），否则一个卡住的 agent 轮次会把**同一个账号**的后续消息（包括
        # 用来回答审批的 /approve）一起堵在后面 —— 审批就永远收不到回答。
        self._message_tasks: set = set()

    # -- 客户端 ---------------------------------------------------------

    def make_client(self, *, token: Optional[str], base_url: str = "") -> ILinkClient:
        if self._client_factory is not None:
            return self._client_factory(token=token, base_url=base_url or self.base_url)
        return ILinkClient(base_url=base_url or self.base_url, token=token,
                           bot_agent=self.bot_agent)

    async def client_for(self, account_id: str) -> ILinkClient:
        client = self._clients.get(account_id)
        if client is not None:
            return client
        creds = await self.store.get_credentials(account_id)
        if creds is None:
            raise ILinkError(f"未知账号 {account_id!r}")
        client = self.make_client(token=creds.get("token") or None,
                                  base_url=creds.get("base_url") or "")
        self._clients[account_id] = client
        return client

    # -- 启停 -----------------------------------------------------------

    async def start_account(self, account_id: str, *,
                            client: Optional[ILinkClient] = None) -> None:
        """为一个账号起后台长轮询协程。幂等。"""
        if client is not None:
            self._clients[account_id] = client
        else:
            await self.client_for(account_id)
        self._stopping.discard(account_id)

        task = self._tasks.get(account_id)
        if task is not None and not task.done():
            return
        try:
            await self._clients[account_id].notify_start()
        except ILinkError as exc:
            logger.debug("weixin notifystart 失败（忽略）: %s", type(exc).__name__)
        await self.store.set_status(account_id, "online")
        self._tasks[account_id] = asyncio.create_task(
            self._poll_loop(account_id), name=f"weixin-poll-{account_id}")

    async def stop_account(self, account_id: str) -> None:
        self._stopping.add(account_id)
        task = self._tasks.pop(account_id, None)
        if task is not None:
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
        # 收尾该账号还在处理的消息任务（可能正停在等审批上），不让它们
        # 随着账号一起变成孤儿任务。
        for msg_task in list(self._message_tasks):
            msg_task.cancel()
        for msg_task in list(self._message_tasks):
            try:
                await msg_task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
        self._message_tasks.clear()
        client = self._clients.pop(account_id, None)
        if client is not None:
            try:
                await client.notify_stop()
            except ILinkError as exc:
                # Best-effort shutdown notice to iLink; the account is already
                # stopped locally, but a failed notify_stop must leave a trace.
                logger.warning("weixin stop_account: notify_stop failed "
                               "(account=%s): %s", account_id, exc)
        await self.store.set_status(account_id, "offline")

    async def stop_all(self) -> None:
        for account_id in list(self._tasks) + list(self._clients):
            await self.stop_account(account_id)

    def running_accounts(self) -> List[str]:
        return [a for a, t in self._tasks.items() if not t.done()]

    # -- 轮询 -----------------------------------------------------------

    async def _poll_loop(self, account_id: str) -> None:
        client = self._clients[account_id]
        while account_id not in self._stopping:
            cursor = await self.store.load_cursor(account_id)
            try:
                resp = await client.get_updates(cursor)
            except ILinkAuthError as exc:
                await self.store.set_status(account_id, "error",
                                            f"鉴权失败: {exc}")
                logger.warning("weixin account %s 鉴权失败，停止轮询", account_id)
                return
            except ILinkError as exc:  # 网络抖动：记一下，继续
                logger.debug("weixin getupdates 出错: %s", type(exc).__name__)
                await asyncio.sleep(self.poll_interval)
                continue

            msgs = resp.get("msgs") or []
            new_cursor = resp.get("get_updates_buf")
            if new_cursor is not None and new_cursor != cursor:
                await self.store.save_cursor(account_id, new_cursor)

            for msg in msgs:
                if account_id in self._stopping:
                    break
                # 每条消息交给独立任务：一个停在等审批（或跑长任务）的轮次
                # 不能把同一账号后续消息里的 /approve 一起堵死。异常在任务内部
                # 兜住（一条坏消息不该拖垮轮询）。
                self._spawn_message_task(account_id, client, msg)

            if not msgs:
                await asyncio.sleep(self.poll_interval)

    def _spawn_message_task(self, account_id: str, client: ILinkClient,
                            msg: Dict[str, Any]) -> None:
        """把一条入站消息丢进独立任务，并记账以便账号停止时一起收尾。"""
        task = asyncio.create_task(
            self._handle_message_safe(account_id, client, msg),
            name=f"weixin-msg-{account_id}")
        self._message_tasks.add(task)
        task.add_done_callback(self._message_tasks.discard)

    async def _handle_message_safe(self, account_id: str, client: ILinkClient,
                                   msg: Dict[str, Any]) -> None:
        """``handle_message`` 的任务壳：异常只记日志，不炸掉任务。"""
        try:
            await self.handle_message(account_id, client, msg)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - 一条坏消息不该拖垮轮询
            logger.exception("weixin 处理消息失败 account=%s", account_id)

    async def handle_message(self, account_id: str, client: ILinkClient,
                             msg: Dict[str, Any]) -> Optional[str]:
        """处理一条入站消息：取正文 + 媒体引用 → dispatch → 发回回复。

        媒体（图片/文件/视频）不在这里下载：本层不知道消息属于哪个项目。
        我们把 :class:`MediaRef` 列表交给 dispatch 回调（若它声明了第 4 个
        参数），由它落到该项目的附件目录并按 Web 同一套折进提示词。
        """
        if not is_user_message(msg):
            return None
        from_user = (msg.get("from_user_id") or "").strip()
        text = extract_text(msg)
        media_refs = extract_media_refs(msg)

        context_token = msg.get("context_token") or \
            await self.store.get_context_token(account_id, from_user)
        if msg.get("context_token"):
            await self.store.set_context_token(
                account_id, from_user, msg["context_token"])

        # 「本轮真实产出」快照（1/2）—— 调 agent **之前**先对围墙根拍一次
        # 「路径 → (mtime, size)」。best-effort + 封顶：拿不到就当「没有本轮产出
        # 信号」，绝不影响下面的 dispatch 或文本回复。
        roots_before: List[str] = []
        snapshot_before: Optional[Dict[str, Tuple[float, int]]] = {}
        try:
            roots_before = await self._resolve_workspace_roots(account_id, from_user)
            if roots_before:
                # strict: 截断的快照不能当基线（部分 before + 完整 after 会把
                # 一堆旧文件误判成「本轮新增」）。拿不到就 None，本轮不启用差集。
                snapshot_before = snapshot_tree_files(
                    roots_before, strict=True,
                    max_entries=SNAPSHOT_STRICT_MAX_ENTRIES,
                    max_seconds=SNAPSHOT_STRICT_MAX_SECONDS)
        except Exception:  # noqa: BLE001 - 快照只是可选信号
            roots_before, snapshot_before = [], None

        reply = ""
        produced: List[str] = []
        if self._dispatch is not None:
            # 处理这条消息期间标记「当前会话」：审批桥据此判断闸门刚问出的
            # 那个问题属不属于这个微信会话（见模块顶部的 ``current_session``）。
            token = current_session.set((account_id, from_user))
            # 本轮 chat 车道**显式**产出的文件（通用车道 ``run_chat_reply`` 的
            # ``artifacts``，由路由层登记进来，见 ``note_round_artifacts``）。
            # 同一个任务/上下文，所以 dispatch 里 set/append 的就是下面这个列表。
            artifacts_token = round_artifacts.set([])
            try:
                if self._dispatch_takes_media:
                    reply = await self._dispatch(
                        account_id, from_user, text, media_refs) or ""
                else:
                    reply = await self._dispatch(account_id, from_user, text) or ""
            finally:
                produced = list(round_artifacts.get() or [])
                round_artifacts.reset(artifacts_token)
                current_session.reset(token)
        if reply:
            # 「本轮真实产出」快照（2/2）—— agent 返回后再拍一次；**新增或
            # (mtime/size) 变化的文件**就是这一轮真正写出来的东西（沙箱模式下写在
            # coder 工作树里）。注意：首次消息时项目/工作树可能是在 dispatch 内才
            # 创建（此时 roots_before 为空 → 无可信基线 ``baseline_ok=False``，本轮
            # 不启用差集，避免把工作树 checkout 出的既有文件全当成「新产出」）。
            roots_after: List[str] = roots_before
            snapshot_after: Optional[Dict[str, Tuple[float, int]]] = {}
            try:
                roots_after = await self._resolve_workspace_roots(
                    account_id, from_user)
                if roots_after:
                    snapshot_after = snapshot_tree_files(
                        roots_after, strict=True,
                        max_entries=SNAPSHOT_STRICT_MAX_ENTRIES,
                        max_seconds=SNAPSHOT_STRICT_MAX_SECONDS)
            except Exception:  # noqa: BLE001 - 快照只是可选信号
                roots_after, snapshot_after = roots_before, None
            # 出站文件（可选能力）：**先发文件、再发文本** —— 用户先看到东西、再看
            # 说明。文件 = 「本轮真实产出」（快照差集，主信号）∪「chat 车道显式报
            # 上来的产物」（通用车道 artifacts，同一轮真产出，比差集更确定）∪
            # 「回复里点名 + 工作区内真实存在」（文本启发式，fallback），合并去重、
            # 过同一套安全门。这条路整体 best-effort：没有围墙根 / 没有文件 / 取参数
            # 失败 / 加密或上传失败 / 超限 / 围墙外 —— 一律**什么都不发**（不改下面
            # 这条文本回复），**绝不**吞掉或重复发文本。
            await self.deliver_files_before_reply(
                client, account_id, from_user, reply, context_token,
                roots=roots_after,
                before=snapshot_before,
                after=snapshot_after,
                baseline_ok=(bool(roots_before)
                             and snapshot_before is not None
                             and snapshot_after is not None),
                artifacts=produced)
            # 分段渐进投递（不是 token 流）：短回复一条、长回复 ≤N 条，拼接逐字
            # 等于 reply。中途失败会把剩余整体重投，仍失败则 report.ok=False
            # 且 report.failed_at 指出边界 —— 下面记一条 ERROR，决不静默截断。
            report = await self.deliver_reply(
                client, from_user, reply, context_token=context_token)
            if not report.ok:
                logger.error(
                    "weixin: 回复未完整投递 account=%s chat=%s sent=%d/%d "
                    "failed_at=%s error=%s",
                    account_id, from_user, report.sent_chunks,
                    report.total_chunks, report.failed_at, report.error)
        return reply

    # -- 出站（发送） ----------------------------------------------------

    async def _send_reply_chunk(self, client: ILinkClient, to_user_id: str,
                                text: str, context_token: Optional[str],
                                client_id: str) -> Dict[str, Any]:
        """发一段回复。``client_id`` 在**同一段的多次尝试间复用**，供服务端去重。"""
        return await client.send_message(build_text_message(
            to_user_id, text, context_token=context_token, client_id=client_id))

    # -- 出站文件（真产出信号 + 启发式 fallback，best-effort）------------

    async def _resolve_workspace_roots(self, account_id: str,
                                       chat_id: str) -> List[str]:
        """解析「账号 + 聊天对象」对应的**所有**围墙根（项目根 + coder 工作树）。

        ``workspace_resolver`` 可以是同步函数、也可以是协程（路由那个要查 store，
        是异步的）—— 两种都支持；**返回值可以是单个根（``str``/``Path``）也可
        以是根列表**，都规范成去重后的字符串列表。任何异常都当「拿不到根」处理
        （返回 ``[]``，不抛），因为拿不到根只会导致「不发文件」，不该影响回复。
        """
        resolver = self.workspace_resolver
        if resolver is None:
            return []
        try:
            value = resolver(account_id, chat_id)
            if inspect.isawaitable(value):
                value = await value
        except Exception:  # noqa: BLE001 - 拿不到根只是不发文件
            logger.debug("weixin: 解析工作区根失败（不发文件）", exc_info=True)
            return []
        return _normalize_roots(value)

    async def _resolve_workspace_root(self, account_id: str,
                                      chat_id: str) -> Optional[str]:
        """兼容旧契约：只取第一个根（新代码请用 :meth:`_resolve_workspace_roots`）。"""
        roots = await self._resolve_workspace_roots(account_id, chat_id)
        return roots[0] if roots else None

    async def send_files_best_effort(self, client: ILinkClient, to_user_id: str,
                                     paths: Sequence[Path], *,
                                     context_token: Optional[str] = None) -> int:
        """逐个上传并发送文件项；**绝不抛异常**，返回成功发出的个数。

        一个文件失败（取参数 / 加密 / 上传 / 发送任一环节）只记一条日志 —— 记的是
        **文件名与错误类型**，不含 aeskey / filekey / 上传参数等临时密钥 —— 然后继续
        下一个，不让单个坏文件影响其它文件或后面的文本回复。
        """
        sent = 0
        for path in paths:
            try:
                upload = await upload_file_to_cdn(
                    path, client=client, to_user_id=to_user_id)
                item = build_file_message_item(
                    Path(str(path)).name,
                    plaintext_size=upload.file_size,
                    encrypt_query_param=upload.download_encrypted_query_param,
                    aeskey_hex=upload.aeskey_hex)
                await client.send_message(build_file_message(
                    to_user_id, item, context_token=context_token))
            except Exception as exc:  # noqa: BLE001 - 一个文件失败不该影响文本回复
                logger.error("weixin: 文件未发出 name=%s error=%s",
                             Path(str(path)).name, type(exc).__name__)
                continue
            sent += 1
        return sent

    async def deliver_files_before_reply(
        self, client: ILinkClient, account_id: str, to_user_id: str,
        reply: str, context_token: Optional[str] = None, *,
        roots: Any = None,
        before: Optional[Dict[str, Tuple[float, int]]] = None,
        after: Optional[Dict[str, Tuple[float, int]]] = None,
        baseline_ok: bool = True,
        artifacts: Any = None,
    ) -> int:
        """把本轮的文件发出去（**先于**文本回复）：显式清单 + 真产出 + 启发式。

        候选分两种情形（**不是**三路无差别合并）：

        **A. 有显式清单（``artifacts`` 非空）—— 以它为准。** 这一路是通用车道
        ``run_chat_reply`` 报上来的产物（由 ``api/routes/weixin.py`` 经
        :func:`note_round_artifacts` 登记）：模型在工作区根写下
        ``.kairos-deliverables.txt`` 交付清单（见 ``kairos.skeleton.general_tools``）
        时，候选就是清单里那些文件；用户明确要脚本时，模型把脚本写进清单 ⇒ 脚本
        照发（这一路**不套自用脚本过滤**）。它补的正是快照差集的盲区：本轮第一次
        消息（项目/工作树是 dispatch 内才建出来的，没有可信基线
        ``baseline_ok=False``）时差集整条路是关的，只有这条显式信号能保证「用户
        要的文件」真的发回去。

        **B. 清单为空 —— 回退到两个**silent**信号**，且**排除 agent 自用工具类**
        （``self_use_tooling_file``：``.sql/.py/.sh/.ps1/.bat/.ipynb/.log/.tmp/.db/
        .jsonl`` 与 ``check_*`` / ``probe_*`` / ``dump_*`` / ``*_dump*`` /
        ``*_debug*`` / ``*_scratch*``）：

        1. **真信号**（主）：``before``/``after`` 两份「路径 → (mtime, size)」快照的
           差集 = 本轮新增或改动的文件（``baseline_ok`` 为假时跳过 —— 没有可信基线）；
        2. **文本启发式**（fallback，见 :func:`resolve_sendable_files`）：模型在回复里
           点名、但本轮没改动的既有文件。

        为什么 B 里也要挡：差集与「回复里点名」都只说明「这一轮动过它」，说明不了
        「用户要的就是它」。截图里的真实事故就是这么发生的 —— agent 为了查库临时
        写了 ``check_latest.sql`` / ``check_years.sql`` 两个探针脚本，差集把它们当
        「本轮产物」和那份真正要交付的 ``.md`` 一起推给了用户。要脚本又要得回来的
        情形走 A（模型显式声明），不靠形状猜。

        两种情形都过**完全同一套**安全门（围墙 / ``is_file`` / 大小上限 / 数量上限 /
        **忽略名单** :func:`_delivery_ignored` / 名字黑名单 ``WEIXIN_NEVER_SEND_NAMES`` /
        内容嗅探 ``_refuse_to_send``）。``roots`` 可传（项目根 + coder 工作树）；
        不传则现解析。

        返回成功发出的文件数（``0`` = 没发任何文件：没配解析器 / 没找到合格文件 /
        全失败）。任何情况下都**不抛**、**不改**文本回复 —— 文件发不出时，文本本身
        就写着文件在哪，用户仍然知道东西在哪，故**不另补一条**说明（避免重复消息）。

        **发送失败不改文字**：本方法返回的计数就是可判定信号；有候选但一个都没发出
        （或只发出一部分）时记一条 WARNING（含名字与数量），调用方（
        :meth:`handle_message`）照旧把文本发出去 —— 先发附件、再回文字，附件这一步
        整体失败只降级为纯文字回复，绝不吞掉或重复文本。
        """
        try:
            if roots is None:
                root_list = await self._resolve_workspace_roots(
                    account_id, to_user_id)
            else:
                root_list = _normalize_roots(roots)
            if not root_list:
                return 0
            # A) 显式清单：chat 车道这一轮报上来的产物（同一套门）。非空 ⇒ 以它为
            # 准：不再并差集/启发式 —— 否则刚被排除的自用脚本会从差集那条路再进来，
            # 而且「模型说了算」这条保证会被 silent 信号稀释。
            explicit: List[Path] = []
            if artifacts:
                explicit = select_sendable_paths(artifacts, root_list)
            # B) 清单为空：回退到差集 + 启发式，并排除 agent 自用工具类（.sql/.py/
            # .sh/.ps1/.bat/.ipynb/.log/.tmp/.db/.jsonl 与 check_*/probe_*/dump_*/
            # *_dump*/*_debug*/*_scratch*）—— 探针脚本是干活的手段，不是交付物。
            #
            # 过滤**先于**截断：``select_sendable_paths`` 自己会按出站上限
            # （``WEIXIN_MAX_OUTBOUND_FILES``）截断，所以先截断再过滤会让探针
            # 脚本占满配额 —— 真交付物被挤掉，过滤后一个都不剩，用户收到
            # 「什么都没发」。先滤后截断，配额才落在该发的文件上。
            touched: List[Path] = []
            # A truncated snapshot is ``None`` with strict=True: never diff a
            # missing half, or every old file looks like this round's output.
            if baseline_ok and before is not None and after is not None:
                touched = [
                    p for p in diff_touched_files(before, after)
                    if not self_use_tooling_file(p.name)
                ]
                touched = select_sendable_paths(touched, root_list)
            heuristic: List[Path] = []
            if not explicit:
                heuristic = [
                    p for p in resolve_sendable_files(reply, root_list)
                    if not self_use_tooling_file(p.name)
                ]
            if explicit:
                files = merge_sendable_candidates(explicit, [])
            else:
                files = merge_sendable_candidates(touched, heuristic)
            if not files:
                return 0
            # 可观测（路径脱敏为文件名）：区分「本轮没产出」与「产出了但发失败」。
            logger.info(
                "weixin: 出站文件候选 candidates=%d (explicit=%d touched=%d "
                "heuristic=%d) names=%s", len(files), len(explicit),
                len(touched), len(heuristic), [p.name for p in files])
            sent = await self.send_files_best_effort(
                client, to_user_id, files, context_token=context_token)
            if sent < len(files):
                logger.warning(
                    "weixin: 出站文件未全部发出 sent=%d/%d names=%s "
                    "（文本回复照发，不补说明）", sent, len(files),
                    [p.name for p in files])
            logger.info("weixin: 出站文件实发 sent=%d/%d names=%s",
                        sent, len(files), [p.name for p in files])
            return sent
        except Exception:  # noqa: BLE001 - 文件这条路整体 best-effort
            logger.exception("weixin: 出站文件流程异常（已忽略，文本照发）")
            return 0

    async def deliver_reply(self, client: ILinkClient, to_user_id: str,
                            text: str, *,
                            context_token: Optional[str] = None,
                            max_chunks: Optional[int] = None) -> ReplyDelivery:
        """把一条**完整回复**分段渐进投递给一个聊天对象。

        —— **不是 token 流**：``text`` 到手时已是完整字符串（见模块顶部说明）。
        短回复（≤ 阈值）就是一条，与改动前逐字一致；长回复按自然边界切成
        ≤ ``max_chunks`` 段逐条发出，拼接逐字等于 ``text``。

        中途失败 → 把**剩余部分**拼成一条再投
        :data:`WEIXIN_STREAM_REMAINDER_RETRIES` 次（≥1）；仍失败则返回
        ``ok=False``（``failed_at`` 指出边界），**绝不静默截断**。

        ``send_text``（审批推送 / 测试 `/send`）不走这里，仍是单条 —— 与改动前
        一致。
        """
        chunks = split_reply_for_delivery(text, max_chunks=max_chunks)
        if not chunks:
            return ReplyDelivery([], 0, True, None, "", "")

        delay = _stream_delay_seconds()
        delivered: List[str] = []
        for i, chunk in enumerate(chunks):
            if i and delay:
                await asyncio.sleep(delay)
            try:
                # client_id 生成一次、本段（含潜在重试）复用，防服务端重复落库。
                await self._send_reply_chunk(
                    client, to_user_id, chunk, context_token, build_client_id())
            except Exception as exc:  # noqa: BLE001 - 出站失败要显式处理，不吞
                return await self._deliver_remainder(
                    client, to_user_id, chunks, i, delivered, context_token, exc)
            delivered.append(chunk)
        return ReplyDelivery(chunks, len(chunks), True, None, "",
                             "".join(delivered))

    async def _deliver_remainder(
        self, client: ILinkClient, to_user_id: str, chunks: List[str],
        failed_index: int, delivered: List[str], context_token: Optional[str],
        first_exc: Exception,
    ) -> ReplyDelivery:
        """第 ``failed_index`` 段发送失败：把**剩余部分**拼成一条整体重投。

        剩余的 ``"".join(chunks[failed_index:])`` 是一条**完整**的剩余文本，所以
        用户最终要么拿到它（合并成一条），要么收到 ``ok=False`` 的明确失败 —— 不会
        在微信里留半截。重投复用同一个 ``client_id``（服务端去重）。
        """
        remainder = "".join(chunks[failed_index:])
        rest_client_id = build_client_id()
        last_exc: Exception = first_exc
        for _attempt in range(max(1, WEIXIN_STREAM_REMAINDER_RETRIES)):
            try:
                await self._send_reply_chunk(client, to_user_id, remainder,
                                             context_token, rest_client_id)
            except Exception as exc:  # noqa: BLE001
                last_exc = exc
                continue
            delivered.append(remainder)
            return ReplyDelivery(chunks, len(delivered), True, None, "",
                                 "".join(delivered))
        logger.error(
            "weixin: 分段投递失败，第 %d/%d 段起（已送达 %d 条）重投 %d 次仍失败: %s",
            failed_index + 1, len(chunks), len(delivered),
            WEIXIN_STREAM_REMAINDER_RETRIES, type(last_exc).__name__)
        return ReplyDelivery(
            chunks, len(delivered), False, failed_index,
            f"{type(last_exc).__name__}: {last_exc}", "".join(delivered))

    # -- 出站（主动发送） ------------------------------------------------

    async def send_text(self, account_id: str, to_user_id: str, text: str,
                        context_token: Optional[str] = None) -> Dict[str, Any]:
        """给一个聊天对象主动发文本（测试 / 主动推送用）。"""
        client = await self.client_for(account_id)
        if context_token is None:
            context_token = await self.store.get_context_token(account_id, to_user_id)
        return await client.send_message(build_text_message(
            to_user_id, text, context_token=context_token))


# ---------------------------------------------------------------------------
# 未经真样本验证（诚实边界）
# ---------------------------------------------------------------------------
#
# 本模块里**所有**「微信 CDN 媒体」相关的字段名 / 形状，都是照官方 MIT 许可插件
# ``@tencent-weixin/openclaw-weixin@2.4.9`` 的 TypeScript 源码推断的（源码文件名
# 见各段注释），**不是**从真实网关的响应抓下来的样本：
#
# * 入站：``item_list`` 里 ``image_item`` / ``video_item`` / ``file_item`` 的子字段、
#   ``media.encrypt_query_param`` / ``media.aes_key`` / ``image_item.aeskey``、
#   ``cdn/cdn-url.js`` 的下载 URL 形状；
# * 出站：``ilink/bot/getuploadurl`` 的请求字段与 ``{upload_param, upload_full_url}``
#   响应、``cdn/cdn-url.js`` 的上传 URL 形状、CDN 上传响应头 ``x-encrypted-param``、
#   以及 ``file_item``（type=4）的 ``file_name`` / ``len`` 与 ``media.aes_key`` 的
#   base64(hex) 编码。
#
# 这些**没有在真实微信上端到端跑过**（需要真机扫码登录 + 真实收发链路）。离线测试
# 只覆盖本地加解密往返、字段形状与兼底逻辑（见 ``tests/test_weixin_media_inbound.py``
# 与 ``tests/test_weixin_media_outbound.py``）。若真机字段名与推断不符，先改这里，
# 再改测试。

