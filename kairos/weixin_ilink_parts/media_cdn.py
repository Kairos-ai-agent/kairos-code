"""iLink 媒体层：入站下载解密、出站 AES-ECB 加密上传 CDN。

从 ``kairos/weixin_ilink.py`` 拆出。两条路径都是「协议细节 + 字节操作」：
AES-128-ECB 的 padding、CDN 的 query 参数、文件消息项的字段形状。它们与
通道的流程无关，也最容易因为一个字段名写错而静默失效——放在一个只做这件事
的模块里，配着 ``tests/test_weixin_media_*.py`` 读。
"""
from __future__ import annotations

import base64
import logging
import re
import secrets
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Optional
from urllib.parse import quote

from kairos.weixin_ilink_parts.protocol import (
    _MEDIA_ITEM_FIELDS,
    _MEDIA_LABELS,
    API_TIMEOUT,
    WEIXIN_CDN_BASE_URL,
    WEIXIN_MEDIA_MAX_BYTES,
    MessageItemType,
    MessageState,
    MessageType,
    build_client_id,
)

logger = logging.getLogger(__name__)

__all__ = [
    "MediaDownloadError",
    "MediaRef",
    "MediaUploadError",
    "UploadMediaType",
    "WEIXIN_MAX_OUTBOUND_FILES",
    "WEIXIN_UPLOAD_MAX_ATTEMPTS",
    "WeixinMediaUpload",
    "_IMAGE_MAGIC",
    "_PATH_TOKEN_RE",
    "_ext_from_magic",
    "_httpx_fetch_media",
    "_httpx_post_cdn",
    "_media_filename",
    "_pkcs7_unpad",
    "_resolve_media_key",
    "_safe_media_name",
    "_unique_media_path",
    "aes_ecb_padded_size",
    "build_cdn_download_url",
    "build_cdn_upload_url",
    "build_file_media",
    "build_file_message",
    "build_file_message_item",
    "decrypt_aes_ecb",
    "download_media_to",
    "encrypt_aes_ecb",
    "extract_media_refs",
    "parse_aes_key",
    "upload_file_to_cdn",
]

# ---------------------------------------------------------------------------
# 入站媒体：取引用 → 下载 → 解密 → 落盘
# ---------------------------------------------------------------------------

@dataclass
class MediaRef:
    """一条待下载的入站媒体项（字段名/形状照官方协议，原样保留）。

    ``kind`` 是 ``image`` / ``video`` / ``file``。密钥有两种来源：

    * ``image_item.aeskey``（32 位十六进制串）优先用于图片；
    * ``media.aes_key``（base64）用于其它类型，图片无前者时也用它。

    服务端若直给 ``media.full_url`` 就优先用它，否则用
    ``encrypt_query_param`` 拼 CDN 下载地址。
    """

    kind: str
    item_type: int
    label: str
    encrypt_query_param: str = ""
    aes_key: str = ""
    image_aeskey_hex: str = ""
    full_url: str = ""
    file_name: str = ""

    @property
    def has_media(self) -> bool:
        """这条 item 里到底有没有可下载的媒体地址。"""
        return bool(self.encrypt_query_param or self.full_url)


class MediaDownloadError(RuntimeError):
    """入站媒体下载 / 解密 / 落盘失败；``reason`` 是可直接展示的中文原因。"""

    def __init__(self, reason: str, *, kind: str = "",
                 too_large: bool = False) -> None:
        super().__init__(reason)
        self.reason = reason
        self.kind = kind
        self.too_large = too_large


def extract_media_refs(msg: Dict[str, Any]) -> List[MediaRef]:
    """从一条 ``WeixinMessage`` 里取出图片 / 视频 / 文件的下载引用。

    与 :func:`extract_text` 并存：文本走 ``extract_text``（媒体仍给出占位符
    ``[图片]``，保证只有媒体、没有正文的消息也能通过 ``is_user_message``），
    媒体引用走这里再真正下载。没有可下载地址的 item 会被跳过。
    """
    refs: List[MediaRef] = []
    for item in (msg.get("item_list") or []):
        if not isinstance(item, dict):
            continue
        itype = item.get("type")
        spec = _MEDIA_ITEM_FIELDS.get(itype)
        if spec is None or itype is None:
            continue
        # A spec was found, so ``itype`` is one of the known media types
        # (an int) — the JSON always carries the type as a number.
        kind, field = spec
        item_type = int(itype)
        sub = item.get(field) or {}
        media = sub.get("media") or {}
        ref = MediaRef(
            kind=kind,
            item_type=item_type,
            label=_MEDIA_LABELS.get(item_type, f"[{kind}]"),
            encrypt_query_param=str(media.get("encrypt_query_param") or ""),
            aes_key=str(media.get("aes_key") or ""),
            image_aeskey_hex=(str(sub.get("aeskey") or "") if kind == "image"
                              else ""),
            full_url=str(media.get("full_url") or ""),
            file_name=str(sub.get("file_name") or ""),
        )
        if ref.has_media:
            refs.append(ref)
    return refs


def build_cdn_download_url(encrypted_query_param: str,
                           cdn_base_url: str = WEIXIN_CDN_BASE_URL) -> str:
    """拼 CDN 下载地址（官方 ``cdn/cdn-url.js:buildCdnDownloadUrl``）。"""
    return (f"{cdn_base_url.rstrip('/')}/download"
            f"?encrypted_query_param={quote(str(encrypted_query_param), safe='')}")


def parse_aes_key(aes_key_base64: str) -> bytes:
    """``CDNMedia.aes_key`` → 16 字节 AES key（官方 ``pic-decrypt.js:parseAesKey``）。

    两种编码都要认：base64(原始 16 字节) 和 base64(32 位十六进制串)。
    """
    try:
        decoded = base64.b64decode(str(aes_key_base64 or ""), validate=False)
    except Exception as exc:  # noqa: BLE001 - binascii.Error 等
        raise MediaDownloadError("aes_key 不是合法 base64") from exc
    if len(decoded) == 16:
        return decoded
    if len(decoded) == 32:
        try:
            text = decoded.decode("ascii")
        except UnicodeDecodeError:
            text = ""
        if re.fullmatch(r"[0-9a-fA-F]{32}", text or ""):
            return bytes.fromhex(text)
    raise MediaDownloadError(
        "aes_key 必须是 16 字节原始 key 或 32 位十六进制串")


def _pkcs7_unpad(data: bytes) -> bytes:
    """去掉 PKCS7 填充（Node 的 decipher.final() 会自动做，Python 不会）。"""
    if not data:
        raise MediaDownloadError("解密结果为空")
    pad = data[-1]
    if pad < 1 or pad > 16 or pad > len(data):
        raise MediaDownloadError("解密结果填充非法（密钥或数据不匹配）")
    return data[:-pad]


def decrypt_aes_ecb(ciphertext: bytes, key: bytes) -> bytes:
    """AES-128-ECB + PKCS7 解密（官方 ``cdn/aes-ecb.js:decryptAesEcb``）。"""
    if len(key) != 16:
        raise MediaDownloadError("AES key 长度不是 16 字节")
    try:
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    except ImportError as exc:  # pragma: no cover - 部署缺依赖时才触发
        raise MediaDownloadError("服务端缺少 cryptography 依赖，无法解密媒体") from exc
    decryptor = Cipher(algorithms.AES(key), modes.ECB()).decryptor()
    return decryptor.update(ciphertext) + decryptor.finalize()


_IMAGE_MAGIC = (
    (b"\x89PNG\r\n\x1a\n", ".png"),
    (b"\xff\xd8\xff", ".jpg"),
    (b"GIF87a", ".gif"),
    (b"GIF89a", ".gif"),
)


def _ext_from_magic(data: bytes) -> str:
    """按魔数猜图片后缀（图片协议不带原文件名）。"""
    for sig, ext in _IMAGE_MAGIC:
        if data.startswith(sig):
            return ext
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ".webp"
    if data[:2] == b"BM":
        return ".bmp"
    return ""


def _safe_media_name(name: str) -> str:
    """只留 basename、去穿越、去非法字符（与 Web 附件目录同一套命名纪律）。"""
    base = Path(str(name or "")).name.replace("\\", "_").strip()
    if base in ("", ".", ".."):
        return ""
    for ch in '<>:"|?*\x00':
        base = base.replace(ch, "_")
    return base[:180]


def _unique_media_path(dir_path: Path, name: str) -> Path:
    """``cat.png`` → ``cat.png`` / ``cat-1.png`` …"""
    target = dir_path / name
    if not target.exists():
        return target
    stem, suffix = target.stem, target.suffix
    for i in range(1, 1000):
        cand = dir_path / f"{stem}-{i}{suffix}"
        if not cand.exists():
            return cand
    return dir_path / f"{stem}-{secrets.token_hex(3)}{suffix}"


def _media_filename(ref: MediaRef, data: bytes) -> str:
    """给落盘文件起名：文件保留原名，图片/视频用带魔数后缀的生成名。"""
    token = secrets.token_hex(6)
    if ref.kind == "file":
        base = _safe_media_name(ref.file_name)
        if not base:
            return f"weixin-file-{token}{_ext_from_magic(data) or '.bin'}"
        if not Path(base).suffix:
            base += _ext_from_magic(data) or ".bin"
        return base
    if ref.kind == "video":
        return f"weixin-video-{token}.mp4"
    return f"weixin-image-{token}{_ext_from_magic(data) or '.img'}"


def _resolve_media_key(ref: MediaRef) -> Optional[bytes]:
    """取这条媒体的 AES key；图片可能没有（明文下载），返回 None。"""
    if ref.kind == "image":
        hex_key = (ref.image_aeskey_hex or "").strip()
        if hex_key:
            if re.fullmatch(r"[0-9a-fA-F]{32}", hex_key):
                return bytes.fromhex(hex_key)
            raise MediaDownloadError("image_item.aeskey 不是 32 位十六进制串")
        if ref.aes_key:
            return parse_aes_key(ref.aes_key)
        return None
    if ref.aes_key:
        return parse_aes_key(ref.aes_key)
    return None


async def _httpx_fetch_media(url: str, max_bytes: int) -> bytes:
    """默认取字节流：流式读，超限即中止（不把整个大文件先读进内存）。"""
    import httpx

    async with httpx.AsyncClient(timeout=API_TIMEOUT, follow_redirects=True) as client:
        async with client.stream("GET", url) as resp:
            if resp.status_code >= 400:
                raise MediaDownloadError(f"CDN 返回 HTTP {resp.status_code}")
            declared = resp.headers.get("content-length")
            if declared and declared.isdigit() and int(declared) > max_bytes:
                raise MediaDownloadError(
                    f"文件超过 {max_bytes // (1024 * 1024)} MiB 上限",
                    too_large=True)
            chunks: List[bytes] = []
            total = 0
            async for chunk in resp.aiter_bytes():
                total += len(chunk)
                if total > max_bytes:
                    raise MediaDownloadError(
                        f"文件超过 {max_bytes // (1024 * 1024)} MiB 上限",
                        too_large=True)
                chunks.append(chunk)
    return b"".join(chunks)


async def download_media_to(
    ref: MediaRef,
    dest_dir: Path,
    *,
    cdn_base_url: str = WEIXIN_CDN_BASE_URL,
    max_bytes: int = WEIXIN_MEDIA_MAX_BYTES,
    fetcher: Optional[Callable[[str, int], Awaitable[bytes]]] = None,
) -> Path:
    """下载 + 解密一条入站媒体，写进 ``dest_dir``，返回写入的绝对路径。

    失败一律抛 :class:`MediaDownloadError`（带可读 ``reason``），**绝不静默**。
    ``fetcher`` 仅供离线测试注入；默认走 ``httpx`` 打真实 CDN。
    """
    if not ref.has_media:
        raise MediaDownloadError("消息里没有可下载的媒体地址", kind=ref.kind)

    url = ref.full_url.strip() or build_cdn_download_url(
        ref.encrypt_query_param, cdn_base_url)
    fetch = fetcher or _httpx_fetch_media
    try:
        raw = await fetch(url, max_bytes + 16)
    except MediaDownloadError:
        raise
    except Exception as exc:  # noqa: BLE001 - 网络/超时/协议等
        raise MediaDownloadError(
            f"下载失败: {type(exc).__name__}", kind=ref.kind) from exc

    key = _resolve_media_key(ref)
    if key is None and ref.kind != "image":
        raise MediaDownloadError("缺少解密密钥（aes_key）", kind=ref.kind)

    data = raw
    if key is not None:
        try:
            data = _pkcs7_unpad(decrypt_aes_ecb(raw, key))
        except MediaDownloadError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise MediaDownloadError(
                f"解密失败: {type(exc).__name__}", kind=ref.kind) from exc

    if len(data) > max_bytes:
        raise MediaDownloadError(
            f"文件超过 {max_bytes // (1024 * 1024)} MiB 上限",
            kind=ref.kind, too_large=True)

    dest_dir.mkdir(parents=True, exist_ok=True)
    target = _unique_media_path(dest_dir, _media_filename(ref, data))
    try:
        target.write_bytes(data)
    except OSError as exc:
        raise MediaDownloadError(
            f"写盘失败: {type(exc).__name__}", kind=ref.kind) from exc
    return target


# ---------------------------------------------------------------------------
# 出站媒体（agent 生成/引用的文件）—— 取参数 → AES-ECB 加密 → 上传 CDN → 文件消息项
# ---------------------------------------------------------------------------
#
# 这是入站媒体那套（:func:`extract_media_refs` / :func:`download_media_to`）的
# **镜像**：入站是「拿 encrypt_query_param → 下载密文 → 用 aes_key 解密 → 落盘」；
# 出站是「本地明文 → 用**新生成的** aes_key 加密 → 上传 CDN → 拿回
# encrypt_query_param → 写进文件消息项」。两边用的是**同一个** AES-128-ECB +
# PKCS7 方案、**同一套 key 解析**（出站写进去的 ``media.aes_key`` 就是
# base64(32 位十六进制串)，正是入站 :func:`parse_aes_key` 认的两种编码之一），
# 所以「发出去的项」与「收到时的项」字段形状一一对应。
#
# 事实来源：官方 MIT 许可插件 ``@tencent-weixin/openclaw-weixin@2.4.9`` 的
# TypeScript 源码（本地只读副本，**代码不搬进本仓库**，只借字段形状/接口事实）：
#
# * 上传链各步（hash → 生成 filekey/aeskey → getUploadUrl → 加密 → POST）
#                              ``cdn/upload.ts`` 的 ``uploadMediaToCdn``
# * AES-128-ECB 加密 / 密文长度 ``cdn/aes-ecb.ts``
# * CDN 上传 URL 形状           ``cdn/cdn-url.ts:buildCdnUploadUrl``
# * CDN POST 与响应头           ``cdn/cdn-upload.ts``（``x-encrypted-param``）
# * 取上传参数的请求字段         ``api/api.ts:getUploadUrl`` / ``api/types.ts:GetUploadUrlReq``
# * media_type 取值            ``api/types.ts:UploadMediaType``
# * file 消息项字段形状         ``messaging/send.ts:sendFileMessageWeixin``
# * ``media.aes_key`` 的编码    ``messaging/send.ts``（``Buffer.from(hex).toString("base64")``）
#
# 我们**没有**真实 iLink 上传响应样本：以上是照源码推断的字段名/形状，与真实网关
# 是否逐字一致未经实测（见模块末的「未经真样本验证」说明）。
#
# 安全：``aeskey`` / ``filekey`` / 上传参数都是**每次调用新生成**的临时值，绝不写进
# 日志、异常信息或测试快照；日志只记文件名与错误类型。

#: proto: UploadMediaType —— 取上传参数时的 ``media_type``。
#: 出站只走 FILE（见 :func:`build_file_message_item`），与入站 ``MessageItemType.FILE``
#: (=4) 对应。
UploadMediaType = {"IMAGE": 1, "VIDEO": 2, "FILE": 3, "VOICE": 4}

#: CDN 上传失败重试次数（官方 ``cdn/cdn-upload.ts:UPLOAD_MAX_RETRIES`` = 3）。
#: 4xx（客户端错误）不重试；服务端错误 / 网络错重试。
WEIXIN_UPLOAD_MAX_ATTEMPTS = 3

#: 一条回复里**最多**发几个文件。保守：只发「回复里明确点名的、工作区内真实存在
#: 的文件」，且封顶，避免把聊天窗口刷爆（见 :func:`resolve_sendable_files`）。
WEIXIN_MAX_OUTBOUND_FILES = 3


class MediaUploadError(RuntimeError):
    """出站文件上传 / 加密失败；``reason`` 是可直接展示的中文原因。

    ``too_large=True`` 表示超限（不上传）；``client_error=True`` 表示 CDN 明确
    拒绝了这次上传（4xx），不应重试。
    """

    def __init__(self, reason: str, *, too_large: bool = False,
                 client_error: bool = False) -> None:
        super().__init__(reason)
        self.reason = reason
        self.too_large = too_large
        self.client_error = client_error


@dataclass
class WeixinMediaUpload:
    """一次成功上传的结果（字段名照官方 ``UploadedFileInfo``）。"""

    filekey: str
    download_encrypted_query_param: str   # → file_item.media.encrypt_query_param
    aeskey_hex: str                       # → base64 后进 file_item.media.aes_key
    file_size: int                        # 明文大小 → file_item.len
    file_size_ciphertext: int             # 密文大小（AES-ECB + PKCS7）


def aes_ecb_padded_size(plaintext_size: int) -> int:
    """AES-128-ECB 加密后的密文长度（PKCS7 补齐到 16 的整数倍）。

    官方 ``cdn/aes-ecb.ts:aesEcbPaddedSize``：``ceil((n + 1) / 16) * 16`` ——
    注意 **+1**：明文恰好是 16 的整数倍时，PKCS7 仍要再加一整块填充。
    """
    n = max(0, int(plaintext_size))
    return ((n + 1 + 15) // 16) * 16


def encrypt_aes_ecb(plaintext: bytes, key: bytes) -> bytes:
    """AES-128-ECB + PKCS7 加密（官方 ``cdn/aes-ecb.ts:encryptAesEcb``）。

    Node 的 ``createCipheriv`` 默认就加 PKCS7 填充，Python 不会 —— 所以这里
    自己补填充。与 :func:`decrypt_aes_ecb` 严格互为逆运算（见测试）。
    """
    if len(key) != 16:
        raise MediaUploadError("AES key 长度不是 16 字节")
    try:
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    except ImportError as exc:  # pragma: no cover - 部署缺依赖时才触发
        raise MediaUploadError("服务端缺少 cryptography 依赖，无法加密媒体") from exc
    pad = 16 - (len(plaintext) % 16)
    padded = plaintext + bytes([pad]) * pad
    enc = Cipher(algorithms.AES(key), modes.ECB()).encryptor()
    return enc.update(padded) + enc.finalize()


def build_cdn_upload_url(upload_param: str, filekey: str,
                         cdn_base_url: str = WEIXIN_CDN_BASE_URL) -> str:
    """拼 CDN **上传**地址（官方 ``cdn/cdn-url.ts:buildCdnUploadUrl``）。

    与下载地址 :func:`build_cdn_download_url` 同源：同一个 CDN 根，路径改成
    ``/upload``，多带一个 ``filekey``。服务端若直给 ``upload_full_url`` 就优先用
    它（见 :func:`upload_file_to_cdn`），这个函数只是兜底拼接。
    """
    return (f"{cdn_base_url.rstrip('/')}/upload"
            f"?encrypted_query_param={quote(str(upload_param), safe='')}"
            f"&filekey={quote(str(filekey), safe='')}")


def build_file_media(encrypt_query_param: str, aeskey_hex: str) -> Dict[str, Any]:
    """构造 ``file_item.media``（proto: CDNMedia）。

    字段形状照官方 ``messaging/send.ts:sendFileMessageWeixin``：

    * ``encrypt_query_param``：CDN 下载参数（上传成功后由响应头给出）；
    * ``aes_key``：**base64(32 位十六进制串)** —— 官方是
      ``Buffer.from(hex).toString("base64")``，即「先把 hex 当 ASCII 字节，再 base64」。
      这正是入站 :func:`parse_aes_key` 认的第二种编码，两边因此可对扣；
    * ``encrypt_type``：1（打包缩略图/中图等信息），照官方出站固定值。
    """
    return {
        "encrypt_query_param": str(encrypt_query_param or ""),
        "aes_key": base64.b64encode(
            str(aeskey_hex or "").encode("ascii")).decode("ascii"),
        "encrypt_type": 1,
    }


def build_file_message_item(file_name: str, *, plaintext_size: int,
                            encrypt_query_param: str,
                            aeskey_hex: str) -> Dict[str, Any]:
    """构造一条 ``FILE``（type=4）消息项（proto: MessageItem）。

    字段形状照官方 ``messaging/send.ts:sendFileMessageWeixin``：

    ::

        {
          "type": 4,                         # MessageItemType.FILE
          "file_item": {
            "media": { "encrypt_query_param": <CDN 下载参数>,
                       "aes_key": <base64(hex)>, "encrypt_type": 1 },
            "file_name": "<用户看到的文件名>",
            "len": "<明文字节数，字符串>"
          }
        }

    与入站 :func:`extract_media_refs` 的 ``file_item`` 读法（``file_name`` +
    ``media.encrypt_query_param`` + ``media.aes_key``）严格对称。官方此处**不写**
    ``md5``（类型里是可选项），本实现同样不写，保持逐字段一致。
    """
    return {
        "type": MessageItemType["FILE"],
        "file_item": {
            "media": build_file_media(encrypt_query_param, aeskey_hex),
            "file_name": str(file_name or "")[:180],
            "len": str(int(plaintext_size)),
        },
    }


def build_file_message(to_user_id: str, item: Dict[str, Any], *,
                       context_token: Optional[str] = None,
                       run_id: Optional[str] = None,
                       client_id: Optional[str] = None) -> Dict[str, Any]:
    """把一条文件项包成 ``sendmessage`` 的 ``WeixinMessage``（一条消息只装一个项）。

    官方 ``messaging/send.ts`` 的 ``sendMediaItems`` 明确「Each item is sent as its
    own request so that item_list always has exactly one entry」—— 这里照做。
    其余字段（``from_user_id`` 空串、BOT、FINISH、``context_token`` 原样回带）与
    :func:`build_text_message` 完全一致。
    """
    msg: Dict[str, Any] = {
        "from_user_id": "",
        "to_user_id": to_user_id,
        "client_id": client_id or build_client_id(),
        "message_type": MessageType["BOT"],
        "message_state": MessageState["FINISH"],
        "item_list": [item],
    }
    if context_token:
        msg["context_token"] = context_token
    if run_id:
        msg["run_id"] = run_id
    return msg


async def _httpx_post_cdn(url: str, ciphertext: bytes) -> str:
    """默认上传实现：POST 密文到 CDN，返回响应头 ``x-encrypted-param``。

    这是**唯一**会打真实 CDN 的地方；测试一律注入 ``poster``，绝不联网。
    """
    import httpx

    async with httpx.AsyncClient(timeout=API_TIMEOUT) as client:
        resp = await client.post(
            url, content=ciphertext,
            headers={"Content-Type": "application/octet-stream"})
    if 400 <= resp.status_code < 500:
        # 明确被拒（含服务端给的 x-error-message）→ 不重试。
        raise MediaUploadError(
            f"CDN 上传被拒 HTTP {resp.status_code}", client_error=True)
    if resp.status_code != 200:
        raise MediaUploadError(f"CDN 上传失败 HTTP {resp.status_code}")
    param = resp.headers.get("x-encrypted-param")
    if not param:
        raise MediaUploadError("CDN 响应缺少 x-encrypted-param 头")
    return param


async def upload_file_to_cdn(
    path: Path | str,
    *,
    client: Any,
    to_user_id: str,
    cdn_base_url: str = WEIXIN_CDN_BASE_URL,
    max_bytes: int = WEIXIN_MEDIA_MAX_BYTES,
    poster: Optional[Callable[[str, bytes], Awaitable[str]]] = None,
    attempts: int = WEIXIN_UPLOAD_MAX_ATTEMPTS,
) -> WeixinMediaUpload:
    """把一个本地文件上传到微信 CDN，返回构造文件项所需的一切。

    步骤（官方 ``cdn/upload.ts:uploadMediaToCdn`` 的镜像）：

    1. 读明文，算 ``rawsize`` 与 ``rawfilemd5``（md5 十六进制）；
    2. 算密文长度 ``filesize``（AES-ECB + PKCS7）；明文超 ``max_bytes`` → 直接拒；
    3. 新生成 ``filekey``（16 随机字节的 hex）与 ``aeskey``（16 随机字节）；
    4. ``client.get_upload_url(...)`` 取上传参数；
    5. 用 ``aeskey`` 加密明文，POST 到上传地址，取回 ``x-encrypted-param``。

    失败一律抛 :class:`MediaUploadError`；``client`` 缺 ``get_upload_url``（例如
    测试注入的假 client）也抛这个（不静默）。``poster`` 仅供离线测试注入。
    """
    p = Path(str(path))
    try:
        size = p.stat().st_size
    except OSError as exc:
        raise MediaUploadError(f"读取文件失败: {type(exc).__name__}") from exc
    if size > max_bytes:
        raise MediaUploadError(
            f"文件超过 {max_bytes // (1024 * 1024)} MiB 上限", too_large=True)
    try:
        plaintext = p.read_bytes()
    except OSError as exc:
        raise MediaUploadError(f"读取文件失败: {type(exc).__name__}") from exc

    import hashlib

    rawsize = len(plaintext)
    rawfilemd5 = hashlib.md5(plaintext).hexdigest()
    filesize = aes_ecb_padded_size(rawsize)
    filekey = secrets.token_hex(16)
    aeskey = secrets.token_bytes(16)

    get_upload_url = getattr(client, "get_upload_url", None)
    if get_upload_url is None:
        raise MediaUploadError("当前客户端不支持取上传参数（get_upload_url）")
    try:
        resp = await get_upload_url(
            filekey=filekey, media_type=UploadMediaType["FILE"],
            to_user_id=to_user_id, rawsize=rawsize, rawfilemd5=rawfilemd5,
            filesize=filesize, aeskey=aeskey.hex(), no_need_thumb=True)
    except MediaUploadError:
        raise
    except Exception as exc:  # noqa: BLE001 - 网络/协议/鉴权等
        raise MediaUploadError(
            f"取上传参数失败: {type(exc).__name__}") from exc
    if not isinstance(resp, dict):
        raise MediaUploadError("取上传参数返回了非对象")

    upload_full_url = str(resp.get("upload_full_url") or "").strip()
    upload_param = str(resp.get("upload_param") or "").strip()
    if not upload_full_url and not upload_param:
        raise MediaUploadError("服务端未返回上传地址（需要 upload_full_url 或 upload_param）")
    url = upload_full_url or build_cdn_upload_url(upload_param, filekey, cdn_base_url)

    ciphertext = encrypt_aes_ecb(plaintext, aeskey)
    post = poster or _httpx_post_cdn
    last_exc: MediaUploadError = MediaUploadError("CDN 上传失败")
    for attempt in range(1, max(1, int(attempts)) + 1):
        try:
            download_param = await post(url, ciphertext)
        except MediaUploadError as exc:
            last_exc = exc
            if exc.client_error:      # 4xx 明确被拒 → 不重试
                raise
        except Exception as exc:  # noqa: BLE001 - 网络错误 → 可重试
            last_exc = MediaUploadError(f"CDN 上传失败: {type(exc).__name__}")
        else:
            if not download_param:
                raise MediaUploadError("CDN 未返回下载参数")
            return WeixinMediaUpload(
                filekey=filekey,
                download_encrypted_query_param=str(download_param),
                aeskey_hex=aeskey.hex(),
                file_size=rawsize,
                file_size_ciphertext=filesize,
            )
        logger.debug("weixin: CDN 上传第 %d/%d 次失败", attempt, attempts)
    raise last_exc


# 路径候选：一段不含空白/引号/括号/中文标点的连续串；其**最后一段**要含一个点
# （像 ``报告.md`` / ``outputs/report.md`` / ``C:\x\a.txt`` 这样带后缀），否则不算。
# 「带不带路径分隔符」都可——裸文件名（``报告.md``）在项目根下真实存在时也是有意义
# 的相对路径；是否存在 / 是否在围墙内由 :func:`resolve_sendable_files` 用同一套
# 围墙判定来过滤。这样普通中文句子、单字、无后缀的词都不会被当成文件。
_PATH_TOKEN_RE = re.compile(r"""[^\s"'`<>|*?\[\](){}，。；：、]+""")


