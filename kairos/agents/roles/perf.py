"""Perf Reviewer — performance-focused specialist.

Opt-in. Runs alongside the main Reviewer; its score is weighted-averaged.
Use this for hot paths, DB-heavy code, or any project where perf is a
first-class concern.
"""
from __future__ import annotations

# (Direct import of Reviewer is correct — R38.6.4 KairosAgent shim does not apply here)
from kairos.core.message_bus import MessageBus
from kairos.llm.base import LLMConfig
from kairos.agents.roles.reviewer import Reviewer
from kairos.prompts import load_prompt  # versioned prompt registry

SYSTEM_PROMPT = load_prompt("perf")

class PerfReviewer(Reviewer):
    """Specialist Reviewer focused on performance."""

    MAX_TOOL_TURNS = 8
    MAX_CHAT_TURNS = 5

    def __init__(self, agent_id: str, llm_config: LLMConfig,
                 message_bus: MessageBus, **kwargs):
        kwargs.setdefault("system_prompt", SYSTEM_PROMPT)
        super().__init__(
            agent_id=agent_id,
            name="Perf Reviewer",
            role="perf_reviewer",
            llm_config=llm_config,
            message_bus=message_bus,
            **kwargs,
        )

