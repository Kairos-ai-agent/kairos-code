"""In-flight LLM call registry — "what is the process waiting on *right now*".

Every previous "it is stuck, but where?" report had to be answered by
reconstructing timestamps after the fact: the durable task row knew the last
*completed* step, and nothing recorded the step that never returned. This
module is that missing half — a tiny process-local table of the calls that are
currently in progress, updated at the three points that matter:

* ``connecting``          — request handed to the provider, no bytes yet
* ``waiting_first_token`` — socket open, stream not yet producing
* ``streaming``           — chunks arriving (count + chars keep moving)
* ``complete``            — non-streaming call in progress

It is deliberately passive: no timers, no asyncio tasks, no I/O. Reading it is
as cheap as reading a dict, so the task progress tick can publish it on every
watchdog cycle, and the idle watchdog can stamp it onto the checkpoint it saves
when it gives up. That way a pause reads

    任务已暂停（idle）：等待 stepfun-ai/step-5-preview 首个响应 11m00s 无返回

instead of the opaque "已暂停（idle）" that made every stall look the same.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from kairos.task_lane import current_task_id

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# D-9: structured, append-only journal of in-flight calls.
#
# ``_calls`` is process-local: a kill -9 loses the exact call that was in
# flight. One JSON line on enter + one on close lets a restart reconstruct the
# last call (task id, phase, model, elapsed). Kept for 7 days, opt-out with
# KAIROS_LLM_LIVE_JOURNAL=0. LLM calls are infrequent, so a fresh append per
# event is cheap and guarantees the line survives a hard crash.
# ---------------------------------------------------------------------------
_JOURNAL_ENV = "KAIROS_LLM_LIVE_JOURNAL"
_JOURNAL_RETENTION_S = 7 * 24 * 3600
_journal_lock = threading.Lock()


def _journal_dir() -> Path:
    from kairos.config.settings import settings
    return Path(settings.data_dir) / "llm_live_calls"


def _append_journal(event: Dict[str, Any]) -> None:
    if os.environ.get(_JOURNAL_ENV, "1").strip() == "0":
        return
    try:
        directory = _journal_dir()
        directory.mkdir(parents=True, exist_ok=True)
        day = time.strftime("%Y-%m-%d", time.localtime())
        path = directory / f"{day}.jsonl"
        line = json.dumps({"wall_ts": time.time(), **event},
                          ensure_ascii=False, default=str)
        with _journal_lock:
            with path.open("a", encoding="utf-8") as handle:
                handle.write(line + "\n")
            cutoff = time.time() - _JOURNAL_RETENTION_S
            for old in directory.glob("*.jsonl"):
                try:
                    if old.name != path.name and old.stat().st_mtime < cutoff:
                        old.unlink()
                except OSError:
                    logger.debug("journal cleanup skipped %s",
                                 old.name, exc_info=True)
    except Exception:  # noqa: BLE001 - telemetry must never break an LLM call
        logger.debug("live-call journal append failed", exc_info=True)

#: Request handed over, nothing received yet.
CONNECTING = "connecting"
#: Connection is up (or the request is queued upstream) — no token yet.
WAITING_FIRST_TOKEN = "waiting_first_token"
#: Chunks are arriving.
STREAMING = "streaming"
#: A non-streaming ``complete()`` round-trip.
COMPLETE = "complete"

_lock = threading.Lock()
_calls: Dict[int, Dict[str, Any]] = {}
_next_slot = 0


def _provider_label(provider: Any) -> tuple[str, str]:
    """``(provider name, model)`` — never raises on an exotic provider."""
    name = str(getattr(provider, "name", "") or "")
    cfg = getattr(provider, "config", None)
    model = str(getattr(cfg, "model", "") or "")
    if not name:
        name = str(getattr(cfg, "provider", "") or "") or \
            provider.__class__.__name__.replace("Client", "").replace(
                "Provider", "").lower() or "llm"
    return name, model


def _lane() -> str:
    """``task`` for durable background work, ``chat`` for a live turn."""
    try:
        from kairos.chat_tasks import TASK_LANE

        return "task" if TASK_LANE.get() else "chat"
    except Exception:  # noqa: BLE001 - a probe must never break a call
        logger.debug("task-lane probe failed; reporting the call as chat",
                     exc_info=True)
        return "chat"


class LiveCall:
    """Handle for one in-progress call. Closing it twice is harmless."""

    __slots__ = ("slot", "started", "phase_name", "_phase_at", "_chunks",
                 "_chars", "_closed", "task_id", "provider", "model")

    def __init__(self, slot: int, started: float, *, task_id: str = "",
                 provider: str = "", model: str = "") -> None:
        self.slot = slot
        self.started = started
        self.phase_name = CONNECTING
        self._phase_at = started
        self._chunks = 0
        self._chars = 0
        self._closed = False
        self.task_id = task_id
        self.provider = provider
        self.model = model

    def phase(self, name: str) -> None:
        """Move to ``name`` without resetting the call's overall start time."""
        if self._closed:
            return
        self.phase_name = name
        self._phase_at = time.monotonic()
        with _lock:
            row = _calls.get(self.slot)
            if row is not None:
                row["phase"] = name
                row["phase_at"] = self._phase_at
        _append_journal({
            "event": "phase", "id": self.slot, "task_id": self.task_id,
            "phase": name,
        })

    def note_chunk(self, chars: int = 0) -> None:
        """Record one delivered chunk so a slow-but-alive stream reads so."""
        if self._closed:
            return
        self._chunks += 1
        self._chars += max(0, int(chars or 0))
        with _lock:
            row = _calls.get(self.slot)
            if row is not None:
                row["chunks"] = self._chunks
                row["chars"] = self._chars
                row["last_chunk_at"] = time.monotonic()

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        with _lock:
            _calls.pop(self.slot, None)
        _append_journal({
            "event": "close", "id": self.slot, "task_id": self.task_id,
            "provider": self.provider, "model": self.model,
            "phase": self.phase_name,
            "elapsed_s": round(max(0.0, time.monotonic() - self.started), 3),
            "chunks": self._chunks, "chars": self._chars,
        })


def enter(provider: Any, *, kind: str = STREAMING,
          task_id: str = "") -> LiveCall:
    """Register a call that is about to start. Always ``close()`` it.

    ``task_id`` defaults to the current task-lane context (D-2), so a
    watchdog can only ever see — and only ever pause — its own task's calls.
    """
    global _next_slot
    name, model = _provider_label(provider)
    tid = task_id or current_task_id()
    started = time.monotonic()
    with _lock:
        _next_slot += 1
        slot = _next_slot
        _calls[slot] = {
            "id": slot,
            "provider": name,
            "model": model,
            "lane": _lane(),
            "kind": kind,
            "task_id": tid,
            "phase": CONNECTING,
            "started": started,
            "phase_at": started,
            "chunks": 0,
            "chars": 0,
            "last_chunk_at": None,
        }
    _append_journal({
        "event": "enter", "id": slot, "task_id": tid,
        "provider": name, "model": model, "lane": _lane(), "kind": kind,
    })
    return LiveCall(slot, started, task_id=tid, provider=name, model=model)


def snapshot() -> List[Dict[str, Any]]:
    """Every in-progress call, newest first, with elapsed seconds filled in.

    ``elapsed_s`` is the whole call; ``phase_s`` is how long it has been stuck
    in its current phase. A UI that shows only the first number cannot tell a
    slow 10-minute answer from a 10-minute silence — which is the exact
    confusion this module exists to end.
    """
    now = time.monotonic()
    with _lock:
        rows = [dict(row) for row in _calls.values()]
    out: List[Dict[str, Any]] = []
    for row in rows:
        last = row.get("last_chunk_at") or row.get("started") or now
        out.append({
            "id": row["id"],
            "provider": row["provider"],
            "model": row["model"],
            "lane": row["lane"],
            "kind": row["kind"],
            "task_id": row.get("task_id", ""),
            "phase": row["phase"],
            "elapsed_s": round(max(0.0, now - (row.get("started") or now)), 2),
            "phase_s": round(max(0.0, now - (row.get("phase_at") or now)), 2),
            "silent_s": round(max(0.0, now - last), 2),
            "chunks": row.get("chunks", 0),
            "chars": row.get("chars", 0),
        })
    out.sort(key=lambda r: r["elapsed_s"], reverse=True)
    return out


def summary() -> str:
    """One human sentence for the slowest call, or ``""`` when idle."""
    rows = snapshot()
    if not rows:
        return ""
    # The oldest call is the one actually holding the turn up.
    row = rows[0]
    model = row["model"] or row["provider"]
    mins, secs = divmod(int(row["phase_s"]), 60)
    waited = f"{mins}m{secs:02d}s" if mins else f"{secs}s"
    if row["phase"] == WAITING_FIRST_TOKEN:
        return f"等待 {model} 的首个响应 {waited}"
    if row["phase"] == CONNECTING:
        return f"正在连接 {model}，已 {waited}"
    if row["phase"] == STREAMING:
        return f"{model} 正在输出（已 {row['chars']} 字，{waited} 无新增）"
    return f"等待 {model} 返回（已 {waited}）"


def clear() -> None:
    """Drop every slot — test isolation, never called from product code."""
    with _lock:
        _calls.clear()


def active_count() -> int:
    with _lock:
        return len(_calls)


def task_lane_snapshot(task_id: Optional[str] = None) -> List[Dict[str, Any]]:
    """Only the calls belonging to durable background work.

    ``task_id`` narrows the view to one task (D-2). Without it every
    watchdog sees every task's calls and can pause the wrong task.
    """
    rows = [row for row in snapshot() if row["lane"] == "task"]
    if task_id is not None:
        rows = [row for row in rows if row.get("task_id") == task_id]
    return rows


def task_lane_summary() -> str:
    rows = task_lane_snapshot()
    if not rows:
        return ""
    row = rows[0]
    model = row["model"] or row["provider"]
    mins, secs = divmod(int(row["phase_s"]), 60)
    waited = f"{mins}m{secs:02d}s" if mins else f"{secs}s"
    if row["phase"] == WAITING_FIRST_TOKEN:
        return f"等待 {model} 的首个响应 {waited}"
    if row["phase"] == CONNECTING:
        return f"正在连接 {model}，已 {waited}"
    if row["phase"] == STREAMING:
        return f"{model} 正在输出（{waited} 无新增）"
    return f"等待 {model} 返回（已 {waited}）"


def abandoned_stale(max_silent_s: float, *,
                    task_id: Optional[str] = None,
                    first_token_budget_s: Optional[float] = None
                    ) -> Optional[Dict[str, Any]]:
    """The call that has been quiet long enough to justify a pause.

    Two *different* clocks, because two different things can be wrong:

    * ``STREAMING`` has already produced bytes. Silence there means the stream
      broke — ``max_silent_s`` (provider stall guard + margin) is the right
      measure, and ``stall_kind`` is ``stream_silence``.
    * ``CONNECTING`` / ``WAITING_FIRST_TOKEN`` have produced **no bytes at
      all**. A long prefill or a long reasoning model is legitimately silent
      here; judging it by the streaming silence threshold pauses healthy work
      (2026-11-12 review, finding #4). These phases get the whole per-call
      budget instead (``first_token_budget_s``, default 600s), measured from
      the call's ``elapsed_s``, and ``stall_kind`` is ``no_first_token``.

    A non-streaming ``complete()`` is silent by nature and is never handled
    here — it has its own guard :func:`complete_stale`.

    ``task_id`` is required in practice: two concurrent durable tasks must not
    be able to pause each other (D-2).
    """
    budget = 600.0 if first_token_budget_s is None else \
        max(0.0, float(first_token_budget_s))
    candidates: List[Dict[str, Any]] = []
    for row in task_lane_snapshot(task_id):
        phase = row["phase"]
        if phase == STREAMING:
            if row["silent_s"] >= max_silent_s:
                item = dict(row)
                item["stall_kind"] = "stream_silence"
                item["stall_metric_s"] = row["silent_s"]
                candidates.append(item)
        elif phase in (CONNECTING, WAITING_FIRST_TOKEN) and \
                row["elapsed_s"] >= budget:
            item = dict(row)
            item["stall_kind"] = "no_first_token"
            item["stall_metric_s"] = row["elapsed_s"]
            candidates.append(item)
    if not candidates:
        return None
    return max(candidates, key=lambda r: r["stall_metric_s"])


def complete_stale(remaining_budget_s: float, *,
                   task_id: Optional[str] = None,
                   margin_s: float = 30.0) -> Optional[Dict[str, Any]]:
    """Independent ceiling for a non-streaming ``complete()`` call (D-4).

    Deliberately **not** part of ``abandoned_stale``'s ``watched`` phases: a
    whole-response wait is normally silent, and timing it with the streaming
    stall threshold would kill legitimate long-context calls. Here the limit
    is the remaining call budget plus a fixed margin, so a long-context call
    that the budget allows is never flagged.

    ``remaining_budget_s`` is the wait still allowed for this call (the task
    lane passes the configured complete budget). Set
    ``KAIROS_LLM_COMPLETE_GUARD_S=0`` to disable; any other positive value
    overrides ``margin_s``.
    """
    override = os.environ.get("KAIROS_LLM_COMPLETE_GUARD_S", "").strip()
    if override == "0":
        return None
    if override:
        try:
            margin_s = max(0.0, float(override))
        except ValueError:
            logger.debug("bad KAIROS_LLM_COMPLETE_GUARD_S=%r; ignoring",
                         override, exc_info=True)
    limit = max(0.0, float(remaining_budget_s)) + margin_s
    rows = [row for row in task_lane_snapshot(task_id)
            if row["phase"] == COMPLETE and row["silent_s"] > limit]
    if not rows:
        return None
    return max(rows, key=lambda r: r["silent_s"])


# ---------------------------------------------------------------------------
# D-9 (closing the loop): read the append-only journal back after a hard kill.
#
# The journal used to be write-only — there was no code anywhere that consumed
# it, so "kill -9 then restart" could not actually reconstruct the call that
# was in flight. We deliberately do NOT re-register those calls in ``_calls``:
# a revived *live* row would make the watchdog think the new process is still
# waiting on a dead socket and pause the fresh turn. Instead the reconstruction
# is diagnostic: the reconciler freezes the last unclosed call into the
# task's checkpoint, which is exactly where the pill reads "where it stopped".
# ---------------------------------------------------------------------------
def journal_unclosed(*, since_s: Optional[float] = None,
                     task_id: Optional[str] = None,
                     max_age_s: float = 24 * 3600,
                     directory: Optional[Path] = None
                     ) -> List[Dict[str, Any]]:
    """Reconstruct calls that have an ``enter`` but no matching ``close``.

    Read-only and best-effort: a missing/unreadable journal returns ``[]``.
    ``directory`` exists so tests can point at a temp dir without touching the
    real data dir. Slots restart at 1 in every process and are repeated across
    daily files, so the key includes the filename.
    """
    try:
        base = directory or _journal_dir()
        if not base.exists():
            return []
        cutoff = time.time() - max(0.0, float(max_age_s))
        opened: Dict[str, Dict[str, Any]] = {}
        for path in sorted(base.glob("*.jsonl")):
            try:
                if path.stat().st_mtime < cutoff:
                    continue
                lines = path.read_text(encoding="utf-8", errors="replace") \
                            .splitlines()
            except OSError:
                logger.debug("journal replay: unreadable %s", path,
                             exc_info=True)
                continue
            for line in lines:
                try:
                    event = json.loads(line)
                except (TypeError, ValueError):
                    logger.debug("journal replay: bad line in %s", path,
                                 exc_info=True)
                    continue
                if not isinstance(event, dict):
                    continue
                key = f"{path.name}:{event.get('id', '')}"
                kind = event.get("event")
                if kind == "enter":
                    opened[key] = dict(event)
                elif kind == "phase" and key in opened:
                    opened[key]["phase"] = event.get("phase", "")
                elif kind == "close":
                    opened.pop(key, None)
        now = time.time()
        rows: List[Dict[str, Any]] = []
        for event in opened.values():
            wall = float(event.get("wall_ts") or 0)
            tid = str(event.get("task_id") or "")
            if task_id is not None and tid != task_id:
                continue
            if since_s is not None and wall < float(since_s):
                continue
            rows.append({
                "task_id": tid,
                "provider": str(event.get("provider") or ""),
                "model": str(event.get("model") or ""),
                "phase": str(event.get("phase") or CONNECTING),
                "wall_ts": wall,
                "elapsed_s": round(max(0.0, now - wall), 1),
                "source": "journal",
            })
        rows.sort(key=lambda r: r["wall_ts"], reverse=True)
        return rows
    except Exception:  # noqa: BLE001 - diagnostics must never break startup
        logger.debug("live-call journal replay failed", exc_info=True)
        return []
