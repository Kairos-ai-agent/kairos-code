"""微信官方 ClawBot / iLink 通道的 HTTP 接口。

路由一览::

    POST   /api/weixin/login/start              取二维码（点一下出码）
    GET    /api/weixin/login/status?qrcode=<id> 轮询扫码状态（扫码后自动建账号）
    GET    /api/weixin/login/qr.png?qrcode=<id> 登录二维码 PNG（可扫；省略 qrcode 则现取一张）
    GET    /api/weixin/accounts                 列出账号（脱敏，无 token）
    DELETE /api/weixin/accounts/{id}            删除账号（停轮询 + 清数据）
    POST   /api/weixin/accounts/{id}/send       用某账号主动发一条（测试用）
    GET    /api/weixin/bindings                 列出 账号+聊天对象 → 项目 的绑定

安全：``token`` 是密钥，本路由**绝不**把它放进任何响应（含错误响应），
也不写日志。``/login/status`` 只回 :meth:`WeixinLoginSession.public_state`
（结构里没有 token 字段）；``/accounts`` 用 ``WeixinAccount.to_dict()``。

扫描登录的完整流：``login/start`` 拿到二维码 id 和图片内容（前端渲染成
QR），前端轮询 ``login/status``；服务端每次 ``poll()`` 一次。当状态变为
``confirmed`` 时，token 落库（``WeixinAccountStore``）、该账号的后台长轮询
协程启动，接口只回账号 id。
"""
from __future__ import annotations

import io
import logging
import re
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel

from api.auth import require_admin, require_confirmed_write

from api.routes.projects import (
    ATTACHMENTS_DIRNAME,
    _project_root,
    attachment_prompt_block,
)
from kairos.feishu import parse_command
from kairos.im_gate import BUSY_REPLY, LaneBusy, get_gate
from kairos.weixin_approvals import APPROVAL_COMMANDS, stop_project
from kairos.weixin_ilink import (
    DEFAULT_BOT_TYPE,
    WEIXIN_MEDIA_MAX_BYTES,
    ILinkClient,
    ILinkError,
    MediaDownloadError,
    WeixinAccountStore,
    WeixinChannel,
    WeixinLoginSession,
    download_media_to,
)

logger = logging.getLogger(__name__)

# Every route here is a management surface (login sessions, accounts, sends,
# bindings). Previously all of them were reachable without any credential.
router = APIRouter(prefix="/api/weixin", tags=["weixin"],
                   dependencies=[Depends(require_admin)])

# 运行期依赖，由 api/app.py 的 lifespan 注入。
_channel: Optional[WeixinChannel] = None
_store: Optional[WeixinAccountStore] = None
# 审批桥：把闸门的问题推到微信、把 /approve /deny 接回现有的审批机制。
# 由 api/app.py 的 lifespan 注入；为 None 时这几个命令回一条可读提示
# （待审批的动作仍会按超时自动拒绝 —— fail-closed 不变）。
_approval_bridge: Optional[Any] = None
# 取二维码 / 轮询登录时用的客户端工厂（测试可指向本地 mock）。
_login_client_factory: Optional[Callable[[], ILinkClient]] = None
# 进行中的登录会话：qrcode id → WeixinLoginSession。
_sessions: Dict[str, WeixinLoginSession] = {}
# 二维码 PNG 缓存：qrcode id → PNG 字节，同一张码只渲染一次。
# 键是二维码 id，刷新后 id 会变，所以旧图自动失效；容量上限防止无限增长。
_qr_png_cache: Dict[str, bytes] = {}
_QR_PNG_CACHE_MAX = 32


def set_dependencies(channel: Optional[WeixinChannel] = None,
                     store: Optional[WeixinAccountStore] = None,
                     login_client_factory: Optional[Callable[[], ILinkClient]] = None
                     ) -> None:
    """由 api/app.py 的 lifespan 调用，注入运行期依赖。"""
    global _channel, _store, _login_client_factory
    if channel is not None:
        _channel = channel
    if store is not None:
        _store = store
    if login_client_factory is not None:
        _login_client_factory = login_client_factory


def set_approval_bridge(bridge: Optional[Any]) -> None:
    """注入审批桥（由 api/app.py 的 lifespan 调用）。"""
    global _approval_bridge
    _approval_bridge = bridge


def reset_dependencies() -> None:
    """测试用：清空注入的依赖与会话。"""
    global _channel, _store, _login_client_factory, _approval_bridge
    _channel = None
    _store = None
    _login_client_factory = None
    _approval_bridge = None
    _sessions.clear()
    _qr_png_cache.clear()


def _check() -> WeixinAccountStore:
    if _channel is None or _store is None:
        raise HTTPException(status_code=503, detail="weixin not initialized")
    return _store


def _make_login_client() -> ILinkClient:
    if _login_client_factory is not None:
        return _login_client_factory()
    return ILinkClient()


def _purge_sessions() -> None:
    """丢掉过期 / 已完成的登录会话，避免长时间累积。"""
    for qid, session in list(_sessions.items()):
        if session.connected or session.is_expired():
            _sessions.pop(qid, None)


def _render_qr_png(content: str) -> bytes:
    """把二维码内容渲染成 PNG 字节（segno：纯 Python，无原生依赖）。

    编码的内容就是 ``qrcode_img_content``（``liteapp.weixin.qq.com`` 的链接），
    **不是** token。``segno`` 是运行依赖，但这里懒导入：缺了只让这一个接口
    返回 503，不拖垮整个 app 的导入。
    """
    import segno  # noqa: PLC0415 —— 懒导入，见上

    buf = io.BytesIO()
    # error="m" 是微信登录码通常用的纠错级别；scale=8（每模块 8px）+ border=4
    # （规范要求的 4 模块静默区）确保手机在缩略图/强光下也能扫到。
    segno.make(content, error="m").save(buf, kind="png", scale=8, border=4)
    return buf.getvalue()


def _qr_png_cached(qrcode: str, content: str) -> bytes:
    """按二维码 id 缓存 PNG；同一张码不重复渲染。"""
    png = _qr_png_cache.get(qrcode)
    if png is None:
        png = _render_qr_png(content)
        # 简单 LRU 兜底：满了先丢最旧的那个键（dict 保序）。
        while len(_qr_png_cache) >= _QR_PNG_CACHE_MAX:
            _qr_png_cache.pop(next(iter(_qr_png_cache)), None)
        _qr_png_cache[qrcode] = png
    return png


async def _session_for_qr(qrcode: str) -> WeixinLoginSession:
    """找（或现取）一个登录会话。

    - 带 ``qrcode``：命中已有会话；未知则 404。
    - 省略 ``qrcode``：等价于先调一次 ``login/start``，把新会话放进表里。
    """
    if qrcode:
        session = _sessions.get(qrcode)
        if session is None:
            raise HTTPException(status_code=404, detail="未知或已结束的登录会话")
        return session
    _purge_sessions()
    session = WeixinLoginSession(_make_login_client(),
                                 bot_type=DEFAULT_BOT_TYPE)
    try:
        await session.start()
    except ILinkError as exc:
        raise HTTPException(status_code=502,
                            detail=f"取二维码失败: {exc}") from exc
    if not session.qrcode:
        raise HTTPException(status_code=502, detail="服务器未返回二维码")
    _sessions[session.qrcode] = session
    return session


# ---------------------------------------------------------------------------
# 分发：账号 + 聊天对象 → 独立项目 → agent
# ---------------------------------------------------------------------------

async def _fold_inbound_media(project, prompt: str, media) -> "tuple[str, List[Any]]":
    """把入站媒体落盘到项目附件目录，并按 Web 同一套折进提示词。

    复用 ``api/routes/projects.py`` 的 ``attachment_prompt_block``（成功项）——
    与 Web 会话完全一致的 ``[附件]`` 块，路径相对项目根，Coder 的 file 工具与
    通用车道的只读文件工具（``kairos/skeleton/read_tools.py``）都能直接读；
    **不另写一套附件逻辑**。

    失败 / 超限 / 不支持的类型都会追加一段可读的 ``[微信媒体]`` 说明，交给
    agent（它会把结论讲给用户），**绝不静默**。

    返回 ``(prompt, images)``：``prompt`` 是折好附件块的提示词文本（与旧行为
    逐字一致）；``images`` 是**图片**经 ``kairos.multimodal.load_image`` 校验后
    得到的 ``ImageAttachment`` 列表（视频 / 文件 / 语音不在其中——它们仍只走
    「路径 + 附件文本块」）。调用方负责把这些图片作为图像 content part 传给
    支持视觉的模型（见 ``kairos/skeleton/service.run_chat_reply``）。
    """
    root = _project_root(project)
    out_dir = root / ATTACHMENTS_DIRNAME
    rels: List[str] = []
    failures: List[str] = []
    images: List[Any] = []

    for ref in media or []:
        label = getattr(ref, "label", "") or "[媒体]"
        try:
            path = await download_media_to(ref, out_dir)
        except MediaDownloadError as exc:
            reason = exc.reason
            if exc.too_large:
                reason += "（占位符 %s 保留）" % label
            failures.append(f"- {label} {reason}")
            logger.warning("weixin: 媒体未下载 kind=%s reason=%s",
                           getattr(ref, "kind", ""), reason)
            continue
        except Exception as exc:  # noqa: BLE001 - 一条坏媒体不该拖垮整条消息
            failures.append(f"- {label} 下载失败: {type(exc).__name__}")
            logger.exception("weixin: 媒体处理异常 kind=%s",
                             getattr(ref, "kind", ""))
            continue

        rels.append(f"{ATTACHMENTS_DIRNAME}/{path.name}")
        # 只有**图片**额外经 multimodal 校验，并留下 ImageAttachment 供上层作为
        # 图像 content part 交给模型（复用现有图片机制，不另写一套）。视频 / 文件
        # / 语音保持原样：只落盘 + 进附件块，绝不把二进制塞进 prompt。
        if getattr(ref, "kind", "") == "image":
            try:
                from kairos.multimodal import load_image
                images.append(load_image(path, max_bytes=WEIXIN_MEDIA_MAX_BYTES))
            except Exception as exc:  # noqa: BLE001
                failures.append(f"- {label} 已保存但图片校验失败: {exc}")
                logger.warning("weixin: 图片校验失败 path=%s err=%s",
                               path.name, exc)

    blocks: List[str] = []
    if prompt:
        blocks.append(prompt)
    if rels:
        try:
            block = attachment_prompt_block(root, rels)
        except Exception as exc:  # noqa: BLE001
            failures.append(f"- 附件说明生成失败: {exc}")
        else:
            if block:
                blocks.append(block)
    if failures:
        blocks.append("[微信媒体] 以下内容未能交给 agent：\n" + "\n".join(failures))
    return "\n\n".join(blocks), images


def _note_artifacts_for_delivery(root: Any, artifacts: Any) -> int:
    """把通用车道这一轮的产物登记到「出站文件」候选池（见 ``note_round_artifacts``）。

    ``artifacts`` 是 ``run_chat_reply(artifacts_out=...)`` 的四字段条目
    （``path`` 相对项目根 / ``name`` / ``size`` / ``mime``），由
    ``kairos/skeleton/general_tools.collect_artifacts`` 从「快照差集」得出，且已经
    把解析到项目根之外的条目丢掉了。这里只做「相对 → 绝对」的拼接并登记：
    **围墙、忽略名单、尺寸与数量上限、凭据闸全部在通道那一侧的统一门里**
    （``kairos.weixin_ilink.select_sendable_paths``），**不在这里重复判定** ——
    否则就会出现第二套策略，两条路迟早会漂移。

    没有通道在监听（例：直接调 ``dispatch`` 的单测、没有微信会话的场景）时返回 0、
    静默失效；任何异常都吞掉：登记失败只是这一次不发文件，绝不影响这一轮的回复。
    """
    if not artifacts:
        return 0
    paths: List[str] = []
    for entry in artifacts:
        rel = entry.get("path") if isinstance(entry, dict) else entry
        rel = str(rel or "").strip()
        if rel:
            paths.append(str(Path(str(root)) / rel))
    if not paths:
        return 0
    try:
        from kairos.weixin_ilink import note_round_artifacts
        added = note_round_artifacts(paths)
    except Exception:  # noqa: BLE001 - 登记失败只是不发文件
        logger.debug("weixin: 登记本轮产物失败（不发文件）", exc_info=True)
        return 0
    if added:
        logger.info("weixin: 本轮通用车道产物登记给出站发送 files=%d", added)
    return added


def _note_images_not_injected(images) -> None:
    """Coder 车道只收文本时，如实记一条 WARNING。

    Coder 的 ``chat`` 只接收文本字符串，入站图片在这里**无法**变成图像 content
    part。图片已落盘、提示词里也保留了路径（模型可以用工具去读），但模型**没有**
    以图像形式看到它 —— 绝不假装看见了。日志只记一次一行，不改变任何回复。
    """
    if images:
        logger.warning(
            "weixin: %d 张入站图片未作为图像交给模型 —— Coder 车道只接收文本；"
            "图片已保存且路径仍在提示词里（可被工具读取）", len(images))


async def _answer_message(project, text: str, *,
                          route_text: Optional[str] = None,
                          bus: Optional[Any] = None,
                          images: Optional[List[Any]] = None) -> str:
    """按 Web ``/chat`` 同一条路由决定车道：编码/长任务走 Coder，闲聊/问答走通用。

    - 复用 ``kairos.task_router.route_task``（``workspace`` = 项目根）判定车道。
    - **判定输入 = 用户自己的文字**（``route_text``，与 Web ``/chat`` 传
      ``request.message`` 一致），**不是**折了附件块之后的提示词：附件块里那句
      「用户上传了以下文件」含「文件」二字，会被路由的编码词表读成编码意图而把
      带附件的闲聊又推回 Coder。``text`` 才是交给车道（含附件块）的内容。
    - **带媒体与纯文本走同一条路由**：通用车道现在带只读文件工具
      （``kairos/skeleton/read_tools.py``），能真的读到已折进提示词的附件块
      （``attachment_prompt_block``），所以这条通道不再需要为「带媒体」绕回
      Coder——判定只看用户文本，与网页端完全一致。
    - 通用车道返回空 / 无模型 / 抛异常时**回退到 Coder**，等价于改动前的行为，
      保证「消息仍能拿到回复」不回归（不会变成什么都不回）。
    """
    try:
        from api.routes.projects import (
            _project_root, _stop_from_chat, last_reply_was_clarify,
        )
        from kairos.intent import parse_for_entrance
        from kairos.skeleton.service import run_chat_reply
        from kairos.task_router import route_task
    except Exception:  # noqa: BLE001 - 路由只是优化，失败不致命
        logger.exception("weixin: 路由依赖不可用，保持 Coder 车道")
        _note_images_not_injected(images)
        return await project.coder.chat(text)

    root = _project_root(project)
    route_input = text if route_text is None else route_text
    # Parse the user's own words (not the attachment block): 「停下」 stops, an
    # ambiguous request is asked about once instead of guessed at, and a
    # conversational request no longer takes the Coder lane just because the
    # workspace is a repo.
    try:
        try:
            clarify_pending = last_reply_was_clarify(project.id)
        except Exception:  # noqa: BLE001 - history is context, never a dep
            clarify_pending = False
        intent = parse_for_entrance(route_input, project_root=root,
                                    last_reply_was_clarify=clarify_pending)
    except Exception:  # noqa: BLE001 - a parse failure keeps today's behaviour
        logger.exception("weixin: 意图解析失败，按原方式路由")
        intent = None
    if intent is not None and intent.is_stop:
        stopped = await _stop_from_chat(project.id, project, route_input)
        return str(stopped.get("reply") or "已停下。")
    try:
        decision = route_task(requirement=route_input, workspace=root,
                              intent=intent)
    except Exception:  # noqa: BLE001 - 判定失败即保持原行为
        logger.exception("weixin: 路由判定失败，保持 Coder 车道")
        _note_images_not_injected(images)
        return await project.coder.chat(text)

    if not decision.uses_skeleton:
        _note_images_not_injected(images)
        return await project.coder.chat(text)

    artifacts: list = []
    try:
        reply = await run_chat_reply(
            kind=decision.workspace_kind, root=str(root), message=text,
            bus=bus, source="weixin", intent=intent,
            artifacts_out=artifacts, images=images, project_id=project.id,
            last_reply_was_clarify=clarify_pending)
    except Exception:  # noqa: BLE001 - 通用车道出错不能丢掉这一轮
        logger.exception("weixin: 通用车道失败，回退 Coder")
        _note_images_not_injected(images)
        return await project.coder.chat(text)

    # 通用车道的产物 → 出站附件：把这一轮真实写出来的文件登记给通道（通道在
    # **回文字之前**按同一套安全门把它们发给用户）。**只登记**，围墙 / 忽略名单 /
    # 凭据闸 / 上限都在通道那一侧判（见 _note_artifacts_for_delivery）。
    # 在此之前，chat 车道的产物只进了 artifacts_out / 总线 metadata —— 没有任何
    # 「发出去」的步骤，于是模型会自己编一条「这条通道发不了文件」的绕法（把文件
    # 丢到桌面），用户什么也收不到。best-effort：登记失败绝不影响下面的回复。
    _note_artifacts_for_delivery(root, artifacts)

    if reply is None or not reply.strip():
        _note_images_not_injected(images)
        return await project.coder.chat(text)

    # 通用车道成功返回：把这条回复发到总线上（订阅者落库），这样在网页线程里
    # 才看得到它。**只在这里发**——Coder 车道（``project.coder.chat``）自己会发
    # ``agent.chat``（``kairos/agents/base.py``），通道层再发一次就是双气泡。
    # 与 ``api/routes/projects.py`` 的通用车道同形；发布失败只记日志（历史是
    # 锦上添花，绝不改变回复）。
    if bus is not None:
        try:
            from kairos.core.message_bus import Message as _BusMessage
            await bus.publish(_BusMessage(
                sender=f"{project.id}.skeleton", topic="agent.chat",
                content=reply, msg_type="text",
                metadata={"project_id": project.id, "route": "skeleton",
                          "source": "weixin", "artifacts": list(artifacts)},
            ))
        except Exception:  # noqa: BLE001 - 历史是锦上添花，失败只记日志
            logger.exception("weixin: 发布通用车道回复失败")
    return reply


async def _control_command(orchestrator, store: WeixinAccountStore,
                           account_id: str, chat_id: str, cmd: str,
                           args: List[str]) -> str:
    """微信里的 ``/approve`` · ``/deny`` · ``/stop``。

    **不另建一套**：``/approve`` / ``/deny`` 由审批桥调用
    ``ApprovalChannel.resolve``（与 Web 端 ``POST /api/approvals/{id}`` 同一个
    方法）；``/stop`` 走 ``orchestrator.stop_loop`` + ``stop_skeleton_run``
    （与 ``POST /{id}/stop`` 同一对调用）。桥没接线时 ``/stop`` 仍能停，
    ``/approve`` / ``/deny`` 回一条可读提示 —— 未决问题照旧按超时拒绝。
    """
    if _approval_bridge is not None:
        try:
            reply = await _approval_bridge.handle_command(account_id, chat_id,
                                                          cmd, args)
        except Exception as exc:  # noqa: BLE001
            logger.exception("weixin: 审批命令处理失败 %s", cmd)
            return f"处理失败：{type(exc).__name__}"
        if reply is not None:
            return reply
    if cmd == "stop":
        # 停止本身不依赖审批：桥不在也走同一条停止路径。
        try:
            project_id = await store.lookup(account_id, chat_id)
        except Exception:  # noqa: BLE001
            logger.exception("weixin: /stop 绑定查询失败")
            return "查询会话绑定失败，无法停止。"
        if not project_id:
            return "这个会话还没有绑定项目，没有可停止的任务。"
        _names, text = stop_project(orchestrator, project_id)
        return text
    return "审批通道未接线：这条命令暂时无效；需要人批的操作会按超时自动拒绝。"


def make_dispatch(orchestrator, store: WeixinAccountStore
                  ) -> Callable[..., Any]:
    """构造 channel 用的 dispatch 回调。

    与 ``api/routes/wecom.py:_dispatch`` 同构：普通文本走 agent，``/`` 开头
    的命令同上；每个「账号 + 聊天对象」映射到**独立的 Kairos 项目**（首次
    发消息时自动创建，绑定记录在 store）。

    入站媒体（图片/文件/视频）由 channel 以第 4 个参数 ``media`` 传来；这里
    下载到该项目的附件目录，再按 Web 会话同一套折进提示词。
    """

    async def dispatch(account_id: str, chat_id: str, text: str,
                       media: Optional[List[Any]] = None) -> str:
        cmd, args = parse_command(text)
        if cmd == "noop":
            return ""
        if cmd in APPROVAL_COMMANDS:
            # 审批 / 停止：接到**现有**的审批与停止机制上（见 _control_command）。
            return await _control_command(orchestrator, store, account_id,
                                          chat_id, cmd, args)
        if cmd == "help":
            return ("/status · /projects · /use <id> · /chat <text> · /help\n"
                    "/approve · /deny · /stop —— 回答需要审批的操作 / 停止当前运行\n"
                    "直接发消息即与当前项目的 agent 对话。")
        if cmd == "use":
            if not args:
                return "用法: /use <project_id>"
            await store.bind(account_id, chat_id, args[0])
            return f"已绑定当前会话 → {args[0]}"
        if cmd == "projects":
            try:
                projs = orchestrator.list_projects()
            except Exception as exc:  # noqa: BLE001
                return f"获取项目失败: {exc}"
            if not projs:
                return "还没有项目。"
            return "\n".join(f"• {p.id}  {p.name}" for p in projs[:20])
        if cmd == "status":
            project_id = await store.lookup(account_id, chat_id)
            return (f"当前项目: {project_id}" if project_id
                    else "尚未绑定项目，先 /use <id> 或直接发消息自动创建。")

        raw_text = " ".join(args) if cmd == "chat" else text
        prompt = raw_text
        images: List[Any] = []
        project = await _resolve_project(orchestrator, store, account_id, chat_id)
        coder = getattr(project, "coder", None) if project is not None else None
        if coder is None:
            return "当前会话还没有可用的 agent。"
        if media:
            # 入站图片/文件/视频：真下载到项目附件目录，按 Web 同一套折进提示词。
            # 图片另外拿回 ImageAttachment 列表（供上层作为图像 content part 交给
            # 支持视觉的模型）；视频 / 文件 / 语音只走「路径 + 附件块」，绝不把二
            # 进制塞进 prompt。
            folded = await _fold_inbound_media(project, prompt, media)
            if isinstance(folded, tuple):
                prompt, images = folded
            else:
                # 兼容：被注入 / 替换过的 fold 可能只返回提示词文本。
                prompt, images = folded, []

        # 把用户这条消息写进项目聊天历史（直写库、不上总线），与
        # ``api/routes/im.py`` 同形：这样在网页里打开这个项目能看到同一条线程。
        # 落库用折好附件块后的 ``prompt``（agent 实际看到的内容），与网页
        # ``projects.py`` 一致；metadata 带来源与定位。历史是锦上添花——任何
        # 失败只记日志，绝不改变下面的回复、也绝不影响出站发送。
        try:
            from kairos.core.message_bus import Message as _BusMessage
            _db = getattr(orchestrator, "_db", None)
            if _db is not None:
                _db.save_message(_BusMessage(
                    sender="user", receiver=f"{project.id}.coder",
                    topic="user.chat", content=prompt, msg_type="text",
                    metadata={"project_id": project.id, "source": "weixin",
                              "account_id": account_id, "chat_id": chat_id},
                ))
        except Exception:  # noqa: BLE001 - history is a nicety, not the job
            logger.exception("weixin: failed to persist inbound message")

        try:
            # Round 37 路由：编码/长任务走 Coder（原样），闲聊/问答走通用车道。
            # 纯文本与带媒体走**同一条**路由（通用车道现在能读附件，见
            # ``_answer_message``）。判定用用户原文 ``raw_text``，与 Web ``/chat``
            # 传 ``request.message`` 一致；附件块只进 ``prompt``，不进判定。
            #
            # 并发闸门（``kairos.im_gate``）：一个模型轮次 = 一份配额占用。同一
            # 账号的消息在这里**串行**，全进程的入站轮次有上限（默认 4）——否则
            # 每条消息一个任务、多 bot 同时打同一份配额，只会互相 429。命令
            # （/approve、/stop 等）在上面已经返回，**不**经过这道闸门：一个停在
            # 等审批的轮次绝不能把释放它的那一条堵死。
            # ``im_session`` 是本轮的姿态：外部会话不得继承操作员的
            # fullAccess，审批阶梯也不得回落到项目的 full-auto
            # （见 ``kairos.im_session``）。
            from kairos.im_session import im_session

            with im_session("weixin"):
                async with get_gate().inbound(account_id, lane="weixin",
                                              chat_id=chat_id):
                    reply = await _answer_message(
                        project, prompt, route_text=raw_text,
                        bus=getattr(orchestrator, "message_bus", None),
                        images=images)
        except LaneBusy as busy:
            # 该账号排队已满：明确告诉对方「没处理、请重发」，不静默丢弃。
            logger.warning("weixin: inbound refused (queue full) %s/%s depth=%d",
                           busy.account_id, chat_id, busy.depth)
            return BUSY_REPLY
        except Exception as exc:  # noqa: BLE001
            logger.exception("weixin: agent chat failed for %s/%s",
                             account_id, chat_id)
            return f"agent 出错: {type(exc).__name__}"
        return reply or ""

    return dispatch


def _coder_worktree_root(project) -> Optional[Path]:
    """项目在沙箱模式下 coder 的**写盘地**（git worktree）根；没有就返回 None。

    沙箱模式里 agent 的文件工具被围到 coder 工作树（``FileReadTool(allowed_root=
    coder_root)``，见 ``kairos/core/orchestrator.py:_create_agents``），所以新生成
    的文件会落在 ``project.runtime.coder_worktree.path`` 里，而**不在**项目根下。
    属性名照 ``kairos/worktree.py`` 的 ``Worktree`` dataclass（``.path``），取不到
    就当「没有工作树」，绝不猜测、也不抛。
    """
    runtime = getattr(project, "runtime", None)
    if runtime is None:
        return None
    worktree = getattr(runtime, "coder_worktree", None)
    if worktree is None:
        return None
    raw = getattr(worktree, "path", None)
    if raw is None:
        return None
    try:
        return Path(str(raw)).expanduser().resolve()
    except (OSError, ValueError):
        logger.debug("weixin: 解析 coder 工作树根失败（不发文件）", exc_info=True)
        return None


def make_workspace_resolver(orchestrator, store: WeixinAccountStore
                            ) -> Callable[[str, str], Any]:
    """构造 channel 用的「账号 + 聊天对象 → 围墙根列表」解析器（异步）。

    出站文件那条路要拿**围墙根**做判定（``resolve_sendable_files`` /
    ``select_sendable_paths`` 里调 ``kairos.tools.base.resolve_within_root``，与只读
    文件工具同一套）。返回**两个根**：项目根（``work_dir or workspace``）+ coder
    **工作树**根（沙箱模式下 agent 真正的写盘地）—— 文件落在**任一**根内都算合格
    候选。复用 ``_resolve_project`` 用的同一条绑定链：``store.lookup`` →
    ``orchestrator.get_project`` → ``_project_root`` / ``_coder_worktree_root``。
    **只读**——它不创建项目（没绑定就返回 ``[]``，于是不发文件）。任何异常都当
    「解析不出」处理（返回 ``[]``），绝不影响文本回复。
    """

    async def resolve_root(account_id: str, chat_id: str) -> List[str]:
        try:
            project_id = await store.lookup(account_id, chat_id)
        except Exception:  # noqa: BLE001 - 查绑定失败只是不发文件
            logger.debug("weixin: 查会话绑定失败（不发文件）", exc_info=True)
            return []
        if not project_id:
            return []
        project = orchestrator.get_project(project_id)
        if project is None:
            return []
        roots: List[str] = []
        try:
            roots.append(str(_project_root(project)))
        except Exception:  # noqa: BLE001
            logger.debug("weixin: 解析项目根失败（不发文件）", exc_info=True)
        worktree_root = _coder_worktree_root(project)
        if worktree_root is not None and str(worktree_root) not in roots:
            roots.append(str(worktree_root))
        return roots

    return resolve_root


async def _resolve_project(orchestrator, store: WeixinAccountStore,
                           account_id: str, chat_id: str):
    """找到（必要时创建）这个「账号 + 聊天对象」对应的项目。"""
    project_id = await store.lookup(account_id, chat_id)
    if project_id:
        project = orchestrator.get_project(project_id)
        if project is not None:
            # 已有项目也要每条消息重新标记 read_only_data：这道策略写在一个
            # 独立的 JSON sidecar 里，早期绑定的会话 / 曾被 API 显式关掉的
            # 项目都可能是「无记录 = 可写」。IM 会话永久只读，所以这里用
            # force=True 收紧（运营层显式关掉的口子对外部会话不适用）。
            from kairos import data_guard

            data_guard.mark_im_project(project.id, source="weixin")
            _mark_im_read_scope(project.id)
            _mark_im_approval(project)
            return project
    try:
        project = orchestrator.create_project(
            name=f"微信 · {account_id} · {chat_id}"[:60],
            description=f"微信 iLink 会话 (账号 {account_id} / 聊天对象 {chat_id})",
        )
    except Exception:  # noqa: BLE001
        logger.exception("weixin: create_project failed for %s/%s",
                         account_id, chat_id)
        return None
    if getattr(project, "id", None):
        await store.bind(account_id, chat_id, project.id)
        # A WeChat conversation is a bot answering whoever holds the phone, so
        # a project created for one starts in the read-only data档: it may read
        # a database and build documents from it, never write. Recorded here
        # because "created by the WeChat entrance" is a fact only this function
        # knows; it can be turned off per project through the API.
        from kairos import data_guard

        data_guard.mark_im_project(project.id, source="weixin")
        _mark_im_read_scope(project.id)
        _mark_im_approval(project)
    return project


def _mark_im_approval(project) -> None:
    """Record the strict IM approval default for this project (idempotent).

    The third member of the IM trio, next to ``data_guard.mark_im_project`` and
    ``read_scope.mark_im_project``. Applied per inbound message rather than only
    at creation: the project row has no column for the mode, so a restart would
    otherwise leave the bot on ``full-auto`` until someone noticed.
    """
    try:
        from kairos import approval_scope

        approval_scope.mark_im_project(project, source="weixin")
    except Exception:  # noqa: BLE001 - a default must not break the turn
        logger.warning("weixin: 记录审批默认值失败 (project=%s)",
                       getattr(project, "id", "?"), exc_info=True)


def _mark_im_read_scope(project_id: str) -> None:
    """Record the IM default read scope for this project (idempotent).

    The counterpart of ``data_guard.mark_im_project``: this conversation's bot
    may *read* outside its workspace (``kairos.read_scope``), while every write
    it attempts is still confined to the workspace. Called on **every** inbound
    message, not only at creation, because a conversation whose project was
    bound in the store before this default existed would otherwise never get it
    -- and its bot would keep being blind to the data directories its owner
    points it at, which is exactly the reported failure. A project with an
    explicit value on record (an operator's API choice) is left alone.
    """
    try:
        from kairos import read_scope

        read_scope.mark_im_project(project_id, source="weixin")
    except Exception:  # noqa: BLE001 - a default must not break the turn
        logger.warning("weixin: 记录读取范围默认值失败 (project=%s)", project_id,
                       exc_info=True)


# ---------------------------------------------------------------------------
# 登录
# ---------------------------------------------------------------------------

class LoginStartBody(BaseModel):
    bot_type: str = DEFAULT_BOT_TYPE


# Creating a login session hits the remote iLink service. Without a cap an
# unauthenticated caller could spin up sessions indefinitely.
_login_rate: Dict[str, List[float]] = {}
_LOGIN_RATE_MAX = 5
_LOGIN_RATE_WINDOW_S = 60.0


def _rate_limit_login(request: Request) -> None:
    peer = request.client.host if request.client else "unknown"
    now = time.monotonic()
    hits = [t for t in _login_rate.get(peer, [])
            if now - t < _LOGIN_RATE_WINDOW_S]
    if len(hits) >= _LOGIN_RATE_MAX:
        raise HTTPException(429, "too many login attempts; retry later")
    hits.append(now)
    _login_rate[peer] = hits


@router.post("/login/start")
async def login_start(request: Request,
                      body: Optional[LoginStartBody] = None):
    """取一张登录二维码，返回二维码 id + 图片内容（前端渲染 QR）。"""
    _rate_limit_login(request)
    require_confirmed_write(request)
    bot_type = (body.bot_type if body else DEFAULT_BOT_TYPE) or DEFAULT_BOT_TYPE
    _purge_sessions()
    client = _make_login_client()
    session = WeixinLoginSession(client, bot_type=bot_type)
    try:
        await session.start()
    except ILinkError as exc:
        raise HTTPException(status_code=502,
                            detail=f"取二维码失败: {exc}") from exc
    if not session.qrcode:
        raise HTTPException(status_code=502, detail="服务器未返回二维码")
    _sessions[session.qrcode] = session
    state = session.public_state()
    return {"qrcode": state["qrcode"], "qrcode_url": state["qrcode_url"],
            "status": state["status"], "bot_type": bot_type}


@router.get("/login/status")
async def login_status(qrcode: str = Query(...),
                       verify_code: str = Query(default="")):
    """轮询扫码状态；``confirmed`` 时落库并启动该账号的后台轮询。

    **响应里没有 token** —— 只有 ``public_state()`` 的公开字段。
    """
    session = _sessions.get(qrcode)
    if session is None:
        raise HTTPException(status_code=404, detail="未知或已结束的登录会话")
    if verify_code.strip():
        code = verify_code.strip()
        # A verification code is a short opaque token, not free-form input.
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", code):
            raise HTTPException(400, "invalid verify_code")
        session.set_verify_code(code)
    try:
        await session.poll()
    except ILinkError as exc:
        raise HTTPException(status_code=502,
                            detail=f"轮询失败: {exc}") from exc

    state = session.public_state()

    if session.connected and _store is not None:
        # token 落库（脱敏视图之外），启动后台长轮询，然后结束这个登录会话。
        await _store.upsert_account(
            session.account_id or "",
            token=session.token,
            user_id=session.user_id or "",
            base_url=session.base_url_resolved or "",
            status="online",
        )
        if _channel is not None and session.account_id:
            try:
                await _channel.start_account(session.account_id)
            except ILinkError:
                logger.exception("weixin: 启动账号轮询失败 %s", session.account_id)
        _sessions.pop(qrcode, None)
        state = dict(state)
        state["status"] = "confirmed"

    return state


@router.get("/login/qr.png")
async def login_qr_png(qrcode: str = Query(default="")):
    """登录二维码的可扫 PNG（前端直接 ``<img>``，不需要前端 QR 库）。

    - 带 ``qrcode``：用该登录会话的二维码出图（同 id 命中缓存，不重复渲染）。
    - 省略 ``qrcode``：内部先取一张新码，一次请求就拿到图和
      ``X-Weixin-Qrcode`` 响应头（前端拿这个 id 去轮询 ``login/status``）。

    **响应里没有 token** —— 编码的内容是 ``qrcode_url``（``liteapp.weixin.qq.com``
    链接），图片里也没有任何密钥。
    """
    session = await _session_for_qr(qrcode)
    if not session.qrcode or not session.qrcode_url:
        raise HTTPException(status_code=502, detail="服务器未返回二维码内容")
    try:
        png = _qr_png_cached(session.qrcode, session.qrcode_url)
    except ImportError as exc:  # segno 未安装
        raise HTTPException(status_code=503,
                            detail="服务端缺少二维码依赖 segno") from exc
    return Response(
        content=png,
        media_type="image/png",
        headers={
            "Cache-Control": "no-store",
            "X-Weixin-Qrcode": session.qrcode,
            "X-Weixin-Status": session.status,
            # 允许前端（同源/跨源调试）读这两个头。
            "Access-Control-Expose-Headers": "X-Weixin-Qrcode, X-Weixin-Status",
        },
    )


# ---------------------------------------------------------------------------
# 账号
# ---------------------------------------------------------------------------

@router.get("/accounts")
async def list_accounts():
    """列出账号（脱敏：无 token），并标注轮询是否在跑。"""
    store = _check()
    running = set(_channel.running_accounts()) if _channel else set()
    accounts = await store.list_accounts()
    out: List[Dict[str, Any]] = []
    for acct in accounts:
        view = acct.to_dict()
        view["running"] = acct.account_id in running
        out.append(view)
    return {"accounts": out}


@router.delete("/accounts/{account_id}")
async def delete_account(account_id: str, request: Request):
    require_confirmed_write(request)
    store = _check()
    if _channel is not None:
        try:
            await _channel.stop_account(account_id)
        except Exception:  # noqa: BLE001 - 停不掉也要把数据删了
            logger.exception("weixin: 停止账号失败 %s", account_id)
    await store.delete_account(account_id)
    return {"ok": True}


class SendBody(BaseModel):
    to: str = ""
    text: str


@router.post("/accounts/{account_id}/send")
async def send_test_message(account_id: str, body: SendBody,
                            request: Request):
    """用某个账号给一个聊天对象主动发文本（测试用）。"""
    require_confirmed_write(request)
    _check()
    if not body.to.strip():
        raise HTTPException(status_code=400, detail="缺少收件人 to")
    # ``_check()`` already 503s when the channel is missing, but it returns the
    # store, so mypy cannot narrow the global for us.
    channel = _channel
    if channel is None:
        raise HTTPException(status_code=503, detail="weixin not initialized")
    try:
        result = await channel.send_text(account_id, body.to.strip(), body.text)
    except ILinkError as exc:
        raise HTTPException(status_code=502, detail=f"发送失败: {exc}") from exc
    return {"ok": True, "message_id": (result or {}).get("message_id")}


# ---------------------------------------------------------------------------
# 绑定（账号 + 聊天对象 → 项目）
# ---------------------------------------------------------------------------

@router.get("/bindings")
async def list_bindings(account_id: str = Query(default="")):
    store = _check()
    return {"bindings": await store.list_bindings(account_id or None)}
