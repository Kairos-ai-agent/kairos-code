"""企业微信「自建应用」HTTP 接口 (R38.6 §35).

路由一览::

    GET    /api/wecom/config                 读取（脱敏）配置
    PUT    /api/wecom/config                 写入 5 个凭据 + 启用开关
    GET    /api/wecom/verify                 企业微信 URL 验证（回明文 echostr）
    POST   /api/wecom/webhook                接收成员消息 → 交给 agent → 加密回包
    POST   /api/wecom/test                   主动给某成员发测试消息
    GET    /api/wecom/bindings               列出 成员 → 项目 绑定
    DELETE /api/wecom/bindings/{chat_id}     删除一条绑定

这是 ``api/routes/feishu.py`` 的对应物，但按企业微信自建应用的规则来：
回调是 XML（不是 JSON）、URL 验证要 AES 解密 ``echostr`` 再原样返回、
回复要用 ``<xml><Encrypt>…</Encrypt></xml>`` 加密结构。

配置存进 ``kairos.settings_store``（落在 data/settings.json），所以 5 个
凭据不硬编码；``corp_secret`` / ``token`` / ``encoding_aes_key`` 绝不
通过本路由回显，也不写日志。
"""
from __future__ import annotations

import logging
import os
import time
import xml.etree.ElementTree as ET
from collections import OrderedDict
from typing import Any, Dict, Optional

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel

from api.deps import get_orchestrator
from kairos.im_gate import BUSY_REPLY, LaneBusy, get_gate
from kairos.wecom import (
    WeComBindingStore,
    WeComBot,
    WeComConfig,
    WeComError,
    WeComEventForwarder,
    WeComSignatureError,
    parse_command,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/wecom", tags=["wecom"])

#: Opt back into the passive (synchronous) reply. Kept as an escape hatch for a
#: deployment that cannot reach ``qyapi.weixin.qq.com`` outbound but can receive
#: callbacks -- the async path needs the send API, the sync path does not.
SYNC_REPLY_ENV = "KAIROS_WECOM_SYNC_REPLY"

#: How many MsgIds to remember for retry suppression. 企业微信 retries a
#: callback it did not get a response for within ~5s, up to 3 times; the window
#: is seconds, not minutes, so a small ring is enough.
_SEEN_MSG_IDS: "OrderedDict[str, float]" = OrderedDict()
_SEEN_LIMIT = 512
_SEEN_TTL = 600.0

# Module-level state, wired by api/app.py (same shape as the Feishu route).
# The orchestrator is resolved per request via Depends(get_orchestrator) so
# tests that monkeypatch the singleton see it.
_bot: Optional[WeComBot] = None
_bindings: Optional[WeComBindingStore] = None
_forwarder: Optional[WeComEventForwarder] = None


def set_dependencies(bot: Optional[WeComBot],
                     bindings: Optional[WeComBindingStore] = None,
                     forwarder: Optional[WeComEventForwarder] = None) -> None:
    """由 api/app.py 的 lifespan 调用，注入运行期依赖。"""
    global _bot, _bindings, _forwarder
    if bot is not None:
        _bot = bot
    if bindings is not None:
        _bindings = bindings
    if forwarder is not None:
        _forwarder = forwarder


def reset_dependencies() -> None:
    """测试用：清空注入的依赖，回到「未初始化」状态。"""
    global _bot, _bindings, _forwarder
    _bot = None
    _bindings = None
    _forwarder = None


def _config_from_settings() -> WeComConfig:
    """从 settings_store 读取企业微信配置（不缓存，保证改动即时生效）。"""
    from kairos.settings_store import get_store
    w = get_store().get().wecom
    return WeComConfig(
        corp_id=w.corp_id, corp_secret=w.corp_secret,
        agent_id=w.agent_id, token=w.token,
        encoding_aes_key=w.encoding_aes_key, enabled=w.enabled,
    )


def _get_bot() -> WeComBot:
    """返回当前 bot。若未注入则用 settings_store 里的配置构造一个。"""
    global _bot
    if _bot is None:
        _bot = WeComBot(_config_from_settings())
    return _bot


def _check_bindings() -> WeComBindingStore:
    if _bindings is None:
        raise HTTPException(status_code=503,
                            detail="wecom bindings not initialized")
    return _bindings


# ---------------------------------------------------------------------------
# 配置
# ---------------------------------------------------------------------------

class WeComConfigBody(BaseModel):
    corp_id: str = ""
    corp_secret: str = ""
    agent_id: str = ""
    token: str = ""
    encoding_aes_key: str = ""
    enabled: bool = False


@router.get("/config")
async def get_config():
    """回显配置，但绝不包含任何密钥明文。"""
    return _get_bot().config.public_view()


@router.put("/config")
async def put_config(body: WeComConfigBody):
    """保存配置。

    敏感值（corp_secret / token / encoding_aes_key）与普通值都遵循
    「留空即保持原值」，这样前端回显脱敏内容后再提交不会把密钥清空。
    """
    from kairos.settings_store import get_store
    patch: Dict[str, Any] = {}
    if body.corp_id.strip():
        patch["corp_id"] = body.corp_id.strip()
    if body.agent_id.strip():
        patch["agent_id"] = body.agent_id.strip()
    if body.corp_secret.strip():
        patch["corp_secret"] = body.corp_secret.strip()
    if body.token.strip():
        patch["token"] = body.token.strip()
    if body.encoding_aes_key.strip():
        patch["encoding_aes_key"] = body.encoding_aes_key.strip()
    patch["enabled"] = bool(body.enabled)
    get_store().update({"wecom": patch})
    # 重建 bot，让新配置立即生效。
    global _bot
    _bot = WeComBot(_config_from_settings())
    return {"ok": True, "config": _bot.config.public_view()}


@router.post("/test")
async def test_message(body: Dict[str, Any]):
    """主动给一个成员发测试消息（body: {"userid": "...", "text": "..."}）"""
    bot = _get_bot()
    userid = (body.get("userid") or body.get("touser") or "").strip()
    text = body.get("text", "👋 Kairos 测试消息")
    return await bot.send_text(userid, text)


# ---------------------------------------------------------------------------
# 绑定（成员 UserID → 项目）
# ---------------------------------------------------------------------------

@router.get("/bindings")
async def list_bindings():
    return {"bindings": await _check_bindings().list_all()}


@router.delete("/bindings/{chat_id}")
async def delete_binding(chat_id: str):
    await _check_bindings().unbind(chat_id)
    return {"ok": True}


# ---------------------------------------------------------------------------
# 回调：URL 验证 + 消息接收
# ---------------------------------------------------------------------------

def _extract_encrypt(xml_text: str) -> str:
    """从回调 body 的 XML 里取出 ``Encrypt`` 字段。"""
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return ""
    node = root.find("Encrypt")
    return (node.text or "").strip() if node is not None else ""


@router.get("/verify")
async def verify_url(
    msg_signature: str = Query(default="", alias="msg_signature"),
    timestamp: str = Query(default="", alias="timestamp"),
    nonce: str = Query(default="", alias="nonce"),
    echostr: str = Query(default="", alias="echostr"),
):
    """企业微信保存回调地址时的 URL 验证。

    验签通过后 AES 解密 ``echostr``，把明文**原样**返回（纯文本，
    不能是 JSON —— 企业微信只认正文）。
    """
    bot = _get_bot()
    if not bot.config.configured():
        raise HTTPException(status_code=503, detail="wecom not configured")
    try:
        plain = bot.verify_url(msg_signature, timestamp, nonce, echostr)
    except WeComSignatureError as exc:
        raise HTTPException(status_code=401, detail="bad signature") from exc
    except WeComError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return Response(content=plain, media_type="text/plain")


def _sync_reply_enabled() -> bool:
    """Whether to answer inside the callback (the pre-async behaviour).

    Default **off**: 企业微信 gives a callback about 5 seconds, and an agent
    turn routinely takes longer, so a synchronous answer is not "slower" — it is
    a guaranteed timeout, followed by a retry that runs the same turn again.
    """
    return (os.environ.get(SYNC_REPLY_ENV, "").strip().lower()
            in ("1", "true", "yes", "on"))


def _already_seen(msg_id: str) -> bool:
    """``True`` when this MsgId was handled recently (a 企业微信 retry).

    Recorded *before* the turn starts, so two retries racing each other cannot
    both get through. Bounded by both count and age: a long-running process must
    not grow this dict forever.
    """
    mid = (msg_id or "").strip()
    if not mid:
        return False
    now = time.time()
    while _SEEN_MSG_IDS:
        oldest_id, oldest_at = next(iter(_SEEN_MSG_IDS.items()))
        if len(_SEEN_MSG_IDS) <= _SEEN_LIMIT and now - oldest_at < _SEEN_TTL:
            break
        _SEEN_MSG_IDS.popitem(last=False)
    if mid in _SEEN_MSG_IDS:
        return True
    _SEEN_MSG_IDS[mid] = now
    return False


def _reset_seen() -> None:
    """Test helper: forget every remembered MsgId."""
    _SEEN_MSG_IDS.clear()


@router.post("/webhook")
async def webhook(
    request: Request,
    background: BackgroundTasks,
    orchestrator=Depends(get_orchestrator),
    msg_signature: str = Query(default="", alias="msg_signature"),
    timestamp: str = Query(default="", alias="timestamp"),
    nonce: str = Query(default="", alias="nonce"),
):
    """接收企业微信推送的成员消息。

    流程：验签 → AES 解密 → 解析明文 XML → **立即确认** → 后台跑 agent →
    通过 ``WeComBot.send_text`` 主动推送结果。

    为什么不再在回调里同步回包：企业微信要求回调在 **5 秒**内响应，超时会
    重投（最多 3 次）。一次 agent 轮次几乎必然超过 5 秒，于是"同步等待"不是
    慢，而是必然超时 + 重复执行。这里改成先 ACK（空正文，企业微信视为"无被动
    回复"，不会报错也不会重试），再用主动消息把答案送到会话里；同时用
    ``MsgId`` 做重投抑制，即使真的收到重投也不会跑第二遍。

    ``KAIROS_WECOM_SYNC_REPLY=1`` 可切回原来的被动回包（给无法出网调用发送
    接口的部署留一条路）。
    """
    bot = _get_bot()
    if not bot.config.configured():
        raise HTTPException(status_code=503, detail="wecom not configured")
    raw = await request.body()
    encrypt = _extract_encrypt(raw.decode("utf-8", errors="replace"))
    if not encrypt:
        # 没有 Encrypt 字段：不是一条可处理的消息，直接静默确认。
        return Response(content="", media_type="text/plain")
    try:
        msg = bot.parse_incoming(encrypt, msg_signature, timestamp, nonce)
    except WeComSignatureError as exc:
        raise HTTPException(status_code=401, detail="bad signature") from exc
    except WeComError as exc:
        raise HTTPException(status_code=400,
                            detail=f"bad payload: {exc}") from exc

    from_user = (msg.get("from_user") or "").strip()
    to_user = (msg.get("to_user") or "").strip()
    text = (msg.get("content") or "").strip()
    # 目前只处理文本消息；其它类型（图片/事件等）静默确认。
    if msg.get("msg_type") != "text" or not text or not from_user:
        return Response(content="", media_type="text/plain")

    if _sync_reply_enabled():
        reply = await _dispatch(from_user, text, orchestrator)
        if not reply:
            return Response(content="", media_type="text/plain")
        xml = bot.build_encrypted_reply(reply, to_user=from_user,
                                        from_user=to_user)
        return Response(content=xml, media_type="application/xml")

    msg_id = (msg.get("msg_id") or "").strip()
    if _already_seen(msg_id):
        logger.info("wecom: duplicate delivery ignored msg_id=%s chat=%s",
                    msg_id, from_user)
        return Response(content="", media_type="text/plain")

    # ACK now. ``background`` runs after the response is on the wire, so 企业微信
    # has already been answered when the agent starts thinking.
    background.add_task(_answer_and_push, bot, from_user, text, orchestrator,
                        msg_id)
    return Response(content="", media_type="text/plain")


async def _answer_and_push(bot: WeComBot, chat_id: str, text: str,
                           orchestrator: Any, msg_id: str = "") -> None:
    """Run one turn in the background and push its answer to the conversation.

    Every failure is logged, never raised: this runs after the response, so a
    traceback would only reach the server log anyway. A turn that produced no
    text sends nothing (a silent turn is better than an empty bubble).
    """
    try:
        reply = await _dispatch(chat_id, text, orchestrator)
    except Exception:  # noqa: BLE001 - a background task must not explode
        logger.exception("wecom: background turn failed chat=%s msg_id=%s",
                         chat_id, msg_id)
        return
    if not reply or not reply.strip():
        return
    try:
        out = await bot.send_text(chat_id, reply)
        if isinstance(out, dict) and out.get("ok") is False:
            logger.warning("wecom: push failed chat=%s msg_id=%s result=%s",
                           chat_id, msg_id, out)
    except Exception:  # noqa: BLE001 - see the docstring
        logger.exception("wecom: could not push the answer chat=%s msg_id=%s",
                         chat_id, msg_id)


async def _dispatch(chat_id: str, text: str, orchestrator) -> str:
    """把一条消息分发到命令或 agent，返回要发回的文本。"""
    cmd, args = parse_command(text)
    if cmd == "noop":
        return ""
    if cmd == "help":
        return ("/status · /projects · /use <id> · /chat <text> · /help\n"
                "直接发消息即与当前项目的 agent 对话。")
    bindings = _bindings
    if cmd == "use":
        if not args:
            return "用法: /use <project_id>"
        if bindings is None:
            return "绑定存储未初始化"
        await bindings.bind(chat_id, args[0])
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
        project_id = await bindings.lookup(chat_id) if bindings else None
        return (f"当前项目: {project_id}" if project_id
                else "尚未绑定项目，先 /use <id> 或直接发消息自动创建。")

    # 默认：普通文本 / /chat 都走 agent。与 Web ``/chat``、IM、微信入口同一条
    # 路由：先判定车道（编码/长任务 → Coder，闲聊 → 通用车道），详见
    # ``_answer_message``。
    prompt = " ".join(args) if cmd == "chat" else text
    project = await _resolve_project(chat_id, orchestrator)
    # Both checks in one place: ``project`` is Optional and the branch below
    # dereferences it, so it has to be narrowed here, not via ``coder``.
    if project is None or getattr(project, "coder", None) is None:
        return "当前会话还没有可用的 agent。"

    # 把用户这条消息写进项目聊天历史（直写库、不上总线），与 Web ``/chat``、
    # IM、微信入口一致：这样在网页里打开这个项目能看到同一条线程。历史是
    # 锦上添花——任何失败只记日志，绝不改变回复、也不影响 webhook 的回包。
    try:
        from kairos.core.message_bus import Message as _BusMessage
        _db = getattr(orchestrator, "_db", None)
        if _db is not None:
            _db.save_message(_BusMessage(
                sender="user", receiver=f"{project.id}.coder",
                topic="user.chat", content=prompt, msg_type="text",
                metadata={"project_id": project.id, "source": "wecom",
                          "chat_id": chat_id},
            ))
    except Exception:  # noqa: BLE001 - history is a nicety, not the job
        logger.exception("wecom: failed to persist inbound message")

    try:
        # 并发闸门（见 ``kairos.im_gate``）：同一账号一条模型轮次在跑，全进程入站
        # 轮次有上限（默认 4）。企业微信只配一个 bot，所以「账号」就是 corp id；
        # 命令（/help、/use 等）在上面已经返回，不经过这道闸门。
        #
        # ``im_session`` 是本轮的姿态：外部会话不得继承操作员的 fullAccess，审批
        # 阶梯也不得回落到项目的 full-auto（见 ``kairos.im_session``）。
        from kairos.im_session import im_session

        with im_session("wecom"):
            async with get_gate().inbound(_wecom_account_key(), lane="wecom",
                                          chat_id=chat_id):
                reply = await _answer_message(
                    project, prompt,
                    bus=getattr(orchestrator, "message_bus", None))
    except LaneBusy as busy:
        logger.warning("wecom: inbound refused (queue full) chat=%s depth=%d",
                       chat_id, busy.depth)
        return BUSY_REPLY
    except Exception as exc:  # noqa: BLE001
        logger.exception("wecom: agent chat failed for %s", chat_id)
        return f"agent 出错: {type(exc).__name__}"
    return reply or ""


def _wecom_account_key() -> str:
    """The serial-queue key for this WeCom installation.

    One bot per deployment, so the corp id (when configured) is the account and
    every member conversation queues behind it; ``"wecom"`` is the fallback for
    a deployment whose config has no corp id yet.  Never raises: a config read
    failure must not turn into "the bot stopped answering".
    """
    try:
        bot = _get_bot()
        corp = getattr(getattr(bot, "config", None), "corp_id", "") or ""
        return str(corp).strip() or "wecom"
    except Exception:  # noqa: BLE001 - see the docstring
        logger.warning("wecom: could not read the corp id for the inbound gate; "
                       "using the 'wecom' queue", exc_info=True)
        return "wecom"


async def _answer_message(project, text: str,
                          bus: Optional[Any] = None) -> str:
    """按 Web ``/chat`` 同一条路由决定车道：编码/长任务走 Coder，闲聊走通用车道。

    与 ``api/routes/im.py:_answer_inbound``、``api/routes/weixin.py:_answer_message``
    同构——Round 37 的路由覆盖到企业微信入口，不再让每条成员消息都直连 Coder。

    - 复用 ``kairos.task_router.route_task``（``requirement`` = 用户原文，
      ``workspace`` = 项目根），判定输入与 ``api/routes/projects.py:chat`` 一致。
    - 通用车道返回空 / 无模型 / 抛异常时**回退到 Coder**，等价于改动前的行为，
      保证「纯文本消息仍能拿到回复」不回归（不会变成什么都不回）。
    - 企业微信这条入口目前只处理文本消息（``webhook`` 对非 text 静默确认），
      所以不像微信那样需要一条「带媒体直接走 Coder」的旁路。
    """
    try:
        from api.routes.projects import _project_root, last_reply_was_clarify
        from kairos.intent import parse_for_entrance
        from kairos.skeleton.service import run_chat_reply
        from kairos.task_router import route_task
    except Exception:  # noqa: BLE001 - 路由只是优化，失败不致命
        logger.exception("wecom: 路由依赖不可用，保持 Coder 车道")
        return await project.coder.chat(text)

    root = _project_root(project)
    try:
        try:
            clarify_pending = last_reply_was_clarify(project.id)
        except Exception:  # noqa: BLE001 - history is context, never a dep
            clarify_pending = False
        intent = parse_for_entrance(text, project_root=root,
                                    last_reply_was_clarify=clarify_pending)
    except Exception:  # noqa: BLE001 - a parse failure keeps today's behaviour
        logger.exception("wecom: intent parse failed; routing without it")
        intent = None
    try:
        decision = route_task(requirement=text, workspace=root, intent=intent)
    except Exception:  # noqa: BLE001 - 判定失败即保持原行为
        logger.exception("wecom: 路由判定失败，保持 Coder 车道")
        return await project.coder.chat(text)

    if not decision.uses_skeleton:
        return await project.coder.chat(text)

    artifacts: list = []
    try:
        reply = await run_chat_reply(
            kind=decision.workspace_kind, root=str(root), message=text,
            intent=intent,
            artifacts_out=artifacts, project_id=project.id,
            last_reply_was_clarify=clarify_pending)
    except Exception:  # noqa: BLE001 - 通用车道出错不能丢掉这一轮
        logger.exception("wecom: 通用车道失败，回退 Coder")
        return await project.coder.chat(text)

    if reply is None or not reply.strip():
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
                          "source": "wecom", "artifacts": list(artifacts)},
            ))
        except Exception:  # noqa: BLE001 - 历史是锦上添花，失败只记日志
            logger.exception("wecom: 发布通用车道回复失败")
    return reply


async def _resolve_project(chat_id: str, orchestrator) -> Optional[Any]:
    """找到（必要时创建）这个成员对应的项目。"""
    project_id = await _bindings.lookup(chat_id) if _bindings else None
    if project_id:
        project = orchestrator.get_project(project_id)
        if project is not None:
            # 外部会话永久数据只读：已有项目也要收紧（sidecar 可能无记录）。
            from kairos import data_guard

            data_guard.mark_im_project(project.id, source="wecom")
            _mark_im_read_scope(project.id)
            _mark_im_approval(project)
            return project
    try:
        project = orchestrator.create_project(
            name=f"企业微信 · {chat_id}"[:60],
            description=f"企业微信自建应用会话 (UserID {chat_id})",
        )
    except Exception:  # noqa: BLE001
        logger.exception("wecom: create_project failed for %s", chat_id)
        return None
    if _bindings is not None and getattr(project, "id", None):
        await _bindings.bind(chat_id, project.id)
        # Same default as the WeChat entrance: an enterprise-WeChat
        # conversation is a bot talking to the outside, so its project starts
        # in the read-only data档 (read the data, never write it).
        from kairos import data_guard

        data_guard.mark_im_project(project.id, source="wecom")
        _mark_im_read_scope(project.id)
        _mark_im_approval(project)
    return project


def _mark_im_approval(project: Any) -> None:
    """Record the strict IM approval default for this project (idempotent).

    The third member of the IM trio, next to ``data_guard.mark_im_project`` and
    ``read_scope.mark_im_project``: the bot may read the owner's data, must not
    write outside its workspace, and must not run on ``full-auto``. Applied per
    inbound message, because the project row has no column for the mode and a
    restart would otherwise leave the bot looser than the default.
    """
    try:
        from kairos import approval_scope

        approval_scope.mark_im_project(project, source="wecom")
    except Exception:  # noqa: BLE001 - a default must not break the turn
        logger.warning("wecom: 记录审批默认值失败 (project=%s)",
                       getattr(project, "id", "?"), exc_info=True)


def _mark_im_read_scope(project_id: str) -> None:
    """Record the IM default read scope (may read outside, may not write out).

    Per inbound message, not only at creation, so a member whose project was
    bound before this default existed still gets it; an explicit operator value
    on record is respected (see ``kairos.read_scope.mark_im_project``).
    """
    try:
        from kairos import read_scope

        read_scope.mark_im_project(project_id, source="wecom")
    except Exception:  # noqa: BLE001 - a default must not break the turn
        logger.warning("wecom: 记录读取范围默认值失败 (project=%s)", project_id,
                       exc_info=True)
