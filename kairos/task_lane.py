"""Task-lane identity shared by the bus, the in-flight call registry and the
durable task service.

Kept in its own module so ``kairos.core.message_bus`` can read the current
task id without importing ``kairos.chat_tasks`` (which imports the bus) and
creating an import cycle.

A non-empty string is truthy, so ``live_calls._lane()``'s
``if TASK_LANE.get()`` keeps working unchanged; the value is now the actual
task id instead of a bare ``True``.
"""
from __future__ import annotations

from contextvars import ContextVar

TASK_LANE: ContextVar[str] = ContextVar("kairos_chat_task_lane", default="")


def current_task_id() -> str:
    """The id of the durable task owning this context, or ``""``."""
    return TASK_LANE.get() or ""


__all__ = ["TASK_LANE", "current_task_id"]
