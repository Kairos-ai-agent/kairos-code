"""Project-level **approval posture** for conversations the operator is not in.

The gap this module closes
--------------------------
``kairos.approval.DEFAULT_MODE`` is ``FULL_AUTO``, deliberately: the person at
the keyboard opted into an agent that writes files and runs commands without
asking.  That default is correct for the Web UI and the CLI, where the human
who sees the result is the human who asked for it.

It is wrong for the IM entrances (personal WeChat / WeCom / the generic IM
connector).  There, the text that reaches the agent was written by *whoever
holds the phone*, and a prompt injection in that text is one sentence away from
"run this command".  The same conversation also defaults to
``read_only_data`` and a wide read scope (see :mod:`kairos.data_guard` and
:mod:`kairos.read_scope`) -- both of which assume the *writer* is untrusted
while the *reader* is the owner.  The approval mode was the one knob in that
trio still left wide open.

What this module does, and what it refuses to do
------------------------------------------------
It writes ``approval_mode`` -- :func:`im_mode`, ``suggest`` by default and
whatever ``KAIROS_IM_APPROVAL_MODE`` asks for -- into an IM project's metadata
**when the project has no mode of its own**, and registers that mode with the
gate for that project only (:meth:`kairos.sentinel.Sentinel.set_project_mode`).

That mode is about *being asked*, not about *being allowed*.  Refusing a
database write, a credential read, or a ``DENY`` from the operator's own policy
is decided by the hard rules and never consults this ladder -- see
:func:`kairos.data_guard.deny_reason_for_command` for the one that matters most
here: an IM project is ``read_only_data`` by default, so every
``INSERT``/``UPDATE``/``DELETE`` is refused outright whether the ladder is
``suggest`` or ``full-auto``.

It is a **default, not a decision**, exactly like
:func:`kairos.read_scope.mark_im_project`: a mode already on record -- an
operator who deliberately loosened one project, or the settings API -- is left
alone, and the fact is logged.  A blind overwrite would undo the operator's
choice one message later, which is the failure mode that makes people stop
trusting defaults.

Where the mode lives
--------------------
``project.metadata["approval_mode"]`` -- the same key the settings endpoint
(``PUT /api/projects/{id}/approval``) and the attach path already read, so there
is one home and no second source of truth.  The projects table has no column for
it, so like every other value in that dict it does not survive a restart; that
is why every IM entrance calls :func:`mark_im_project` on **each** inbound
message rather than only at creation.  The cost is one dict write per turn; the
benefit is that a restart cannot silently leave an IM bot on ``full-auto``.

It is also not a sandbox.  ``suggest`` only makes the gate *ask*; the tools that
actually contain an IM turn are the session-wide ``fullAccess`` veto
(:func:`kairos.access_control.restrict_session`) and the per-tool path
resolution behind it.  The two are wired together by each entrance, not by this
module.
"""
from __future__ import annotations

import contextlib
import contextvars
import logging
import os
from typing import Any, Iterator, Optional

from kairos.approval import ApprovalMode, effective_mode

logger = logging.getLogger("kairos.approval_scope")

#: The mode an IM turn runs in when the operator has not said otherwise.
#:
#: An IM conversation is not the operator's own terminal: the text was written
#: by whoever holds the phone, and a sentence of prompt injection in it is one
#: step away from "run this command". The old ``FULL_AUTO`` default argued that
#: the ladder was not a real defence because the hard rules (data_guard, the
#: sentinel credential / taint rules, the shell red lines) did the refusing.
#: That premise no longer holds as a reason to stay loose: the ladder is the
#: only layer that asks a human before a *novel* action, and the hard rules are
#: deliberately narrow (they cannot know that "delete that folder" is wrong).
#: So an external conversation starts on the strict ladder. An operator who
#: runs a private bot and wants the old silence can opt back in explicitly with
#: ``KAIROS_IM_APPROVAL_MODE=full-auto``; a typo still resolves to ``suggest``.
IM_MODE = ApprovalMode.SUGGEST

#: The strict preset, kept named so the docs and the tests can point at "the
#: strict ladder" instead of a literal. It is now also :data:`IM_MODE`.
STRICT_MODE = ApprovalMode.SUGGEST

#: Env override for the IM ladder: ``suggest`` / ``edit`` / ``full-auto``.
#: Unset keeps :data:`IM_MODE`; a value that does not parse falls back to
#: ``suggest`` (the strict preset), so a typo tightens rather than loosens.
MODE_ENV = "KAIROS_IM_APPROVAL_MODE"

#: Metadata key the orchestrator already reads when it wires a project's gate.
MODE_KEY = "approval_mode"

#: The ceiling an IM turn runs under. Set for the duration of the turn, so the
#: ladder cannot consult a project's looser mode even if the gate was handed the
#: wrong (or no) project id.
_SESSION_CEILING: "contextvars.ContextVar[Optional[ApprovalMode]]" = (
    contextvars.ContextVar("kairos_approval_session_ceiling", default=None))


def session_ceiling() -> Optional[ApprovalMode]:
    """The approval ceiling in force for this turn, or ``None``."""
    return _SESSION_CEILING.get()


def im_mode() -> ApprovalMode:
    """The ladder an IM turn should run at: env override, else :data:`IM_MODE`.

    Read once per turn (not cached) so changing the env and restarting -- or a
    test monkeypatching it -- is enough; there is no second source of truth to
    keep in sync with the project metadata written by
    :func:`mark_im_project`.
    """
    raw = (os.environ.get(MODE_ENV) or "").strip()
    if not raw:
        return IM_MODE
    return ApprovalMode.parse(raw)


@contextlib.contextmanager
def restrict_session(reason: str = "im",
                     ceiling: Optional[ApprovalMode] = None) -> Iterator[None]:
    """Hold this turn to ``ceiling`` (or stricter) regardless of project mode.

    ``ceiling`` defaults to :func:`im_mode` -- the configured IM ladder -- so an
    entrance opens one scope and cannot accidentally pick a different rung than
    the one :func:`mark_im_project` recorded for the project.

    Read by :meth:`kairos.sentinel.Sentinel.project_mode`, which takes the
    stricter of the project's mode and this ceiling. Nesting keeps the strictest
    ceiling seen so far and restores it on exit.
    """
    if ceiling is None:
        ceiling = im_mode()
    current = _SESSION_CEILING.get()
    chosen = ceiling if current is None else effective_mode(ceiling, current)
    token = _SESSION_CEILING.set(chosen or ceiling)
    try:
        yield
    finally:
        _SESSION_CEILING.reset(token)
    logger.debug("APPROVAL_SESSION_CEILING reason=%s ceiling=%s",
                 reason, chosen.value if chosen else "")


def _metadata(project: Any) -> Optional[dict]:
    """The project's metadata dict, or ``None`` when it has none.

    Test doubles and trimmed installs hand us objects without ``metadata``;
    that is not an error, it just means there is nowhere to record a default.
    """
    meta = getattr(project, "metadata", None)
    return meta if isinstance(meta, dict) else None


def stored_mode(project: Any) -> str:
    """The approval mode already on record for ``project``, or ``""``."""
    meta = _metadata(project)
    if meta is None:
        return ""
    value = meta.get(MODE_KEY)
    return str(value or "").strip()


def mark_im_project(project: Any, *, source: str = "im") -> str:
    """Give an IM project the configured default, unless it already has a mode.

    Returns the mode now in force for the project (:func:`im_mode` -- ``suggest``
    unless ``KAIROS_IM_APPROVAL_MODE`` says otherwise -- for a project that had
    none, the operator's value otherwise, ``""`` when the object cannot carry
    metadata).  Never raises: an approval default must not break a turn.
    """
    if project is None:
        return ""
    pid = str(getattr(project, "id", "") or "").strip()
    current = stored_mode(project)

    if current:
        # An explicit mode wins -- including a deliberately loosened one.  Say
        # so in the log, because "why is my IM bot still full-auto" has to have
        # an answer that is not "the default silently overrode you".
        logger.debug("APPROVAL_MARK_SKIPPED project=%s has explicit mode=%s "
                     "source=%s", pid or "<unknown>", current, source)
        _register(project, current, source=source)
        return current

    meta = _metadata(project)
    if meta is None:
        logger.debug("APPROVAL_MARK_SKIPPED project=%s carries no metadata",
                     pid or "<unknown>")
        return ""

    mode = im_mode().value
    meta[MODE_KEY] = mode
    _register(project, mode, source=source)
    logger.info("APPROVAL_MARKED_IM project=%s mode=%s source=%s",
                pid or "<unknown>", mode, source)
    return mode


def _register(project: Any, mode: str, *, source: str) -> None:
    """Point the gate at this project's mode, for this project only."""
    pid = str(getattr(project, "id", "") or "").strip()
    if not pid:
        return
    runtime = getattr(project, "runtime", None)
    if runtime is not None:
        try:
            runtime.approval_mode = mode
        except Exception:  # noqa: BLE001 - a test double may forbid attributes
            logger.debug("APPROVAL_RUNTIME_WRITE_FAILED project=%s", pid)
    try:
        from kairos.sentinel import get_sentinel

        get_sentinel().set_project_mode(pid, mode)
    except Exception:  # noqa: BLE001 - the gate is optional in trimmed installs
        logger.warning("APPROVAL_REGISTER_FAILED project=%s mode=%s source=%s",
                       pid, mode, source, exc_info=True)


__all__ = ["IM_MODE", "STRICT_MODE", "MODE_ENV", "MODE_KEY", "im_mode",
           "mark_im_project", "restrict_session", "session_ceiling",
           "stored_mode"]
