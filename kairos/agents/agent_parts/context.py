"""Context-window accounting and overflow recovery.

Extracted from ``kairos/agents/base.py``. These four methods answer one
question -- *how much conversation may this request carry, and what happens when
the provider disagrees?* -- and they were interleaved with the tool loop, which
made the loop read as if the budget were part of its control flow.

The rule they encode is narrow on purpose:

* the budget is the smaller of the agent's own ``_max_tokens`` and the model's
  real window minus the room the answer needs;
* an **unknown** window changes nothing (the behaviour every install had before
  windows were configured);
* when a provider rejects a request as too long, believe the number it states
  (when it states one), halve the budget, and compact immediately instead of
  waiting for the periodic trigger -- the provider just told us our estimate was
  wrong, and the turns about to be dropped should leave their conclusions
  behind.

Every step is best-effort: recovery must never be the thing that kills the run.
"""
from __future__ import annotations

import logging
import os
from typing import Any, Dict, Optional

from kairos.core.message_bus import Message
from kairos.llm.errors import context_limit_of

logger = logging.getLogger(__name__)

__all__ = ["AgentContextMixin"]


class AgentContextMixin:
    """Mixed into :class:`kairos.agents.base.KairosAgent`.

    Relies on the host class for ``_llm_config``, ``_max_tokens``,
    ``_context_window``, ``last_usage``, ``agent_id``, ``message_bus``,
    ``current_turn``, ``_truncate_memory`` and ``_maybe_summarize_memory`` --
    all of which ``KairosAgent`` owns. Declared here for the same reason
    :mod:`kairos.agents.agent_parts.memory` declares its own: mypy cannot see
    an attribute assigned on a sibling mixin.
    """

    _llm_config: Any
    _max_tokens: int
    _context_window: Optional[int]
    last_usage: Dict[str, Any]
    agent_id: str
    message_bus: Any
    current_turn: int
    _truncate_memory: Any          # method on AgentMemoryMixin
    _maybe_summarize_memory: Any   # method on AgentMemoryMixin

    def _resolve_context_window(self) -> Optional[int]:
        """The model's real context window: config first, then the environment.

        None when nobody knows it, in which case the fixed budget stands and
        the behaviour is exactly what it was before this existed.
        """
        configured = getattr(self._llm_config, "context_window", None)
        if configured:
            try:
                return int(configured)
            except (TypeError, ValueError):
                logger.debug("context_window %r is not an int; ignoring",
                             configured)
        raw = os.environ.get("KAIROS_CONTEXT_WINDOW", "").strip()
        if raw.isdigit() and int(raw) > 0:
            return int(raw)
        return None

    def _context_budget(self) -> int:
        """Tokens this agent may carry into a request before compacting.

        The smaller of its own budget and the model's window minus the room the
        answer needs. An unknown window leaves the budget alone — the old
        behaviour, deliberately unchanged.
        """
        if not self._context_window:
            return self._max_tokens
        reserve = getattr(self._llm_config, "max_tokens", 0) or 8192
        return max(8000, min(self._max_tokens, self._context_window - int(reserve)))

    async def _recover_context_overflow(self, task: Any = None,
                                        exc: Optional[BaseException] = None) -> None:
        """React to a provider that rejected the request as too large.

        Called with the offending request already built. Two things happen:

        1. the token budget is halved (floor 8k) so ``_truncate_memory``
           drops more of the oldest turns from now on — the provider has
           told us our estimate was wrong, and this is the cheapest way to
           believe it;
        2. the running summary is regenerated immediately instead of waiting
           for the periodic trigger, so the turns that are about to be
           dropped leave their conclusions behind.

        Both steps are best-effort: recovery must never be the thing that
        kills the run.
        """
        before = self._max_tokens
        self._max_tokens = max(8000, self._max_tokens // 2)
        # If the provider named its window, believe it: that is the one number
        # that makes the next request fit instead of failing the same way again.
        stated = context_limit_of(exc) if exc is not None else None
        if stated and stated != self._context_window:
            self._context_window = stated
            logger.warning(
                "%s: the provider stated a %d-token context window — "
                "compacting against it from now on",
                self.agent_id, stated,
            )
        logger.warning(
            "%s: provider rejected the request as too long — compacting "
            "and retrying (budget %d → %d)",
            self.agent_id, before, self._max_tokens,
        )
        try:
            await self.message_bus.publish(Message(
                sender=self.agent_id,
                topic="agent.progress",
                content=(
                    "Context window exceeded — compacting the conversation "
                    "and retrying."
                ),
                msg_type="text",
                metadata={"task_id": getattr(task, "id", ""),
                          "reason": "context_overflow"},
            ))
        except Exception:
            logger.debug("overflow notice publish failed", exc_info=True)
        try:
            self._truncate_memory()
            await self._maybe_summarize_memory(self.current_turn or 1,
                                               force=True)
        except Exception as exc:  # noqa: BLE001
            logger.warning("%s: compaction during recovery failed: %s",
                           self.agent_id, exc)

    def _accumulate_usage(self, u: Dict[str, Any]) -> None:
        """Fold one LLM response's token ``usage`` into ``self.last_usage``.

        The tool loop may issue several LLM calls per round; summing them gives
        the round's real token total, so the cost ledger and the token-budget
        gate use provider figures instead of a char/4 estimate.
        """
        acc = self.last_usage
        pt = int(u.get("prompt_tokens") or 0)
        ct = int(u.get("completion_tokens") or 0)
        tt = int(u.get("total_tokens") or (pt + ct))
        acc["prompt_tokens"] = int(acc.get("prompt_tokens") or 0) + pt
        acc["completion_tokens"] = int(acc.get("completion_tokens") or 0) + ct
        acc["total_tokens"] = int(acc.get("total_tokens") or 0) + tt
