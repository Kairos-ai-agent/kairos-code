"""Mixin OrchWiringMixin — split from kairos/core/orchestrator.py."""
from __future__ import annotations
import logging
import os
from pathlib import Path
from typing import (TYPE_CHECKING, Any, Callable, Dict, List, Optional)
from kairos.core.message_bus import MessageBus
from kairos.llm.model_router import ModelRouter

if TYPE_CHECKING:
    from kairos.agents.base import KairosAgent
    from kairos.core.orchestrator import Project

logger = logging.getLogger(__name__)


def _carry_chat_memory(previous: Any, new: Any) -> None:
    """Carry live chat context across a re-wire of the same agent.

    An MCP edit (or a settings change that touches the effective config)
    re-creates Coder/Reviewer with new tool objects. Before this handoff the
    fresh instance started with ``_memory = []`` and ``_memory_summary = ''``:
    the UI still showed the thread from the DB while the agent answered like
    a blank session. Only conversation state is moved; locks, tool state and
    the provider-bound prompt are intentionally rebuilt with the new agent.
    """
    if previous is None or new is None or previous is new:
        return
    old_memory = list(getattr(previous, "_memory", None) or [])
    old_summary = str(getattr(previous, "_memory_summary", "") or "")
    if not old_memory and not old_summary:
        return
    new._memory = old_memory
    if old_summary:
        new._memory_summary = old_summary
    new._summarize_failures = int(getattr(previous, "_summarize_failures", 0) or 0)
    new._last_summarized_at_turn = int(
        getattr(previous, "_last_summarized_at_turn", 0) or 0)
    logger.info(
        "chat memory carried across agent rewire: %s — %d turn(s), %d summary chars",
        getattr(new, "agent_id", "?"), len(old_memory), len(old_summary),
    )


_VALID_SPECIALISTS = {
    "security_reviewer", "perf_reviewer",
    "design_reviewer", "test_reviewer",
    "docs_reviewer", "refactor_reviewer",
}


class OrchWiringMixin:
    # Attributes contributed by the concrete ``Orchestrator`` (which inherits
    # this mixin). They are assigned in ``Orchestrator.__init__`` (or in a
    # sibling mixin), so mypy cannot see them on ``self`` here unless we
    # declare them.
    #
    # NOTE: a name declared here MUST carry the SAME type in every sibling
    # mixin that also declares it — mypy rejects a concrete class whose bases
    # disagree on an attribute's type.
    _projects: Dict[str, "Project"]
    _agents: Dict[str, "KairosAgent"]
    message_bus: MessageBus
    model_router: ModelRouter
    # Cache of the resolved specialist class per role name (``False`` marks a
    # role whose import failed, so the failure is not retried every turn).
    _SPECIALIST_CLASSES: Dict[str, Any]
    # Implemented by a sibling mixin and called from here.
    _load_yaml_prompts: Callable[[], Dict[str, str]]

    def _create_role_worktrees(self, work_dir: str):
        """Create per-role worktrees if `work_dir` is inside a git repo.

        Returns (coder_wt, reviewer_wt). Each is a Worktree or None.
        Raises on hard failure (git missing, malformed repo) — caller
        logs and continues.

        Set ``KAIROS_SKIP_WORKTREES=1`` to disable worktree isolation
        entirely (e.g. on machines where git checkout is pathologically
        slow due to antivirus scanning — a 100s checkout per worktree
        otherwise stalls backend startup).
        """
        if os.environ.get("KAIROS_SKIP_WORKTREES", "").strip().lower() \
                in ("1", "true", "yes", "on"):
            return (None, None)
        from kairos.worktree import WorktreeManager
        if not work_dir:
            return (None, None)
        try:
            mgr = WorktreeManager(repo_path=Path(work_dir))
        except Exception:
            # Not a git repo (or no git installed) — silently skip.
            return (None, None)
        if not mgr.is_ready_for_isolation():
            # No committed baseline, or uncommitted work in the tree. A worktree
            # would check out HEAD and leave the user's actual files behind, so
            # the agent would work in an empty box that contradicts reality --
            # and then keep asking the user which one is true. Work in place.
            logger.info(
                "worktrees skipped for %s: no committed baseline or dirty tree; "
                "agents will work directly in the work_dir", work_dir,
            )
            return (None, None)
        coder_wt = mgr.create(branch_name=WorktreeManager.unique_branch_name("coder"))
        reviewer_wt = mgr.create(branch_name=WorktreeManager.unique_branch_name("reviewer"))
        return (coder_wt, reviewer_wt)

    def _instantiate_specialists(self, project_id: str,
                                specialist_names: List[str]) -> List[Any]:
        """Create one agent instance per requested specialist role.

        Returns an empty list when the project has no specialist set
        configured, when the model router is offline, or when any
        specialist class fails to import. Specialists run alongside
        the main Reviewer; their scores are weighted-averaged.
        """
        if not specialist_names:
            return []
        out: List[Any] = []
        for name in specialist_names:
            if name not in _VALID_SPECIALISTS:
                continue
            cls = self._resolve_specialist_class(name)
            if cls is None:
                continue
            try:
                agent = self._make_agent(
                    project_id, name, cls,
                    self.model_router.get_provider_for_role(name),
                    [],
                    self.message_bus,
                    self._load_yaml_prompts(),
                )
                out.append(agent)
            except Exception:
                logger.exception("failed to create specialist %s", name)
        return out

    def _resolve_specialist_class(self, name: str):
        cached = self._SPECIALIST_CLASSES.get(name)
        if cached or cached is False:
            return cached or None
        # Annotated: each branch below binds a DIFFERENT reviewer class, and
        # without the annotation mypy fixes ``cls`` to the first branch's
        # type and rejects the rest.
        cls: Optional[type] = None
        try:
            if name == "security_reviewer":
                from kairos.agents.roles import SecurityReviewer
                cls = SecurityReviewer
            elif name == "perf_reviewer":
                from kairos.agents.roles import PerfReviewer
                cls = PerfReviewer
            elif name == "design_reviewer":
                from kairos.agents.roles import DesignReviewer
                cls = DesignReviewer
            elif name == "test_reviewer":
                from kairos.agents.roles import TestReviewer
                cls = TestReviewer
            elif name == "docs_reviewer":
                from kairos.agents.roles import DocsReviewer
                cls = DocsReviewer
            elif name == "refactor_reviewer":
                from kairos.agents.roles import RefactorReviewer
                cls = RefactorReviewer
            else:
                cls = None
        except Exception:
            logger.exception("could not import specialist class %s", name)
            cls = None
        self._SPECIALIST_CLASSES[name] = cls or False
        return cls

    def _make_agent(self, project_id, role, role_cls, provider, tools,
                    bus, yaml_prompts) -> KairosAgent:
        agent_id = f"{project_id}.{role}"
        kwargs = {}
        if role in yaml_prompts:
            kwargs["system_prompt"] = yaml_prompts[role]
        # Pass the project's work_dir so the agent can pick up AGENTS.md
        # and Skills from the project. `getattr` keeps this method usable
        # from tests that bypass __init__ (where self._projects may not
        # have been set up).
        projects_map = getattr(self, "_projects", None)
        if projects_map is not None:
            project = projects_map.get(project_id)
            if project is not None:
                kwargs["project_dir"] = str(
                    project.work_dir or project.workspace
                )
        agent = role_cls(
            agent_id=agent_id,
            llm_config=provider.config,
            message_bus=bus,
            tools=tools,
            **kwargs,
        )
        for tool in tools:
            if tool.name == "spawn_subagent":
                tool.parent_agent = agent
                tool.project_id = project_id
        # The chat lane reads ``agent.project_id`` (project-grounded prompts,
        # R38.6.4) and ``agent._orchestrator`` ("injected by orchestrator",
        # see AgentChatMixin) — but NOTHING ever injected either: the
        # attributes stayed at their None/absent defaults in production, so
        # the project-aware context blocks (AGENTS.md, recent loop
        # conclusions, known issues) were silently dead and every chat turn
        # answered from the role prompt alone. Only tests ever assigned
        # these. Set both here so a chat turn can see its project — and so
        # the cross-restart memory seed (AgentMemoryMixin.
        # _seed_memory_from_history) can reach the persisted thread.
        agent.project_id = project_id
        agent._orchestrator = self
        # Same agent_id == same conversation. A rewire needs the new tool
        # objects but must not start the conversation over; carrying the
        # memory here covers every caller of _make_agent, not just the MCP
        # hot path that triggered the bug.
        previous = getattr(self, "_agents", {}).get(agent_id)
        _carry_chat_memory(previous, agent)
        self._agents[agent_id] = agent
        return agent
