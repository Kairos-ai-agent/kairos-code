"""WebSocket routes for real-time communication."""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from typing import Dict, Optional

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from api.deps import orchestrator

router = APIRouter()
log = logging.getLogger(__name__)

class WSClient:
    """Per-client WebSocket state."""

    def __init__(self, ws: WebSocket):
        self.ws = ws
        self.last_seen_msg_ts: float = 0.0
        self.alive = True

_clients: Dict[str, WSClient] = {}

# Topics that should trigger an immediate `agent_update` push to every
# client. These are emitted whenever an agent's observable state changes
# (tool use, task progress, chat, error).
AGENT_STATE_TRIGGERS = {
    "tool.call", "tool.result", "task.result", "task.error",
    "task.timeout", "agent.chat", "agent.thinking", "agent.response",
    "dispatch.warning", "project.plan", "project.status_changed",
}

# How often to push `agent_update` as a heartbeat, even when no trigger
# fires. Keeps badges moving and catches missed events from any source.
AGENT_UPDATE_INTERVAL_S = 2.0

# A dead/slow socket must not stall every other client in a broadcast.
BROADCAST_SEND_TIMEOUT_S = 2.0
# One process-wide refresh/snapshot per window, shared by all clients.
SNAPSHOT_TTL_S = AGENT_UPDATE_INTERVAL_S

# A plain threading.Lock (not asyncio.Lock) so the cache is independent of
# whichever event loop happens to be serving a client.
_state_lock = threading.Lock()
_cached_agents: Optional[list] = None
_state_dirty = True
_state_refreshed_at = 0.0


def _mark_dirty() -> None:
    """A bus/client message may have changed agent state; drop the snapshot."""
    global _state_dirty
    _state_dirty = True


async def _get_agent_states() -> list:
    """Refresh + snapshot at most once per window, shared by every client.

    Previously every client's listener and every 2s heartbeat called
    ``refresh_all_agents()`` / ``get_all_agent_states()`` independently, so N
    clients meant N full refreshes per tick. All callers now reuse one cached
    snapshot until a bus message marks it dirty or the short TTL expires.
    """
    global _cached_agents, _state_dirty, _state_refreshed_at
    with _state_lock:
        now = time.monotonic()
        if (_state_dirty or _cached_agents is None
                or now - _state_refreshed_at >= SNAPSHOT_TTL_S):
            orchestrator.refresh_all_agents()
            _cached_agents = orchestrator.get_all_agent_states()
            _state_dirty = False
            _state_refreshed_at = now
        return _cached_agents


@router.websocket("/collaboration")
async def collaboration_ws(websocket: WebSocket):
    """WebSocket endpoint for real-time collaboration updates."""
    await websocket.accept()
    client_id = f"client_{id(websocket)}"
    client = WSClient(websocket)
    _clients[client_id] = client

    # Register MessageBus listener for this client; capture the token so
    # we can deterministically remove it on disconnect (avoids the closure-
    # identity leak that grew _listeners unbounded across reconnects).
    async def listener(msg):
        if not client.alive:
            return
        try:
            await websocket.send_json({
                "type": "activity",
                "message": msg.to_dict(),
            })
        except Exception:
            client.alive = False
            return
        # Forward agent state changes immediately — don't wait for the
        # heartbeat. Otherwise the badge freezes mid-tool and the UI
        # looks stuck.
        if msg.topic in AGENT_STATE_TRIGGERS:
            _mark_dirty()
            try:
                agents = await _get_agent_states()
                await websocket.send_json({
                    "type": "agent_update",
                    "agents": agents,
                })
            except Exception:
                client.alive = False

    listener_token = orchestrator.message_bus.add_listener(listener)

    try:
        # Send initial state
        agents = await _get_agent_states()
        msgs = orchestrator.message_bus.get_history(limit=100)
        if msgs:
            client.last_seen_msg_ts = msgs[-1].timestamp
        await websocket.send_json({
            "type": "init",
            "agents": agents,
            "messages": [m.to_dict() for m in msgs],
        })

        # Heartbeat + periodic agent_update loop. Replaces the old
        # "only push on client message" behavior, which meant the UI
        # only updated when the user typed something.
        while client.alive:
            try:
                # wait for either a client frame or our push interval
                await asyncio.wait_for(
                    websocket.receive_text(),
                    timeout=AGENT_UPDATE_INTERVAL_S,
                )
                # Client said something — push fresh state immediately.
                if client.alive:
                    _mark_dirty()
                    agents = await _get_agent_states()
                    await websocket.send_json({
                        "type": "agent_update",
                        "agents": agents,
                    })
            except asyncio.TimeoutError:
                # No client traffic — push a heartbeat agent_update so
                # the UI keeps moving even when no triggers fired.
                if client.alive:
                    try:
                        agents = await _get_agent_states()
                        await websocket.send_json({
                            "type": "agent_update",
                            "agents": agents,
                        })
                    except Exception:
                        break
                # Also send a ping so the client knows we're alive.
                if client.alive:
                    try:
                        await websocket.send_json({"type": "ping"})
                    except Exception:
                        break
            except WebSocketDisconnect:
                break

    except WebSocketDisconnect:
        # The client is gone, so this is not an error path — but never write
        # back to the dead socket. Leave a server-side trace only.
        log.debug("collaboration_ws: client %s disconnected", client_id)
    finally:
        client.alive = False
        # Drop the listener by token so reconnects don't accumulate closures.
        orchestrator.message_bus.remove_listener(listener_token)
        _clients.pop(client_id, None)


async def _send_to_client(cid: str, client: WSClient, message: dict):
    """Send one broadcast frame; return its cid on failure so it can be dropped."""
    if not client.alive:
        return cid
    try:
        await asyncio.wait_for(
            client.ws.send_json(message), timeout=BROADCAST_SEND_TIMEOUT_S)
    except Exception:
        client.alive = False
        return cid
    return None


async def broadcast(message: dict):
    """Broadcast to all alive clients concurrently, with a per-send timeout.

    The serial ``await send_json`` loop let one stalled client block every
    other client for as long as its send took. With gather + wait_for, all
    sends happen at once and a timed-out / failing client is just removed.
    """
    alive = [(cid, c) for cid, c in list(_clients.items()) if c.alive]
    if not alive:
        return
    results = await asyncio.gather(
        *(_send_to_client(cid, c, message) for cid, c in alive),
        return_exceptions=True,
    )
    for (cid, _), res in zip(alive, results):
        if isinstance(res, Exception) or res:
            _clients.pop(cid, None)
