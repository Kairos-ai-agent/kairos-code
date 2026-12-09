"""Round 14: per-call cost tracking.

``litellm`` ships a built-in cost table: every supported model
has a known USD price per 1K tokens. By passing a
``success_callback`` to ``litellm.completion``, the library
computes the cost of every call and surfaces it via a callback
function. This module wires that callback up so every LLM
call records ``prompt_tokens``, ``completion_tokens``, and
``cost_usd`` to:

  1. an in-memory ring buffer (always available; tests use this)
  2. a JSONL log file on disk (rotated by date; for the cost
     dashboard)
  3. a Langfuse / OTel sink (via the observability tracer, if
     the user has one configured)

The cost dashboard is then a single `cat .kairos/cost.jsonl |
jq` away; the user can pipe it to the FrontEnd's cost panel
(R15 candidate).
"""
from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
from collections import deque
from dataclasses import asdict, dataclass
from datetime import datetime
from functools import lru_cache
from pathlib import Path
from typing import Any, Deque, Dict, List, Optional, Tuple

from kairos.request_context import current_trace_id
from kairos.task_lane import current_task_id

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# P0-1 cost governance: local price table, token estimator, budget caps.
#
# Pricing mode A+B (user decision 2026-11-19):
#   A. litellm's ``response_cost`` is used whenever the provider reports it.
#   B. A LOCAL, editable JSON table (kairos/config/model_prices.json) is the
#      fallback for calls outside litellm or for providers that report no cost.
#      Unknown/custom models get cost_usd=0.0 plus a ONE-TIME warning — never
#      a fabricated number (the 2026-11-12 "honest zero" rule is preserved).
# ---------------------------------------------------------------------------

#: Token-to-cost table. Point at another file with KAIROS_MODEL_PRICES_JSON.
_PRICE_TABLE_ENV = "KAIROS_MODEL_PRICES_JSON"
_DEFAULT_PRICE_TABLE = (
    Path(__file__).resolve().parent / "config" / "model_prices.json"
)
#: Single durable-task budget. 0 disables the cap (with a warning).
TASK_CAP_ENV = "KAIROS_TASK_COST_CAP_USD"
DEFAULT_TASK_CAP_USD = 2.0
#: Per-day, process-wide budget. 80% warns, 100% refuses new submissions.
DAILY_CAP_ENV = "KAIROS_DAILY_COST_CAP_USD"
DEFAULT_DAILY_CAP_USD = 20.0
DAILY_WARN_RATIO = 0.8

#: Per-task spend that pre-dates the current row (carried across resume).
#: ``chat_tasks.submit`` seeds it from the parent checkpoint's usage.
_TASK_BASELINE: Dict[str, float] = {}
_TASK_BASELINE_LOCK = threading.Lock()

#: Models already warned about as missing from the price table (one-shot).
_UNPRICED_WARNED: set[str] = set()
_UNPRICED_WARNED_LOCK = threading.Lock()


class BudgetExceeded(RuntimeError):
    """A durable task spent (or is about to spend) more than its cap.

    Carries structured fields so the chat-task layer can persist a readable
    ``budget_exceeded`` failure and build a resumable checkpoint message.
    """

    def __init__(self, task_id: str, spend_usd: float, cap_usd: float,
                 *, estimated_next_usd: float = 0.0):
        self.task_id = task_id
        self.spend_usd = float(spend_usd)
        self.cap_usd = float(cap_usd)
        self.estimated_next_usd = float(estimated_next_usd)
        super().__init__(
            f"task {task_id} cost budget exceeded: "
            f"${self.spend_usd:.4f} spent / ${self.cap_usd:.4f} cap "
            f"(next call estimated ${self.estimated_next_usd:.4f})"
        )

    def resume_message(self) -> str:
        """A short, user-readable explanation that is safe to resume from."""
        return (
            f"任务成本超出预算：已花费 ${self.spend_usd:.4f}，"
            f"单任务上限 ${self.cap_usd:.4f}。"
            "进度已保留；如需继续请提高 KAIROS_TASK_COST_CAP_USD 后点继续，"
            "或换用更便宜的模型。"
        )


class DailyBudgetExceeded(RuntimeError):
    """Today's global spend cap is exhausted; refuse NEW task submissions."""

    def __init__(self, spend_usd: float, cap_usd: float):
        self.spend_usd = float(spend_usd)
        self.cap_usd = float(cap_usd)
        super().__init__(
            f"daily cost budget exceeded: ${self.spend_usd:.4f} spent / "
            f"${self.cap_usd:.4f} cap; new tasks are refused until tomorrow "
            f"or until KAIROS_DAILY_COST_CAP_USD is raised"
        )


@dataclass
class CostEntry:
    """One LLM call's cost record."""
    timestamp: float
    model: str
    provider: str
    prompt_tokens: int
    completion_tokens: int
    cost_usd: float
    duration_ms: int
    call_id: str = ""
    # Round 14: trace correlation. If the OTel tracer is active,
    # this is the span's trace_id; the cost dashboard can join
    # the cost entry to the corresponding trace.
    trace_id: str = ""
    #: Durable chat-task id owning this call ("" for the synchronous chat lane).
    #: Stamped from ``TASK_LANE`` so the task service can accumulate one chain's
    #: spend without attributing a concurrent task's calls to it.
    task_id: str = ""
    #: Project the call belongs to, stamped from ``kairos.data_guard``'s project
    #: ContextVar. The ledger has this column now, so a report can attribute cost
    #: per project instead of guessing from a time window (two concurrent
    #: projects share every window). Empty for old rows / unattributed calls.
    project_id: str = ""


# Module-level ring buffer (process-wide). Tests inspect this.
_BUFFER: Deque[CostEntry] = deque(maxlen=10_000)
_LOCK = threading.Lock()
# Persistent JSONL sink — opened lazily on first write
_LOG_PATH: Optional[Path] = None
_LOG_FH = None


def _get_log_path() -> Optional[Path]:
    """Resolve the cost log path, defaulting to ``<data_dir>/cost.jsonl``."""
    global _LOG_PATH
    if _LOG_PATH is not None:
        return _LOG_PATH
    data_dir = Path(os.environ.get(
        "KAIROS_DATA_DIR",
        Path(__file__).resolve().parent.parent / "data",
    ))
    _LOG_PATH = data_dir / "cost.jsonl"
    _LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    return _LOG_PATH


def set_log_path(path: Path) -> None:
    """Override the default cost log path (used by tests)."""
    global _LOG_PATH, _LOG_FH
    # Same lock the writer takes: without it a record_entry thread could be
    # mid-write on the old handle when we close it, and its line would raise
    # ValueError into the "never break a call" swallow — a silently dropped
    # ledger row.
    with _LOCK:
        if _LOG_FH is not None:
            try:
                _LOG_FH.close()
            except Exception:
                pass
        _LOG_FH = None
        _LOG_PATH = path
        _LOG_PATH.parent.mkdir(parents=True, exist_ok=True)


def _current_project_id() -> str:
    """Project id the in-flight call belongs to ("" when unattributed).

    Read from ``kairos.data_guard``'s project ContextVar — the same one the
    file tools use — so the ledger can attribute a call to its project
    instead of guessing from timestamps.
    """
    try:
        from kairos.data_guard import current_project
        return str(current_project() or "")
    except Exception:  # noqa: BLE001 - attribution must never break a call
        return ""


def _task_id_for(kwargs: Optional[Dict[str, Any]] = None) -> str:
    """Resolve the owning durable task, tolerating a lost context.

    ``current_task_id()`` is a ``ContextVar``: it propagates through our own
    async chain, but a litellm callback fired from an internal worker thread
    may not inherit it. The litellm provider therefore also stamps the id into
    ``metadata`` — a litellm-native logging field that reaches this callback
    via ``kwargs`` — so the ledger does not silently lose the attribution.
    """
    tid = current_task_id()
    if tid:
        return tid
    if isinstance(kwargs, dict):
        meta = kwargs.get("metadata")
        if isinstance(meta, dict):
            return str(meta.get("task_id") or "")
    return ""


def get_buffer() -> List[CostEntry]:
    """Return a snapshot of the in-memory cost buffer."""
    with _LOCK:
        return list(_BUFFER)


def clear_buffer() -> None:
    """Clear the in-memory cost buffer (tests only)."""
    with _LOCK:
        _BUFFER.clear()


def entries_for_task(task_id: str, *, since: float = 0.0
                     ) -> List[CostEntry]:
    """Ledger entries belonging to one durable task, oldest first.

    Used by ``chat_tasks`` to accumulate spend per task chain. Deliberately a
    read-only snapshot — enforcement lives in :func:`check_task_budget` and
    :func:`budget_input_callback`, which build on it.
    """
    if not task_id:
        return []
    with _LOCK:
        return [e for e in _BUFFER
                if e.task_id == task_id and e.timestamp >= since]


def total_cost() -> float:
    """Sum of all cost entries in the in-memory buffer."""
    with _LOCK:
        return sum(e.cost_usd for e in _BUFFER)


def set_task_baseline(task_id: str, cost_usd: float) -> None:
    """Seed a task's spend with cost recorded by an earlier chain row.

    ``resume()`` creates a NEW task id, so the ledger's ``entries_for_task``
    starts at zero while the chain has already spent money. The baseline is
    added to ``task_spend`` so the cap sees the whole chain, not one hop.
    Zero baselines are dropped (fresh tasks need no entry).
    """
    if not task_id:
        return
    amount = float(cost_usd or 0.0)
    with _TASK_BASELINE_LOCK:
        if amount <= 0:
            _TASK_BASELINE.pop(task_id, None)
        else:
            _TASK_BASELINE[task_id] = amount


def clear_task_baseline(task_id: str) -> None:
    """Forget a finished chain's baseline so the registry cannot grow forever."""
    with _TASK_BASELINE_LOCK:
        _TASK_BASELINE.pop(task_id, None)


def get_task_baseline(task_id: str) -> float:
    with _TASK_BASELINE_LOCK:
        return float(_TASK_BASELINE.get(task_id) or 0.0)


def task_spend(task_id: str, *, since: float = 0.0) -> float:
    """Total USD attributable to one task chain (baseline + ledger entries)."""
    return get_task_baseline(task_id) + sum(
        float(e.cost_usd or 0.0)
        for e in entries_for_task(task_id, since=since)
    )


# ---------------------------------------------------------------------------
# Token estimation (P1-10). ``len(text)//4`` systematically undercounts CJK and
# dense code — exactly the workloads this product is used for. Weighted counts
# keep the estimate conservative and regression-testable.
# ---------------------------------------------------------------------------

def estimate_tokens(text: Any) -> int:
    """Conservative weighted token estimate for text with no provider usage.

    Weights (per character), chosen to be safe rather than precise:

    * CJK ideographs / full-width punctuation / kana / Hangul: ``1.0``
      (Chinese is routinely ~1 token per character, sometimes more).
    * ASCII letters and digits (code / prose): ``0.5`` (2 chars per token).
    * Whitespace (including newlines/indentation): ``0.15``.
    * ASCII punctuation / symbols: ``0.4`` (code is punctuation-dense).
    * Other scripts: ``0.6``.

    Empty text is ``0``; any non-empty text is at least ``1``.
    """
    if not text:
        return 0
    s = str(text)
    total = 0.0
    for ch in s:
        cp = ord(ch)
        if (0x4E00 <= cp <= 0x9FFF or 0x3400 <= cp <= 0x4DBF
                or 0xF900 <= cp <= 0xFAFF or 0x3040 <= cp <= 0x30FF
                or 0xAC00 <= cp <= 0xD7AF or 0x3000 <= cp <= 0x303F
                or 0xFF00 <= cp <= 0xFFEF):
            total += 1.0
        elif ch.isspace():
            total += 0.15
        elif ("a" <= ch <= "z") or ("A" <= ch <= "Z") or ("0" <= ch <= "9"):
            total += 0.5
        elif cp < 128:  # ASCII punctuation / symbol
            total += 0.4
        else:
            total += 0.6
    return max(1, int(round(total)))


# ---------------------------------------------------------------------------
# Local price table (mode B) — pattern -> USD per 1K input/output tokens.
# ---------------------------------------------------------------------------

def price_table_path() -> Path:
    raw = os.environ.get(_PRICE_TABLE_ENV)
    return Path(raw) if raw else _DEFAULT_PRICE_TABLE


@lru_cache(maxsize=8)
def _load_price_table_cached(path_str: str, mtime_ns: int) -> List[Dict[str, Any]]:
    """Load + compile price patterns. Cached by path + mtime for live edits."""
    try:
        raw = json.loads(Path(path_str).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        logger.warning("model price table unreadable (%s): %s", path_str, exc)
        return []
    patterns = raw.get("patterns") if isinstance(raw, dict) else None
    if not isinstance(patterns, list):
        logger.warning("model price table %s has no 'patterns' list", path_str)
        return []
    out: List[Dict[str, Any]] = []
    for item in patterns:
        if not isinstance(item, dict) or not item.get("match"):
            continue
        try:
            regex = re.compile(str(item["match"]), re.IGNORECASE)
            out.append({
                "regex": regex,
                "input_per_1k": float(item.get("input_per_1k") or 0.0),
                "output_per_1k": float(item.get("output_per_1k") or 0.0),
            })
        except (re.error, TypeError, ValueError):
            logger.warning("skipping invalid price pattern %r", item.get("match"))
    return out


def load_price_table() -> List[Dict[str, Any]]:
    path = price_table_path()
    try:
        mtime = path.stat().st_mtime_ns
    except OSError:
        mtime = 0
    return _load_price_table_cached(str(path), mtime)


def lookup_model_price(model: str) -> Optional[Tuple[float, float]]:
    """Return ``(input_per_1k, output_per_1k)`` for a model, or ``None``.

    First matching pattern wins, so the JSON keeps specific names above
    families (e.g. ``gpt-4o-mini`` before ``gpt-4o``).
    """
    name = str(model or "")
    if not name:
        return None
    for entry in load_price_table():
        if entry["regex"].search(name):
            return entry["input_per_1k"], entry["output_per_1k"]
    return None


def _warn_unpriced(model: str) -> None:
    name = str(model or "unknown")
    with _UNPRICED_WARNED_LOCK:
        if name in _UNPRICED_WARNED:
            return
        _UNPRICED_WARNED.add(name)
    logger.warning(
        "no price entry for model %r: recording cost_usd=0.0 (honest zero, "
        "not a fabricated figure). Add it to %s to enable cost budgeting.",
        name, price_table_path(),
    )


def compute_cost_usd(model: str, prompt_tokens: int, completion_tokens: int,
                     *, known_cost: float = 0.0) -> float:
    """Resolve one call's USD: litellm figure -> local table -> honest 0.0."""
    if known_cost and float(known_cost) > 0:
        return float(known_cost)
    price = lookup_model_price(model)
    if price is None:
        _warn_unpriced(model)
        return 0.0
    in_rate, out_rate = price
    cost = (max(0, int(prompt_tokens or 0)) * in_rate
            + max(0, int(completion_tokens or 0)) * out_rate) / 1000.0
    return round(cost, 8)


def estimate_call_cost_usd(model: str, prompt_tokens: int,
                           completion_tokens: int) -> float:
    """Pre-call estimate using the same table (no warning on unknown models)."""
    price = lookup_model_price(model)
    if price is None:
        return 0.0
    in_rate, out_rate = price
    return round(
        (max(0, int(prompt_tokens or 0)) * in_rate
         + max(0, int(completion_tokens or 0)) * out_rate) / 1000.0, 8)


# ---------------------------------------------------------------------------
# Budget caps: task-level (before each LLM call) + daily/global (per day).
# ---------------------------------------------------------------------------

@dataclass
class BudgetDecision:
    """Result of a pre-call task-budget check."""
    task_id: str
    spend_usd: float
    cap_usd: float
    estimated_next_usd: float
    exceeded: bool
    model: str = ""

    @property
    def remaining_usd(self) -> float:
        return max(0.0, self.cap_usd - self.spend_usd)


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw in (None, ""):
        return default
    try:
        return float(raw)
    except (TypeError, ValueError):
        logger.warning("%s=%r is not a number; using %s", name, raw, default)
        return default


def task_cost_cap_usd() -> float:
    cap = _env_float(TASK_CAP_ENV, DEFAULT_TASK_CAP_USD)
    if cap < 0:
        logger.warning("%s=%s is negative; treating as disabled", TASK_CAP_ENV, cap)
        return 0.0
    if cap == 0:
        logger.warning("%s=0: per-task cost cap is DISABLED", TASK_CAP_ENV)
    return cap


def daily_cost_cap_usd() -> float:
    cap = _env_float(DAILY_CAP_ENV, DEFAULT_DAILY_CAP_USD)
    if cap < 0:
        logger.warning("%s=%s is negative; treating as disabled", DAILY_CAP_ENV, cap)
        return 0.0
    if cap == 0:
        logger.warning("%s=0: daily cost cap is DISABLED", DAILY_CAP_ENV)
    return cap


def check_task_budget(
    task_id: str, *, model: str = "", prompt_tokens: int = 0,
    completion_tokens: int = 0, since: float = 0.0,
    cap_usd: Optional[float] = None,
) -> BudgetDecision:
    """Check BEFORE an LLM call whether the task can afford the next call.

    ``spend + estimated_next > cap`` => exceeded. A cap of 0 disables the
    check. ``cap_usd`` lets a task carry its own override in its checkpoint
    metadata; when absent the configurable default applies. The estimate uses
    the local table; unknown models estimate 0.0 and are still tracked by real
    token usage once the call completes.
    """
    cap = task_cost_cap_usd() if cap_usd is None else float(cap_usd)
    spend = task_spend(task_id, since=since)
    est = estimate_call_cost_usd(model, prompt_tokens, completion_tokens)
    exceeded = bool(cap > 0 and spend + est > cap)
    return BudgetDecision(
        task_id=task_id, spend_usd=spend, cap_usd=cap,
        estimated_next_usd=est, exceeded=exceeded, model=model,
    )


def daily_spend(*, now: Optional[float] = None,
                log_path: Optional[Path] = None) -> float:
    """Sum today's cost from the JSONL ledger (fallback: memory buffer).

    The ledger file may have an open write handle; flush it first so the
    just-completed call is visible to the daily gate. Only entries whose
    ``timestamp`` falls on the same local calendar day as ``now`` count.
    """
    path = log_path if log_path is not None else _get_log_path()
    today = datetime.fromtimestamp(now if now is not None else time.time()).date()
    total = 0.0
    saw_file = False
    if path is not None:
        try:
            with _LOCK:
                if _LOG_FH is not None and not _LOG_FH.closed:
                    _LOG_FH.flush()
            text = Path(path).read_text(encoding="utf-8")
            saw_file = True
            for line in text.splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                    ts = float(rec.get("timestamp") or 0)
                    if datetime.fromtimestamp(ts).date() == today:
                        total += float(rec.get("cost_usd") or 0.0)
                except (ValueError, TypeError, OSError):
                    continue
        except OSError:
            saw_file = False
    if not saw_file:
        # No on-disk ledger yet: use whatever the in-memory ring has.
        with _LOCK:
            for e in _BUFFER:
                try:
                    if datetime.fromtimestamp(e.timestamp).date() == today:
                        total += float(e.cost_usd or 0.0)
                except (ValueError, TypeError, OSError):
                    continue
    return round(total, 8)


@dataclass
class DailyBudgetStatus:
    spend_usd: float
    cap_usd: float

    @property
    def ratio(self) -> float:
        return (self.spend_usd / self.cap_usd) if self.cap_usd > 0 else 0.0

    @property
    def warn(self) -> bool:
        return self.cap_usd > 0 and self.ratio >= DAILY_WARN_RATIO

    @property
    def exceeded(self) -> bool:
        return self.cap_usd > 0 and self.spend_usd >= self.cap_usd


def daily_budget_status(*, now: Optional[float] = None,
                        log_path: Optional[Path] = None) -> DailyBudgetStatus:
    return DailyBudgetStatus(
        spend_usd=daily_spend(now=now, log_path=log_path),
        cap_usd=daily_cost_cap_usd(),
    )


def enforce_daily_budget(*, now: Optional[float] = None,
                         log_path: Optional[Path] = None) -> DailyBudgetStatus:
    """Warn at 80%, raise :class:`DailyBudgetExceeded` at 100%.

    Called once at task submission — not per call — so a long-but-cheap task
    already in flight is never cut off mid-work by a global aggregate.
    """
    status = daily_budget_status(now=now, log_path=log_path)
    if status.exceeded:
        raise DailyBudgetExceeded(status.spend_usd, status.cap_usd)
    if status.warn:
        logger.warning(
            "daily cost budget at %.0f%% ($%.4f / $%.4f)",
            status.ratio * 100, status.spend_usd, status.cap_usd)
    return status


def budget_input_callback(kwargs: Dict[str, Any]) -> None:
    """litellm ``input_callback``: refuse a call that would breach a task cap.

    Registered by :func:`install_cost_callbacks`. This is the "check BEFORE
    each LLM call" hook — ``kwargs`` carries the request's messages and the
    litellm metadata (including ``task_id``) stamped by the provider layer.
    """
    try:
        task_id = _task_id_for(kwargs)
        if not task_id:
            return
        model = str(kwargs.get("model") or "")
        # Estimate the next prompt from the messages litellm is about to send.
        prompt_chars = 0
        messages = kwargs.get("messages") or []
        if isinstance(messages, (list, tuple)):
            for m in messages:
                if isinstance(m, dict):
                    prompt_chars += estimate_tokens(m.get("content"))
        decision = check_task_budget(task_id, model=model,
                                     prompt_tokens=prompt_chars)
        if decision.exceeded:
            raise BudgetExceeded(task_id, decision.spend_usd,
                                 decision.cap_usd,
                                 estimated_next_usd=decision.estimated_next_usd)
    except BudgetExceeded:
        raise  # the guard's own verdict must propagate
    except Exception as exc:  # noqa: BLE001 - a guard probe must never break a call
        logger.debug("budget input callback failed (non-fatal): %s", exc)


def record_entry(
    model: str,
    prompt_tokens: int = 0,
    completion_tokens: int = 0,
    cost_usd: float = 0.0,
    *,
    provider: str = "unknown",
    duration_ms: int = 0,
    call_id: str = "",
) -> CostEntry:
    """Record one LLM call in the ledger (buffer + JSONL).

    The litellm path had a callback; providers that do not go through litellm
    (local models, the scripted provider used by ``kairos demo``) had no way to
    appear in the cost dashboard at all, so their calls were invisible. This is
    that entry point: pass the real numbers when you have them, or 0.0 when the
    call genuinely costs nothing (e.g. a local model).
    """
    pt = int(prompt_tokens or 0)
    ct = int(completion_tokens or 0)
    # Mode B: when the caller has no price (the honest 0.0 default), consult
    # the local table before falling back to 0.0 + a one-time warning.
    resolved_cost = compute_cost_usd(model, pt, ct,
                                     known_cost=float(cost_usd or 0.0))
    entry = CostEntry(
        timestamp=time.time(),
        model=str(model),
        provider=str(provider),
        prompt_tokens=pt,
        completion_tokens=ct,
        cost_usd=resolved_cost,
        duration_ms=int(duration_ms or 0),
        call_id=str(call_id or ""),
        task_id=current_task_id(),
        project_id=_current_project_id(),
        trace_id=current_trace_id(),
    )
    with _LOCK:
        _BUFFER.append(entry)
        try:
            path = _get_log_path()
            if path is not None:
                global _LOG_FH
                # The handle check, the open, the write and the flush all live
                # INSIDE the lock. They used to sit outside it, so two threads
                # could open the file twice (the first handle leaked) and a
                # concurrent set_log_path could close the handle mid-write —
                # the ValueError was swallowed and the ledger silently lost
                # rows for a product whose headline feature is an auditable
                # cost ledger.
                if _LOG_FH is None or _LOG_FH.closed:
                    _LOG_FH = open(path, "a", encoding="utf-8")
                _LOG_FH.write(json.dumps(asdict(entry)) + "\n")
                _LOG_FH.flush()
        except Exception as exc:  # never break a call because the ledger failed
            logger.debug("cost log write failed: %s", exc)
    try:
        # Every ledger entry is also one Prometheus observation, so the
        # cost dashboard and /metrics agree without a second writer.
        from kairos import metrics as _metrics

        _metrics.record_cost_usd(resolved_cost, model=str(model),
                                 provider=str(provider))
    except Exception:  # noqa: BLE001 - observability must never break the call
        logger.debug("cost metric export failed", exc_info=True)
    return entry


def litellm_cost_callback(
    kwargs: Dict[str, Any],
    completion_response: Any,
    start_time: float,
    end_time: float,
) -> None:
    """litellm ``success_callback`` hook.

    The signature is fixed by litellm: every LLM call passes
    these 4 args. We extract model + token usage + cost from
    the response and record a CostEntry.

    Cost computation: litellm computes ``cost_usd`` from its
    price table and sets it on the response object as
    ``_hidden_params["response_cost"]`` (litellm 1.40+). For
    older versions the field is missing; we fall back to 0.0.
    """
    try:
        # Model name
        model = kwargs.get("model", "unknown")
        # Provider inference: explicit prefix like "anthropic/..."
        # → "anthropic"; bare names like "gpt-4o" map to "openai";
        # unknown names map to "unknown".
        if "/" in model:
            provider = model.split("/", 1)[0]
        elif model.startswith(("gpt-", "o1-", "o3-", "o4-", "text-embedding")):
            provider = "openai"
        elif model.startswith(("claude-", "claude_")):
            provider = "anthropic"
        elif model.startswith("gemini-"):
            provider = "google"
        elif model.startswith("mistral-"):
            provider = "mistral"
        elif model.startswith("command"):
            provider = "cohere"
        else:
            provider = "unknown"
        # Token usage — already extracted by litellm
        usage = getattr(completion_response, "usage", None) or {}
        prompt_tokens = int(getattr(usage, "prompt_tokens", 0) or 0)
        completion_tokens = int(getattr(usage, "completion_tokens", 0) or 0)
        # Cost — litellm's own price table first (mode A), then our local
        # JSON table (mode B), then an honest 0.0 + one-time warning.
        known_cost = 0.0
        hidden = getattr(completion_response, "_hidden_params", None) or {}
        if "response_cost" in hidden:
            try:
                known_cost = float(hidden["response_cost"])
            except (TypeError, ValueError):
                known_cost = 0.0
        cost_usd = compute_cost_usd(model, prompt_tokens, completion_tokens,
                                    known_cost=known_cost)
        # Build the entry
        entry = CostEntry(
            timestamp=time.time(),
            model=str(model),
            provider=provider,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
                cost_usd=cost_usd,
                duration_ms=int((end_time - start_time) * 1000),
                task_id=_task_id_for(kwargs),
                project_id=_current_project_id(),
            )
        # In-memory ring buffer + JSONL disk sink. The sink's handle
        # check/open/write/flush is inside the same lock record_entry uses —
        # outside it, a callback racing another writer could open the handle
        # twice or write on a handle set_log_path had just closed.
        with _LOCK:
            _BUFFER.append(entry)
            try:
                path = _get_log_path()
                if path is not None:
                    global _LOG_FH
                    if _LOG_FH is None or _LOG_FH.closed:
                        _LOG_FH = open(path, "a", encoding="utf-8")
                    _LOG_FH.write(json.dumps(asdict(entry)) + "\n")
                    _LOG_FH.flush()
            except Exception as exc:
                logger.debug("cost log write failed: %s", exc)
        # OTel: tag the active span (if any) with the cost. This
        # way the cost is visible in the Langfuse / OTel UI
        # alongside the trace.
        try:
            from kairos.observability import get_default_tracer
            tracer = get_default_tracer()
            if tracer._otel_tracer is not None and tracer._otel_tracer:
                # In OTel mode the cost is attached to the active
                # current span via set_attribute on the context
                # token. We don't have direct access here, so we
                # emit a fresh no-op span attribute via the
                # current span. This is best-effort.
                from opentelemetry import trace as _trace
                span = _trace.get_current_span()
                if span and span.is_recording():
                    span.set_attribute("gen_ai.usage.cost", cost_usd)
        except Exception as exc:
            # Best-effort OTel span tag: the cost is already in the ledger
            # above; failing to also tag the active span must not break the
            # call. Debug to match the neighbouring best-effort sinks.
            logger.debug("cost callback: otel span tag failed (non-fatal): %s",
                         exc)
    except Exception as exc:
        # NEVER let a cost-tracking error break the LLM call.
        logger.debug("cost callback failed (non-fatal): %s", exc)


def install_cost_callbacks() -> int:
    """Register ``litellm_cost_callback`` with litellm.

    Returns the number of callbacks installed (1 on success, 0
    if litellm isn't installed). Idempotent: safe to call
    multiple times.
    """
    try:
        import litellm  # type: ignore
    except ImportError:
        logger.debug("litellm not installed; cost callbacks disabled")
        return 0
    installed = False
    # Idempotency check
    success = list(getattr(litellm, "success_callback", []))
    if litellm_cost_callback not in success:
        success.append(litellm_cost_callback)
        litellm.success_callback = success
        installed = True
    # P0-1: the pre-call budget guard goes on litellm's input_callback so the
    # cap is enforced BEFORE the request is sent, not only recorded after.
    inputs = list(getattr(litellm, "input_callback", []))
    if budget_input_callback not in inputs:
        inputs.append(budget_input_callback)
        litellm.input_callback = inputs
        installed = True
    return 1 if installed or litellm_cost_callback in success else 0


# ---------------------------------------------------------------------------
# Cost aggregation helpers
# ---------------------------------------------------------------------------


def cost_by_model() -> Dict[str, Dict[str, Any]]:
    """Aggregate the in-memory cost buffer by model.

    Returns ``{model: {calls, prompt_tokens, completion_tokens,
    cost_usd, avg_duration_ms}}`` for quick dashboard rendering.
    """
    with _LOCK:
        by_model: Dict[str, Dict[str, Any]] = {}
        for e in _BUFFER:
            slot = by_model.setdefault(e.model, {
                "calls": 0, "prompt_tokens": 0, "completion_tokens": 0,
                "cost_usd": 0.0, "total_duration_ms": 0,
            })
            slot["calls"] += 1
            slot["prompt_tokens"] += e.prompt_tokens
            slot["completion_tokens"] += e.completion_tokens
            slot["cost_usd"] += e.cost_usd
            slot["total_duration_ms"] += e.duration_ms
        # Compute averages
        for v in by_model.values():
            n = v["calls"] or 1
            v["avg_duration_ms"] = v["total_duration_ms"] // n
            del v["total_duration_ms"]
        return by_model


def cost_summary() -> Dict[str, Any]:
    """Return a one-shot summary suitable for a dashboard."""
    with _LOCK:
        total = sum(e.cost_usd for e in _BUFFER)
        n = len(_BUFFER)
        if n == 0:
            return {"calls": 0, "cost_usd": 0.0, "models": {}}
    return {
        "calls": n,
        "cost_usd": total,
        "models": cost_by_model(),
    }
