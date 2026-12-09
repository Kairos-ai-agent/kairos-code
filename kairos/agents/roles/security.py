"""Security Reviewer — OWASP Top 10 focused.

Opt-in specialist reviewer. Runs alongside the main Reviewer; its
score is weighted-averaged with the main Reviewer's score. Use this
when the project handles user input, secrets, or auth.
"""
from __future__ import annotations

# (Direct import of Reviewer is correct — R38.6.4 KairosAgent shim does not apply here)
from kairos.core.message_bus import MessageBus
from kairos.llm.base import LLMConfig
from kairos.agents.roles.reviewer import Reviewer
from kairos.prompts import load_prompt  # versioned prompt registry

SYSTEM_PROMPT = load_prompt("security")

class SecurityReviewer(Reviewer):
    """Specialist Reviewer focused on security."""

    MAX_TOOL_TURNS = 8  # tighter; security review is usually fast
    MAX_CHAT_TURNS = 5

    def __init__(self, agent_id: str, llm_config: LLMConfig,
                 message_bus: MessageBus, **kwargs):
        kwargs.setdefault("system_prompt", SYSTEM_PROMPT)
        super().__init__(
            agent_id=agent_id,
            name="Security Reviewer",
            role="security_reviewer",
            llm_config=llm_config,
            message_bus=message_bus,
            **kwargs,
        )

