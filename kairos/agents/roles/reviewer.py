"""Reviewer — bug checker for the Coder's round.

R38.7: this used to be a four-dimension grader (correctness 40 / design 25 /
quality 20 / security 15, weighted score, mandatory test evidence, optional
ask-human, confidence calibration). The user's feedback: "reviewer agent
太复杂，改成简单的只检查代码是否存在bug即可". So the Reviewer now does one
thing — look for bugs — and reports a plain list.

Verdict shape the model must return:
    {"has_bugs": bool, "bugs": [{file, line, description, fix}], "summary": str}

The loop still needs an approve/score pair for its gates, so
``kairos.loop.reviewers.parse_review_verdict`` maps the simple shape onto the
internal verdict (no bugs → approve, score 100; each bug → reject, score
100-20n). Legacy rubric JSON is still accepted so old sessions/replays work.
"""

from __future__ import annotations

# R38.6.4 packaging: KairosAgent was moved to lazy __getattr__; with the
# syntax fixes in kairos/agents/base.py the direct import is safe again,
# and the direct import is required because class Reviewer(KairosAgent)
# below is evaluated at module load time (module-level __getattr__ cannot
# help a class-statement base expression).
from kairos.agents.base import KairosAgent
from kairos.core.message_bus import MessageBus
from kairos.llm.base import LLMConfig
from kairos.prompts import load_prompt  # versioned prompt registry

SYSTEM_PROMPT = load_prompt("reviewer")

class Reviewer(KairosAgent):
    """Read-mostly agent that grades Coder output each round."""

    # Tightened from 20 to 12: long turn budgets encourage the Reviewer
    # to explore instead of converge, and the orchestrator now has a
    # dedicated infra_failure_streak gate to catch "Reviewer ran out
    # of turns" cleanly. 12 still covers a typical read + diff + test
    # pass on a real codebase.
    MAX_TOOL_TURNS = 20
    MAX_CHAT_TURNS = 5

    def __init__(self, agent_id: str, llm_config: LLMConfig, message_bus: MessageBus,
                 **kwargs):
        kwargs.setdefault("system_prompt", SYSTEM_PROMPT)
        super().__init__(
            agent_id=agent_id,
            name="Reviewer",
            role="reviewer",
            llm_config=llm_config,
            message_bus=message_bus,
            **kwargs,
        )


# R38.6.4 packaging fallback removed: with the direct import above
# (kairos.agents.base.KairosAgent), this module no longer needs the
# lazy __getattr__ shim.
