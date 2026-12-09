"""Correlation identity for one agent request, shared across every layer.

A single user-visible task (HTTP request / durable chat task / IM message)
creates one ``trace_id``. It is carried in a ContextVar so the LLM wrapper,
tool dispatch, cost ledger, sentinel audit and trace recorder can all stamp
the same value WITHOUT importing each other (``kairos.task_lane`` already uses
this pattern for task ids).

The OTel tracer and the Prometheus recorder read from here automatically; no
call site needs to pass an id by hand. ``prompt_version`` travels the same way
so a regression can be attributed to the exact prompt that produced it.
"""
from __future__ import annotations

import uuid
from contextvars import ContextVar, Token
from typing import Iterator, Optional
from contextlib import contextmanager

TRACE_ID: ContextVar[str] = ContextVar("kairos_trace_id", default="")
PROMPT_VERSION: ContextVar[str] = ContextVar("kairos_prompt_version", default="")
PROMPT_ROLE: ContextVar[str] = ContextVar("kairos_prompt_role", default="")


def new_trace_id() -> str:
    """A short, URL-safe id for one request chain (32 hex chars)."""
    return uuid.uuid4().hex


def current_trace_id() -> str:
    return TRACE_ID.get() or ""


def bind_trace_id(trace_id: Optional[str] = None) -> Token:
    """Bind *trace_id* (or a fresh one) and return the reset token.

    Callers must restore with ``TRACE_ID.reset(token)`` at the end of the
    request; ``trace_scope()`` does this for the common case.
    """
    return TRACE_ID.set(trace_id or new_trace_id())


@contextmanager
def trace_scope(trace_id: Optional[str] = None) -> Iterator[str]:
    """Context manager that binds a trace id for the enclosed request."""
    token = bind_trace_id(trace_id)
    try:
        yield current_trace_id()
    finally:
        TRACE_ID.reset(token)


def current_prompt_version() -> str:
    return PROMPT_VERSION.get() or ""


def current_prompt_role() -> str:
    return PROMPT_ROLE.get() or ""


def bind_prompt(role: str, version: str) -> tuple[Token, Token]:
    """Bind (role, version) for the duration of an agent invocation."""
    return PROMPT_ROLE.set(role), PROMPT_VERSION.set(version)


def reset_prompt(tokens: tuple[Token, Token]) -> None:
    role_token, version_token = tokens
    PROMPT_VERSION.reset(version_token)
    PROMPT_ROLE.reset(role_token)


@contextmanager
def prompt_scope(role: str, version: Optional[str] = None) -> Iterator[str]:
    """Bind a role's prompt version; resolves current if *version* is None.

    Import is local so this module stays dependency-free at import time.
    """
    from kairos.prompts import current_version

    resolved = version or current_version(role)
    tokens = bind_prompt(role, resolved)
    try:
        yield resolved
    finally:
        reset_prompt(tokens)


__all__ = [
    "TRACE_ID", "PROMPT_VERSION", "PROMPT_ROLE",
    "new_trace_id", "current_trace_id", "bind_trace_id", "trace_scope",
    "current_prompt_version", "current_prompt_role", "bind_prompt",
    "reset_prompt", "prompt_scope",
]
