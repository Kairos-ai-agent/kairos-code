"""State machine for durable chat tasks.

Kept in ``kairos.core`` (and free of any ``kairos.chat_tasks`` import) so both
the service and the persistence mixin can validate a write without creating an
import cycle. Before this module existed the only guard was a ``TERMINAL`` check
inside ``pause()`` — anything that called ``update_chat_task`` directly could
put a succeeded row back into ``cancelled``.

The table is deliberately *permissive about the paths the code really uses*
(reconcile parks queued/running rows, a completed deliverable set turns a
paused row into succeeded, a failed row can be resumed) and strict about the
one invariant that matters: **a terminal row never becomes active again**.
"""
from __future__ import annotations

from typing import Dict, FrozenSet

QUEUED = "queued"
RUNNING = "running"
PAUSED = "paused"
#: A paused task handed off to a child turn. Terminal *as a task*.
RESUMED = "resumed"
SUCCEEDED = "succeeded"
FAILED = "failed"
CANCELLED = "cancelled"

ACTIVE_STATUSES = (QUEUED, RUNNING, PAUSED)
TERMINAL_STATUSES = (RESUMED, SUCCEEDED, FAILED, CANCELLED)
#: States ``resume()`` may start a fresh turn from.
RESUMABLE_STATUSES = (PAUSED, FAILED, CANCELLED)

ALLOWED_TRANSITIONS: Dict[str, FrozenSet[str]] = {
    QUEUED: frozenset({RUNNING, PAUSED, CANCELLED, FAILED, SUCCEEDED, RESUMED}),
    RUNNING: frozenset({PAUSED, CANCELLED, FAILED, SUCCEEDED, RESUMED}),
    PAUSED: frozenset({RESUMED, SUCCEEDED, CANCELLED, FAILED, RUNNING}),
    FAILED: frozenset({RESUMED}),
    CANCELLED: frozenset({RESUMED}),
    RESUMED: frozenset(),
    SUCCEEDED: frozenset(),
}


def is_valid_transition(old: str, new: str) -> bool:
    """Whether ``old -> new`` is a legal write.

    Re-writing the same status is always legal: the watchdog and the retry
    timer update ``heartbeat_at`` / ``checkpoint`` while explicitly stating the
    status they expect. Unknown *old* states are tolerated (rows written by an
    older build), unknown *new* states are not.
    """
    old, new = str(old or ""), str(new or "")
    if old == new:
        return True
    allowed = ALLOWED_TRANSITIONS.get(old)
    if allowed is None:
        # A row written by an older build (or an empty status) must be allowed
        # to be *parked or retired*, never revived into queued/running. The
        # previous version accepted any known target, which let a malformed
        # row become live work again.
        return new in (PAUSED, RESUMED, SUCCEEDED, FAILED, CANCELLED)
    return new in allowed


# ---------------------------------------------------------------------------
# Failure classification for the UI
# ---------------------------------------------------------------------------
#: Provider-level kinds that mean "a later attempt might work".
RETRYABLE_KINDS = frozenset({"network", "timeout", "rate_limit", "server"})
#: Kinds where the user has to change something (a key, a model name, a URL).
HUMAN_ACTION_KINDS = frozenset({
    "auth", "bad_request", "model_unknown", "not_found", "dead_endpoint",
    "budget", "unknown",
    # The model answered nothing: a reasoning model that emitted only its
    # reasoning channel, or a truncated generation. Re-running the same call
    # repeats the same silence, so the user has to look at the model config.
    "empty_reply",
    # A task chain spent its whole wall-clock budget (12h by default). A retry
    # re-enters the same expired chain and pauses again immediately, so this is
    # *manual*: the user splits the work or extends the deadline. It used to be
    # unlisted and therefore "terminal", which made the helper fall back to
    # "timeout" — and "timeout" is retryable, so the UI offered exactly the
    # retry this pause exists to prevent.
    "chain_deadline",
})


def failure_action(kind: str) -> str:
    """``retry`` / ``manual`` / ``terminal`` for one failure kind.

    ``unknown`` is *manual*, not terminal: the provider said something we could
    not classify, which is exactly when a person needs to read the error.
    """
    k = str(kind or "").lower()
    if k in RETRYABLE_KINDS:
        return "retry"
    if k in HUMAN_ACTION_KINDS:
        return "manual"
    return "terminal"


__all__ = [
    "QUEUED", "RUNNING", "PAUSED", "RESUMED", "SUCCEEDED", "FAILED",
    "CANCELLED", "ACTIVE_STATUSES", "TERMINAL_STATUSES",
    "RESUMABLE_STATUSES", "ALLOWED_TRANSITIONS", "is_valid_transition",
    "RETRYABLE_KINDS", "HUMAN_ACTION_KINDS", "failure_action",
]
