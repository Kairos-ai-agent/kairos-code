"""Coder — the universal the agentic CLI-style agent.

Goals vs. the agentic CLI:
- All of the agentic CLI's tools (grep, find, git, multi-edit, webfetch, ...)
- Streaming output by default
- Persistent cross-session memory via project_id + DB
- Hook system (later)
- Subagent fork (later)
- Multi-LLM: pick the model that best fits each task

Act-first: an execution request must produce real tool calls on the first
turn. Plans are written to todos silently, never into the chat reply. A plan
is produced only when the orchestrator explicitly enters plan mode.
"""

from __future__ import annotations

# R38.6.4 packaging: KairosAgent was moved to lazy __getattr__ due to a
# circular-import symptom seen during PyInstaller analysis; with the syntax
# fixes in kairos/agents/base.py the direct import is safe again, and the
# direct import is required because class Coder(KairosAgent) below is
# evaluated at module load time (module-level __getattr__ cannot help a
# class-statement base expression).
from kairos.agents.base import KairosAgent
from kairos.core.message_bus import MessageBus
from kairos.llm.base import LLMConfig
from kairos.prompts import load_prompt  # versioned prompt registry

SYSTEM_PROMPT = load_prompt("coder")

class Coder(KairosAgent):
    """Universal coding agent. Full tool access."""

    # R38.6.3: per the user's directive, no hard turn cap —
    # the agent should be able to do as many tool rounds as a
    # real task needs (read, plan, edit, test, fix, re-test,
    # repeat). The 200 ceiling is just a safety belt to catch
    # true infinite loops; in practice most tasks finish in
    # 10-20 rounds. Progress is surfaced via the message bus
    # (``agent.thinking`` events) for the Workbench progress
    # display — not as a hard "Turn X/200" cap in the chat UI.
    MAX_TOOL_TURNS = 200
    MAX_CHAT_TURNS = 10

    def __init__(self, agent_id: str, llm_config: LLMConfig, message_bus: MessageBus,
                 **kwargs):
        kwargs.setdefault("system_prompt", SYSTEM_PROMPT)
        super().__init__(
            agent_id=agent_id,
            name="Coder",
            role="coder",
            llm_config=llm_config,
            message_bus=message_bus,
            **kwargs,
        )



# R38.6.4 packaging fallback removed: with the direct import above
# (kairos.agents.base.KairosAgent), this module no longer needs the
# lazy __getattr__ shim — the class Coder(KairosAgent) statement now
# resolves at module load.
