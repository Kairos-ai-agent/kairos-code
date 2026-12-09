"""Feishu (Lark) HTTP API (R38.6 §33).

Routes:
  POST  /api/feishu/webhook            Feishu event subscription webhook
  GET   /api/feishu/config             Read current config
  PUT   /api/feishu/config             Update config
  POST  /api/feishu/test               Send a test message
  GET   /api/feishu/bindings           List chat→project bindings
  DELETE /api/feishu/bindings/{chat_id} Remove a binding
  GET   /api/feishu/topics             Default forwarded event topics
"""
from __future__ import annotations

import asyncio
import json
import logging
from typing import Any, Dict, Optional, Tuple

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel

from api.auth import redact_sensitive_text, require_admin
from kairos.feishu import (DEFAULT_FORWARD_TOPICS, FeishuBindingStore,
                            FeishuBot, FeishuConfig, FeishuEventForwarder,
                            parse_command, verify_feishu_signature)

logger = logging.getLogger(__name__)

# The webhook is deliberately NOT given this dependency: it authenticates via
# its own signature (and is exempted from the shared token in api/auth.py).
# Every other route here is a management surface.
_ADMIN = [Depends(require_admin)]

#: Same whole-turn ceiling as api/routes/projects.py::_run_chat_turn. Both IM
# 入口共用，避免外部消息绕过 300s 上限（设计审查 2.2 节）。
_IM_TURN_TIMEOUT_S = 300

router = APIRouter(prefix="/api/feishu", tags=["feishu"])

# Module-level state, wired by api/app.py
_bot: Optional[FeishuBot] = None
_store: Optional[FeishuBindingStore] = None
_forwarder: Optional[FeishuEventForwarder] = None
_orchestrator = None  # for /use and /chat commands


def set_dependencies(bot: FeishuBot, store: FeishuBindingStore,
                      forwarder: FeishuEventForwarder,
                      orchestrator) -> None:
    global _bot, _store, _forwarder, _orchestrator
    _bot = bot
    _store = store
    _forwarder = forwarder
    _orchestrator = orchestrator


# Fire-and-forget chat turns. asyncio only keeps a weak reference to a running
# task, so without this set a long turn can be garbage-collected mid-flight.
_bg_tasks: set = set()


def _spawn(coro) -> None:
    """Run ``coro`` in the background, keeping a strong reference to it."""
    task = asyncio.create_task(coro)
    _bg_tasks.add(task)
    task.add_done_callback(_bg_tasks.discard)


async def _push_to_feishu(text: str) -> None:
    """Best-effort push of one message; never raises into the caller."""
    if _bot is None:
        logger.info("feishu push skipped (bot not wired): %s", text[:120])
        return
    try:
        await _bot.send(text)
    except Exception:  # noqa: BLE001 - a failed push must not kill the turn
        logger.exception("feishu push failed")


def _check() -> Tuple[FeishuBot, FeishuBindingStore]:
    """Return the wired bot/store, or 503 when feishu was never wired.

    Returning the pair (instead of just raising) is what lets the routes below
    use non-Optional locals — mypy cannot narrow module globals through a
    bare ``_check()`` call, and every one of them used to trip over that.
    """
    if _bot is None or _store is None:
        raise HTTPException(status_code=503, detail="feishu not initialized")
    return _bot, _store


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

class FeishuConfigBody(BaseModel):
    webhook_url: str = ""
    signing_secret: str = ""
    default_chat_id: str = ""
    enabled: bool = False


@router.get("/config", dependencies=_ADMIN)
async def get_config():
    """Redacted config view: the webhook URL embeds a bot token and the
    signing secret can forge arbitrary inbound events — neither is ever
    returned. Only their presence is reported."""
    _, store = _check()
    cfg = await store.get_config()
    return {
        "webhook_url": "••••••" if cfg.webhook_url else "",
        "has_webhook_url": bool(cfg.webhook_url),
        "signing_secret": "••••••" if cfg.signing_secret else "",
        "has_signing_secret": bool(cfg.signing_secret),
        "default_chat_id": cfg.default_chat_id,
        "enabled": bool(cfg.enabled),
    }


def _is_mask(value: str) -> bool:
    return not value or set(value.strip()) <= {"•", "*", ".", "…"}


@router.put("/config", dependencies=_ADMIN)
async def put_config(body: FeishuConfigBody):
    _, store = _check()
    old = await store.get_config()
    # The drawer POSTs the masked placeholder back; never overwrite the real
    # credential with it (the same trap settings_store._strip_masked_keys
    # guards against).
    webhook_url = body.webhook_url.strip()
    signing_secret = body.signing_secret.strip()
    if _is_mask(webhook_url):
        webhook_url = old.webhook_url
    if _is_mask(signing_secret):
        signing_secret = old.signing_secret
    cfg = FeishuConfig(
        webhook_url=webhook_url,
        signing_secret=signing_secret,
        default_chat_id=body.default_chat_id.strip(),
        enabled=body.enabled,
    )
    await store.save_config(cfg)
    # Re-build the bot so subsequent sends use the new config
    global _bot
    _bot = FeishuBot(cfg)
    return {"ok": True}


@router.get("/topics", dependencies=_ADMIN)
async def list_topics():
    return {"topics": sorted(DEFAULT_FORWARD_TOPICS)}


@router.post("/test", dependencies=_ADMIN)
async def test_message(body: Dict[str, Any]):
    bot, _ = _check()
    text = body.get("text", "👋 Kairos test message")
    chat_id = body.get("chat_id") or None
    return await bot.send(text, chat_id=chat_id)


# ---------------------------------------------------------------------------
# Bindings (chat → project)
# ---------------------------------------------------------------------------

@router.get("/bindings", dependencies=_ADMIN)
async def list_bindings():
    _, store = _check()
    return {"bindings": await store.list_all()}


@router.delete("/bindings/{chat_id}", dependencies=_ADMIN)
async def delete_binding(chat_id: str):
    _, store = _check()
    # No delete method on store; we add it implicitly by binding
    # with empty project_id, which we then filter on lookup.
    # Cleaner: implement explicit remove here.
    import aiosqlite
    async with aiosqlite.connect(store.db_path) as db:
        await db.execute(
            "DELETE FROM feishu_bindings WHERE chat_id = ?",
            (chat_id,),
        )
        await db.commit()
    return {"ok": True}


# ---------------------------------------------------------------------------
# Webhook — Feishu event subscription
# ---------------------------------------------------------------------------

@router.post("/webhook")
async def webhook(request: Request):
    """Feishu event-subscription webhook.

    Handles two cases:
      1. URL verification: Feishu posts a ``url_verification``
         event and expects us to echo the ``challenge`` field
         back so it knows the URL is reachable.
      2. Real events (im.message.receive_v1): parse the message
         text as a command, run it, and (optionally) reply via
         the same webhook.

    Every request must carry a valid, fresh signature over timestamp +
    nonce + raw body. A deployment without a signing secret refuses the
    webhook outright (fail closed) instead of accepting unsigned events.
    """
    from kairos.im_session import im_session

    _, store = _check()
    raw = await request.body()
    cfg = await store.get_config()
    if not cfg.signing_secret:
        raise HTTPException(
            status_code=503,
            detail="feishu signing secret is not configured; webhook disabled",
        )

    ts = request.headers.get("X-Lark-Request-Timestamp", "")
    sign = request.headers.get("X-Lark-Signature", "")
    nonce = request.headers.get("X-Lark-Request-Nonce", "")
    if not verify_feishu_signature(ts, sign, cfg.signing_secret, raw,
                                   nonce=nonce):
        raise HTTPException(status_code=401, detail="bad signature")

    # Parse only after the signature over the raw bytes has been verified.
    try:
        body = json.loads(raw or b"{}")
    except (ValueError, UnicodeDecodeError):
        raise HTTPException(status_code=400, detail="invalid JSON body")

    # URL verification handshake
    if body.get("type") == "url_verification":
        return {"challenge": body.get("challenge", "")}

    # Real event
    header = body.get("header") or {}
    event_type = header.get("event_type", "")
    event = body.get("event") or {}
    if event_type != "im.message.receive_v1":
        # Acknowledge unknown events so Feishu doesn't retry.
        return {"ok": True, "ignored": event_type}

    # Extract chat + sender + text
    sender = event.get("sender") or {}
    sender_id = (sender.get("sender_id") or {}).get("open_id", "")
    chat_id = ((event.get("message") or {}).get("chat_id")) or sender_id
    msg = event.get("message") or {}
    text = (msg.get("content") or {}).get("text", "").strip()
    # Strip the @bot mention if present
    if text.startswith("@_user_"):
        text = text.split(" ", 1)[-1] if " " in text else ""
    if not text:
        return {"ok": True, "skipped": "empty text"}

    cmd, args = parse_command(text)
    # Everything downstream of an externally authored message inherits the
    # IM posture (no operator fullAccess, no project full-auto approval).
    with im_session("feishu"):
        return await _dispatch_command(cmd, args, chat_id, sender_id)


async def _dispatch_command(cmd: str, args: list, chat_id: str,
                              sender_id: str) -> Dict[str, Any]:
    """Run a Feishu command. Returns the bot's response text."""
    _, store = _check()
    cfg = await store.get_config()
    project_id = await store.lookup(chat_id) or cfg.default_chat_id
    if cmd == "help":
        return {"text": (
            "/status · /projects · /use <id> · /chat <text> · "
            "/checkpoint · /help"
        )}
    if cmd == "noop":
        return {"ok": True, "skipped": "empty"}
    if cmd == "projects":
        if _orchestrator is None:
            return {"text": "no orchestrator"}
        projs = _orchestrator.list_projects()
        if not projs:
            return {"text": "no projects yet"}
        lines = [f"• {p.id}  {p.name}" for p in projs[:20]]
        return {"text": "\n".join(lines)}
    if cmd == "use":
        if not args:
            return {"text": "usage: /use <project_id>"}
        target = args[0]
        # An external sender must not bind a chat to an arbitrary / unknown
        # project id. Validate against the live orchestrator and audit it.
        if _orchestrator is None:
            return {"text": "no orchestrator"}
        try:
            project = _orchestrator.get_project(target)
        except Exception:  # noqa: BLE001 - a bad id must not leak internals
            project = None
        if project is None:
            return {"text": "unknown project; use /projects to list ids"}
        logger.info("feishu /use: chat=%s sender=%s project=%s",
                    chat_id, sender_id, target)
        await store.bind(chat_id, target)
        return {"text": f"bound chat → {target}"}
    if cmd == "status":
        if not project_id:
            return {"text": "no active project. /use <id> first."}
        return {"text": f"active project: {project_id}"}
    if cmd == "checkpoint":
        if not project_id:
            return {"text": "no active project. /use <id> first."}
        # Run the same workbench snapshot endpoint that the
        # Web UI uses.
        try:
            from api.routes.workbench import _create_checkpoint
            snap = await _create_checkpoint(project_id)
            return {"text": f"snapshot {snap.snapshot_id}: "
                              f"{snap.path_count} files"}
        except Exception as exc:  # noqa: BLE001
            return {"text": "checkpoint failed: "
                            + redact_sensitive_text(f"{type(exc).__name__}: {exc}")}
    if cmd == "browser":
        # Removed: an IM sender could steer the server browser at internal
        # addresses (SSRF). Navigation is now an authenticated Web-UI action
        # guarded by netsec.validate_public_url.
        return {"text": "/browser is disabled. Use the Web UI."}
    if cmd == "chat":
        # Forward to the active project's chat endpoint
        if not project_id:
            return {"text": "no active project. /use <id> first."}
        if not args:
            return {"text": "usage: /chat <text>"}
        try:
            prompt = " ".join(args)
            from api.routes.projects import _orch as get_orch
            proj = get_orch().get_project(project_id)
            if proj is None:
                return {"text": f"unknown project {project_id}"}
            # Answer the webhook now and run the turn in the background: Feishu
            # wants an ack within seconds, a turn can take minutes. The reply is
            # pushed by _run_chat_in_background — the forwarder does not do it
            # (it only mirrors a fixed list of bus topics to the bound group).
            _spawn(_run_chat_in_background(project_id, prompt))
            return {"text": f"⏳ running: {prompt[:80]}"}
        except Exception as exc:  # noqa: BLE001
            return {"text": "chat error: "
                            + redact_sensitive_text(f"{type(exc).__name__}: {exc}")}
    return {"text": f"unknown command: /{cmd}"}


async def _run_chat_in_background(project_id: str, prompt: str) -> None:
    """Run one chat turn for ``project_id`` and push the answer to Feishu.

    Runs the *same* routed turn the Web UI runs (``_chat_turn_impl``), so a
    Feishu message gets the same lane decision (coder vs general), the same
    persisted history and the same reply shape — instead of a second, divergent
    chat path. This used to publish a ``user_input`` bus message and stop: that
    topic is a *notification* topic the forwarder mirrors to the bound group, so
    the only thing the user ever saw was their own prompt echoed back, while no
    agent turn ran at all.
    """
    from kairos.im_session import im_session

    try:
        from api.routes.projects import ChatRequest, _chat_turn_impl

        # Background tasks copy the context at create_task time, but wrapping
        # here too guarantees the IM posture even for a direct call. The
        # wait_for mirrors the Web UI's whole-turn ceiling so an IM message
        # cannot bypass it.
        with im_session("feishu"):
            result = await asyncio.wait_for(
                _chat_turn_impl(project_id, ChatRequest(message=prompt)),
                timeout=_IM_TURN_TIMEOUT_S,
            )
    except asyncio.TimeoutError:
        logger.warning("feishu background chat timed out after %ss (project=%s)",
                       _IM_TURN_TIMEOUT_S, project_id)
        await _push_to_feishu(
            f"[Kairos] chat exceeded the {_IM_TURN_TIMEOUT_S}s turn budget")
        return
    except Exception as exc:  # noqa: BLE001 - report it, never lose it silently
        logger.exception("feishu background chat failed (project=%s)", project_id)
        # Never echo an exception string to an external channel: it can carry
        # local paths, provider URLs or credentials.
        await _push_to_feishu(f"[Kairos] chat failed: {type(exc).__name__}")
        return
    reply = str((result or {}).get("reply") or "").strip()
    await _push_to_feishu(f"[Kairos] {reply or '(no reply)'}")
