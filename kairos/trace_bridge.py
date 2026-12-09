"""Bridge the agent lifecycle to the durable trace recorder and metrics.

The recorder in ``kairos.tracing`` exists but had no production caller: the
trace viewer could only ever show an empty directory. This module provides a
single small entry point an agent can call at run start/finish, plus a tool
observer, so wiring stays in one place and agent code does not grow another
cross-cutting concern.

All operations are best-effort by design: telemetry must never break a user's
task. Failures are logged at debug level and swallowed.
"""
from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any, Dict, Optional

from kairos import metrics
from kairos.request_context import (
    current_prompt_role, current_prompt_version, current_trace_id,
)

if TYPE_CHECKING:  # pragma: no cover - typing only
    from kairos.tracing import TraceRecorder

logger = logging.getLogger(__name__)


class RunTrace:
    """One agent run's trace handle; safe to use as a context manager."""

    def __init__(self, *, agent_id: str = "", project_id: str = "",
                 session_id: str = "", enabled: bool = True):
        self.agent_id = agent_id
        self.project_id = project_id
        self.session_id = session_id
        self.enabled = enabled
        self._recorder: Optional["TraceRecorder"] = None
        self.turn = 0
        self.trace_id = current_trace_id()

    def __enter__(self) -> "RunTrace":
        if not self.enabled:
            return self
        try:
            from kairos.tracing import TraceRecorder

            self._recorder = TraceRecorder(
                agent_id=self.agent_id,
                project_id=self.project_id,
                session_id=self.session_id,
            )
            self._recorder.start_session(
                trace_id=self.trace_id,
                prompt_role=current_prompt_role(),
                prompt_version=current_prompt_version(),
            )
        except Exception as exc:  # noqa: BLE001 - telemetry is best effort
            logger.debug("trace recorder start failed: %s", exc)
            self._recorder = None
        return self

    def record_prompt(self, messages: list, **extra: Any) -> None:
        if self._recorder is None:
            return
        try:
            self._recorder.record_prompt(self.turn, list(messages), **extra)
        except Exception as exc:  # noqa: BLE001
            logger.debug("trace prompt failed: %s", exc)

    def record_completion(self, content: str = "", **extra: Any) -> None:
        if self._recorder is None:
            return
        try:
            self._recorder.record_completion(
                self.turn, content=content, **extra)
        except Exception as exc:  # noqa: BLE001
            logger.debug("trace completion failed: %s", exc)

    def record_tool(self, name: str, args: Dict[str, Any], *,
                    success: bool, error: str = "", output: str = "",
                    duration_ms: int = 0) -> None:
        """Record one tool call+result pair and the failure-rate metric."""
        outcome = "ok" if success else "error"
        metrics.record_tool_call(name, outcome)
        if self._recorder is None:
            return
        try:
            self._recorder.record_tool_call(self.turn, name, dict(args))
            self._recorder.record_tool_result(
                self.turn, name, output=output, success=success,
                error=error, duration_ms=duration_ms)
        except Exception as exc:  # noqa: BLE001
            logger.debug("trace tool failed: %s", exc)

    def record_blocked(self, name: str) -> None:
        """A tool call refused by the policy gate is neither ok nor a tool
        error — it has its own outcome so dashboards can see defence hits."""
        metrics.record_tool_call(name, "blocked")
        if self._recorder is None:
            return
        try:
            self._recorder.record_tool_call(
                self.turn, name, {}, extra={"blocked": True})
        except Exception as exc:  # noqa: BLE001
            logger.debug("trace blocked call failed: %s", exc)

    def next_turn(self) -> int:
        self.turn += 1
        return self.turn

    def __exit__(self, exc_type, exc, tb) -> None:
        if self._recorder is None:
            return
        try:
            self._recorder.end_session(
                error=str(exc) if exc is not None else "",
                trace_id=self.trace_id,
            )
        except Exception as close_exc:  # noqa: BLE001
            logger.debug("trace recorder end failed: %s", close_exc)
        finally:
            try:
                self._recorder.close()
            except Exception as close_exc:  # noqa: BLE001
                logger.debug("trace recorder close failed: %s", close_exc)
            self._recorder = None


__all__ = ["RunTrace"]
