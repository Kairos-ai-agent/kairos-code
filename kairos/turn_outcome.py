"""Structured outcome of one finished chat turn.

A chat turn can end three ways that look identical to the caller — a real
reply, a turn budget spent mid-work, and a model that returned nothing —
yet they must not share a fate: only the first is a delivery.

Before this module the only signal was the reply *text*. Every consumer
matched its own copy of the string, so a turn that ran out of its budget
was recorded as **succeeded** with ``[chat timed out after 600s on turn
7/10]`` as the task's "result", and an empty model reply was recorded as
succeeded with a "please retry" hint. Durable tasks then stopped looking
like failures: the user saw a finished task with the work still open.

The two markers below are the single source of truth. The agent builds
its timeout line from :data:`TIMEOUT_MARKER`, the route builds its
empty-reply line from :data:`EMPTY_REPLY_MARKER`, and
:func:`classify_reply` maps a final reply to OK / TIMEOUT / EMPTY_REPLY
without any caller ever re-spelling a literal.
"""
from __future__ import annotations

#: The turn produced a real answer.
OK = "ok"
#: The turn's wall-clock budget ran out before the work did.
TIMEOUT = "timeout"
#: The model returned nothing usable (a reasoning model that only emitted
#: its reasoning channel, a truncated generation, an empty lane).
EMPTY_REPLY = "empty_reply"

#: Prefix of the agent's turn-timeout line (kairos/agents/base.py).
TIMEOUT_MARKER = "[chat timed out after "
#: Prefix of the route's no-content substitution (api/routes/projects.py).
EMPTY_REPLY_MARKER = "（通用车道没有返回内容）"


def classify_reply(reply: object) -> str:
    """Map a finished turn's reply to its outcome constant.

    A blank reply counts as :data:`EMPTY_REPLY`: both lane returns can
    produce one, and a turn that answered nothing is never a delivery
    regardless of which lane produced it.
    """
    text = str(reply or "").strip()
    if not text:
        return EMPTY_REPLY
    if text.startswith(TIMEOUT_MARKER):
        return TIMEOUT
    if text.startswith(EMPTY_REPLY_MARKER):
        return EMPTY_REPLY
    return OK


def is_delivery(outcome: object) -> bool:
    """Whether this outcome may be recorded as a completed turn."""
    return str(outcome or OK) == OK


__all__ = [
    "OK", "TIMEOUT", "EMPTY_REPLY",
    "TIMEOUT_MARKER", "EMPTY_REPLY_MARKER",
    "classify_reply", "is_delivery",
]