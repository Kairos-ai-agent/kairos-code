"""One scope for a turn that runs on behalf of an **external** conversation.

An IM entrance (personal WeChat, WeCom, the generic IM connector) hands the
agent text written by someone who is not the person at the keyboard.  Two
posture changes have to hold for the whole turn, and they live in two different
modules for good reasons:

* :func:`kairos.access_control.restrict_session` -- the machine-wide
  ``fullAccess`` switch must not be inherited by the stranger. Without it, an
  operator who turned the sandbox off for themselves hands the same reach to
  whoever holds the phone.
* :func:`kairos.approval_scope.restrict_session` -- the approval ladder must not
  fall back to a project's ``full-auto``, even if the gate was handed no project
  id.  The rung itself is the configured IM ladder
  (``KAIROS_IM_APPROVAL_MODE``, ``full-auto`` by default): refusing a database
  write is the read-only data policy's job, not this ladder's.

Both are ``contextvars`` scopes, so they follow the ``await`` chain and any task
spawned inside it, and concurrent turns on other entrances are unaffected. This
module exists so an entrance has **one** thing to call and cannot wire half the
posture by accident -- forgetting one of the two is exactly the bug that is
invisible in testing and fatal in production.
"""
from __future__ import annotations

import contextlib
from typing import Iterator

from kairos import access_control, approval_scope
from kairos.im_data_lock import im_data_lock


@contextlib.contextmanager
def im_session(source: str = "im") -> Iterator[None]:
    """Hold this turn to the IM posture: no full access, strictest approval,
    and the hard data-write lock.

    ``source`` is only used in the log lines, so "why did the bot refuse to
    write to D:/data" names the entrance that asked.

    The third scope (:class:`~kairos.im_data_lock.im_data_lock`) is the one
    that makes "external conversations may never modify a database" an
    *ability* rather than a policy: while it is held, the tool-dispatch
    allowlist refuses every process-executing tool, every unknown tool, every
    database/data-file write and every network-capable tool. It propagates
    along the ``await`` chain and into sub-tasks via ``contextvars``.
    """
    reason = f"{source or 'im'}-session"
    with access_control.restrict_session(reason):
        with approval_scope.restrict_session(reason):
            with im_data_lock():
                yield


__all__ = ["im_session"]
