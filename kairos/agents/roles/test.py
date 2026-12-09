"""Test Reviewer — test coverage & quality focused.

Opt-in. Runs alongside the main Reviewer. Use this when you want
every Coder change to come with comprehensive tests.
"""
from __future__ import annotations

from kairos.core.message_bus import MessageBus
from kairos.llm.base import LLMConfig
from kairos.agents.roles.reviewer import Reviewer  # restored direct import (R38.6.4 __getattr__ shim removed — class base expression needs name in globals)
from kairos.prompts import load_prompt  # versioned prompt registry

SYSTEM_PROMPT = load_prompt("test")

class TestReviewer(Reviewer):
    """Specialist Reviewer focused on test coverage & quality."""

    MAX_TOOL_TURNS = 8
    MAX_CHAT_TURNS = 5

    def __init__(self, agent_id: str, llm_config: LLMConfig,
                 message_bus: MessageBus, **kwargs):
        kwargs.setdefault("system_prompt", SYSTEM_PROMPT)
        super().__init__(
            agent_id=agent_id,
            name="Test Reviewer",
            role="test_reviewer",
            llm_config=llm_config,
            message_bus=message_bus,
            **kwargs,
        )

