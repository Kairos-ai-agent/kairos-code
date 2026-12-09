"""KairosAgent - Base class for all agents in the system."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from enum import Enum
from pathlib import Path
from typing import Any, Dict, List, Optional

from pydantic import BaseModel

from kairos.agents.identity import KAIROS_IDENTITY
from kairos.context_governor import (  # noqa: F401
    DEFAULT_KEEP_RECENT_TOOL_RESULTS,
    shrink_for_overflow,
)
from kairos.core.message_bus import Message, MessageBus  # noqa: F401
from kairos.llm.base import LLMConfig, LLMMessage
from kairos.llm.errors import is_context_length_error  # noqa: F401
from kairos.llm.provider_registry import create_provider
from kairos.sentinel import get_sentinel
from kairos.turn_outcome import TIMEOUT_MARKER  # noqa: F401
from kairos.tools.base import ToolResult, failure_kind_of  # noqa: F401
from kairos.taint import (
    TaintTracker,
    current_tracker,
)
from kairos.voice_text import VOICE_REPLY_DIRECTIVE  # noqa: F401

logger = logging.getLogger(__name__)

# The closing sentence a model owes but never writes when it spends every turn
# on tool calls. Sent as the final user turn of a tools-OFF completion, so a
# chat can end with a real summary instead of a tool list or a blank bubble.
# See KairosAgent._chat_wrapup_summary.
CHAT_WRAPUP_DIRECTIVE = (
    "现在请收尾。你上面几轮只是在调用工具，还没有写给用户的话。\n"
    "不要再调用任何工具，直接用一段话总结（2-4 句中文，纯文字，"
    "不要 Markdown、不要代码块）：\n"
    "1) 你做了什么、结果是什么；\n"
    "2) 改了或新建了哪些文件（写出文件名）；\n"
    "3) 有没有没做完的部分，以及卡在哪、证据是什么。\n"
    "只描述已经真实发生的事，不要编造。如果其实什么都没做成，"
    "就用一句话说清楚卡在哪里。\n"
    "不要用「需要你确认」「需要你在下一轮让我动手」这类话收尾——"
    "用户的指令就是授权，你要么报产出，要么报带证据的真实阻塞。"
)

# The chat loop used to end the moment its turn cap ran out: an agent still in
# the middle of a read-everything investigation would stop with a wrap-up and a
# request for approval instead of finishing the job (the 10-step screenshot is
# exactly the Coder's MAX_CHAT_TURNS=10 budget running dry). When the budget
# runs out while the model is still calling tools, the loop now restarts the
# budget -- a "continuation" -- up to this many times. The memory is NOT reset,
# so the work continues on the same context. Bounded so a runaway loop still
# terminates, and telemetered on ``agent.progress`` so it is never a silent
# limit. Deliberately separate from MAX_CHAT_TURNS: that is what the user sees,
# this is only how many times the internal loop may extend it.
MAX_CHAT_CONTINUATIONS = 3

# A run that keeps producing real side effects does not spend the budget
# above: it is working, not spinning. It gets these extra segments instead,
# so the limit stays on the internal loop and never on the work the user
# asked for. Bounded all the same -- an endless writer still has to stop.
MAX_PRODUCTIVE_CONTINUATIONS = 6


def _chat_total_budget_s() -> float:
    """R4: one whole ``chat()`` turn's wall-clock budget (0 = unlimited).

    Only a *single* LLM call used to be bounded (60s / 45s retry budget).
    A chat turn can spend MAX_CHAT_TURNS tool rounds, each with a 60s
    terminal command, plus continuation segments and reasoning-only retries
    -- so one request could run for many minutes while the browser had
    already given up. 240s leaves the outer API deadline (300s) room to
    publish a terminal event if this graceful stop somehow fails.
    Override with ``KAIROS_CHAT_TOTAL_BUDGET_S``; 0/negative disables it.

    P1: a turn executed by the durable task lane (``kairos.chat_tasks``)
    has no HTTP socket to time out, so this ceiling is disabled for it via a
    context var. Stall detection there is *progress based*, not clock based;
    the legacy synchronous /chat lane keeps this exact 240s behaviour.
    """
    try:
        from kairos.chat_tasks import TASK_LANE
        if TASK_LANE.get():
            return 0.0
    except Exception:  # noqa: BLE001 - the guard must never break a chat
        logger.debug("chat task lane probe failed; using wall-clock budget",
                     exc_info=True)
    raw = os.environ.get("KAIROS_CHAT_TOTAL_BUDGET_S")
    try:
        seconds = float(raw) if raw not in (None, "") else 240.0
    except (TypeError, ValueError):
        return 240.0
    return 0.0 if seconds <= 0 else seconds


from kairos.agents.agent_parts.context import AgentContextMixin
from kairos.agents.agent_parts.progress import (  # noqa: F401
    _READ_ONLY_VERBS,
    _SHELL_TOOLS,
    _WRITE_MARKERS,
    ACT_EXECUTION_NUDGE,
    FOLLOW_THROUGH_MARKERS,
    FOLLOW_THROUGH_NUDGE,
    FOLLOW_THROUGH_PATTERN,
    MAX_FOLLOW_THROUGHS,
    NO_PROGRESS_NUDGE,
    NO_PROGRESS_NUDGE_TURNS,
    intent_requires_side_effect,
    intent_requires_tool,
    nudge_for_intent,
    _call_makes_progress,
    _promises_action,
    _terminal_command_is_read_only,
    _tool_makes_progress,
)
from kairos.agents.agent_parts.untrusted import (  # noqa: F401
    UNTRUSTED_CLOSE,
    UNTRUSTED_OPEN,
    UNTRUSTED_SYSTEM_RULE,
    _label_untrusted,
)

# Cap on any single text this module publishes to the bus. The chat page
# renders these messages verbatim as the agent's reply, so a small cap ships a
# half-sentence to the UI — 2000 did exactly that, and because the thread
# rehydrates from the stored rows, a refresh kept it cut for good. Keep a bound
# so a pathological multi-megabyte blob cannot be broadcast, but set it high
# enough that no real answer is ever touched: the longest genuine reply seen is
# ~5k chars, and the same bytes already reach the DB chunk by chunk through
# stream.chunk, so capping here saves nothing at all.
MAX_PUBLISHED_TEXT = 200_000

class AgentStatus(str, Enum):
    IDLE = "idle"
    THINKING = "thinking"
    ACTING = "acting"
    ERROR = "error"

class AgentTask(BaseModel):
    """A task assigned to an agent."""

    id: str
    title: str
    description: str
    context: Dict[str, Any] = {}
    status: str = "pending"
    result: Optional[str] = None
    # the cloud task-Harness-style output guardrail verdict. Populated by the
    # agent's run() when an output_guardrail is attached. Optional
    # so existing call sites that build AgentTask without it keep
    # working unchanged.
    guardrail: Optional[Dict[str, Any]] = None

class AgentState(BaseModel):
    """Observable state of an agent for the UI."""

    agent_id: str
    name: str
    role: str
    status: str = "idle"
    current_task: Optional[str] = None
    model: str = ""
    last_activity: float = 0.0
    message_count: int = 0
    # Granular progress so the UI can show "Turn 3/8 — using file_write"
    # without needing to parse message history.
    current_turn: int = 0
    total_turns: int = 0
    current_tool: Optional[str] = None

from kairos.agents.agent_parts.chat import AgentChatMixin
from kairos.agents.agent_parts.discipline import (  # noqa: F401
    LANGUAGE_DIRECTIVE,
    LANGUAGE_USER_ANCHOR,
    WORK_DISCIPLINE_DIRECTIVE,
    needs_language_anchor,
    output_style_directive,
)
from kairos.agents.agent_parts.llm import (  # noqa: F401
    AgentLLMMixin,
    publish_tool_call,
    screen_model_tool_call,
)
from kairos.agents.agent_parts.memory import AgentMemoryMixin
from kairos.agents.agent_parts.misc import AgentMiscMixin
from kairos.agents.agent_parts.run import AgentRunMixin
from kairos.agents.agent_parts.tools import REPEAT_CALL_NUDGE, AgentToolMixin  # noqa: F401


class KairosAgent(AgentRunMixin, AgentLLMMixin, AgentToolMixin, AgentMemoryMixin,
                  AgentChatMixin, AgentContextMixin, AgentMiscMixin):
    """Base agent with tool-calling loop.

    Each agent has:
    - A role (PM, Architect, Engineer, etc.)
    - An LLM provider (configurable per agent)
    - Access to tools (file edit, terminal, search, etc.)
    - Memory (conversation history)
    - Message bus connection for inter-agent communication
    """

    MAX_TOOL_TURNS = 8
    temperature: Optional[float] = None
    MAX_CHAT_TURNS = 5
    project_id: Optional[str] = None
    # Both loaders are OPTIONAL: they stay ``None`` when the agent has no
    # project dir, or when AGENTS.md / skills could not be read (construction
    # must not fail because of a missing file). Declared here so the type is
    # Optional rather than inferred from the first assignment.
    _agents_md_loader: Any
    _skills_loader: Any


    def __init__(
        self,
        agent_id: str,
        name: str,
        role: str,
        system_prompt: str,
        llm_config: LLMConfig,
        message_bus: MessageBus,
        tools: Optional[List[Any]] = None,
        project_dir: Optional[str] = None,
        output_guardrail: Optional[Any] = None,
        plan_tracker: Optional[Any] = None,
        taint: Optional[Any] = None,
        sentinel: Optional[Any] = None,
    ):
        self.agent_id = agent_id
        self.name = name
        self.role = role
        # The identity goes in front of every agent's prompt (Coder,
        # Reviewer, subagents) so no role has to remember to state it: the
        # model behind a relay may otherwise introduce itself as whatever it
        # was trained to say. See kairos/agents/identity.py.
        #
        # The work/report discipline rides in the same place, right after the
        # identity, so every role -- not just chat -- is told to act first,
        # back conclusions with tool output, and report without exaggerating.
        # See kairos/agents/agent_parts/discipline.py.
        _style = output_style_directive()
        _style_block = f"\n\n{_style}" if _style else ""
        self.system_prompt = (
            f"{KAIROS_IDENTITY}\n\n{WORK_DISCIPLINE_DIRECTIVE}\n\n{system_prompt}"
            f"{_style_block}\n\n{LANGUAGE_DIRECTIVE}"
            if system_prompt
            else f"{KAIROS_IDENTITY}\n\n{WORK_DISCIPLINE_DIRECTIVE}"
            f"{_style_block}\n\n{LANGUAGE_DIRECTIVE}"
        )
        self.message_bus = message_bus
        self.tools = tools or []

        # Provenance for this run, and the gate every tool call passes through.
        # A subagent is built inside a tool call, so it picks up the parent's
        # tracker from the context instead of starting untainted -- fan-out must
        # not be a way around the gate.
        self.taint = taint or current_tracker() or TaintTracker(origin=agent_id)
        self.sentinel = sentinel if sentinel is not None else get_sentinel()

        # LLM
        self._llm = create_provider(llm_config)
        self._llm_config = llm_config

        # Round 11: structured plan tracker (TodoWrite-style). If set,
        # the agent intercepts the ``write_todos`` tool call and
        # applies the diff to the plan instead of dispatching it as a
        # real tool. See kairos.loop.plan.Plan.
        self.plan_tracker = plan_tracker

        # State
        self.status = AgentStatus.IDLE
        self.current_task: Optional[AgentTask] = None
        # Live progress fields (read by .state below and updated each turn
        # so the WS heartbeat can push them out to the UI).
        self.current_turn: int = 0
        self.total_turns = 0
        self.current_tool: Optional[str] = None

        # Cumulative token usage for the current run (loop path). The
        # Coder/Reviewer ``run()`` issues several LLM calls per round; we fold
        # each response's ``usage`` in here so the loop can bill real provider
        # tokens instead of a char/4 estimate. Reset at the top of ``_run_impl``.
        self.last_usage: Dict[str, Any] = {}

        # Concurrency protection
        self._lock = asyncio.Lock()

        # Memory with token counting
        self._memory: List[LLMMessage] = []
        self._max_tokens = 80000  # Token budget when the window is unknown
        # The model's real window, when it is known: from config/env now, or
        # from the provider telling us in a rejection later. Compaction has to
        # fire *before* the request is rejected, and a fixed budget cannot do
        # that for a window nobody ever told it about. None = unchanged.
        self._context_window: Optional[int] = self._resolve_context_window()
        self._keep_recent = 4     # Always keep last N messages
        # Consecutive failed summarisation attempts. A transcript the provider
        # rejects will be rejected again next round — the prompt is the same
        # size — and each attempt costs a full LLM call, so a few in a row move
        # the agent to skipping the summary and letting the retention window do
        # the bounding instead of paying for a guaranteed failure forever.
        self._summarize_failures = 0
        # How many of the newest tool results stay verbatim when the request
        # is assembled. Older bodies are stubbed out (see
        # kairos.context_governor) — they cost tokens on every request and
        # have almost always been superseded by the agent's own summaries.
        self._keep_recent_tool_results = DEFAULT_KEEP_RECENT_TOOL_RESULTS

        # the cloud task-Harness-style retained reasoning: a running summary of
        # older conversation turns is kept alongside the raw recent
        # messages. The summary is regenerated every SUMMARIZE_EVERY_N
        # turns (or when memory would otherwise overflow). It is
        # injected into the system_prompt as a single "earlier context"
        # block so the model keeps long-term memory without us having
        # to fit every historical message into the context window.
        self._memory_summary: str = ""
        self._summarize_every_n: int = 8
        self._last_summarized_at_turn: int = 0

        # Message bus subscription
        self.message_bus.subscribe(agent_id, f"agent.{agent_id}")
        self.message_bus.subscribe(agent_id, "broadcast")

        # the cloud task-Harness-style project context: AGENTS.md augments the
        # hard-coded system_prompt at construction time. Skills are
        # loaded per task at _build_messages() because matching depends
        # on the current task context (keyword / tools / filename).
        # Both loaders are optional — if project_dir is None, the agent
        # behaves exactly as before.
        self._project_dir = Path(project_dir) if project_dir else None
        if self._project_dir is not None:
            try:
                from kairos.agents_md import AgentsMdLoader
                from kairos.skills import SkillsLoader
                self._agents_md_loader = AgentsMdLoader(
                    project_dir=self._project_dir,
                )
                self._skills_loader = SkillsLoader(
                    project_dir=self._project_dir,
                )
                self.system_prompt = (
                    self._agents_md_loader.merge_into_system_prompt(
                        self.system_prompt
                    )
                )
            except Exception as exc:
                # Don't fail agent construction if AGENTS.md or skills
                # can't be read — log and continue with the hard-coded
                # prompt.
                logger.warning(
                    "Failed to load AGENTS.md / skills for %s: %s",
                    self._project_dir, exc,
                )
                self._agents_md_loader = None
                self._skills_loader = None
        else:
            self._agents_md_loader = None
            self._skills_loader = None

        # R38.6 §34: self-improving style FTS5 memory — pull top-5
        # project-scoped memories into the system prompt so
        # the agent remembers past sessions without
        # re-asking the user. Lazy-loaded on first use.
        self._memory_kb = None
        if self._project_dir:
            try:
                from kairos.memory_kb import MemoryKB, project_storage_path
                # Build the KB unconditionally. A project with no memory file
                # yet reads as empty, which is correct; the old guard (only
                # build when the parent dir already existed) silently disabled
                # recall for every fresh project — the exact bug this fixes.
                # MemoryKB creates <project>/.kairos/ on first write.
                self._memory_kb = MemoryKB(
                    storage_path=project_storage_path(self._project_dir))
            except Exception as exc:
                # A path/lookup failure used to vanish at debug level and the
                # agent then had no cross-session memory with no trace. Warn.
                logger.warning(
                    "memory_kb init failed for project %s (cross-session "
                    "memory unavailable this run): %s",
                    self._project_dir, exc)
                self._memory_kb = None

        # Optional output guardrail (the cloud task-Harness-style hook). When
        # present, ``run()`` invokes it on the final result before
        # returning so a Reviewer agent (or a fast local check) can
        # flag the output. Stays None by default — enabling it costs
        # an extra LLM round-trip and not every project needs it.
        self._output_guardrail = output_guardrail

    @property
    def state(self) -> AgentState:
        return AgentState(
            agent_id=self.agent_id,
            name=self.name,
            role=self.role,
            status=self.status.value,
            current_task=self.current_task.title if self.current_task else None,
            model=self._llm_config.model,
            last_activity=time.time(),
            message_count=len(self._memory),
            current_turn=self.current_turn,
            total_turns=self.total_turns,
            current_tool=self.current_tool,
        )


    async def run(self, task: AgentTask, plan_mode: bool = False) -> str:
        """Main agent loop with tool-calling support.

        Flow: user task -> LLM -> tool_calls? -> execute tools -> LLM -> ... -> final answer

        When `plan_mode=True`, tools are NOT exposed on the first turn —
        the agent must respond with a plan in prose. This is used by the
        orchestrator to force a "plan first, then execute" workflow that
        the user can approve before code starts changing.
        """
        async with self._lock:
            return await self._run_impl(task, plan_mode=plan_mode)

    def _build_task_prompt(self, task: AgentTask) -> str:
        parts = [
            f"## Task: {task.title}",
            "",
            task.description,
        ]
        if task.context:
            parts.extend(["", "## Context", json.dumps(task.context, indent=2, ensure_ascii=False)])
        if self.tools:
            tool_names = [t.name for t in self.tools]
            parts.extend(["", f"## Available Tools: {', '.join(tool_names)}", "Use tools when needed to complete the task."])
        return "\n".join(parts)
