"""Mixin AgentMiscMixin — split from kairos/agents/base.py."""
from __future__ import annotations

from typing import Optional


class AgentMiscMixin:
    def set_temperature(self, t: Optional[float]) -> None:
        """Override the per-call temperature for subsequent LLM calls.

        Pass None to revert to the provider default (LLMConfig.temperature).
        Used by the Coder loop to cool down the Coder across rounds —
        high creativity at the start (exploration), low near the end
        (conservative polish).
        """
        self.temperature = t
