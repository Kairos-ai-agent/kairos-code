"""Agent management API routes."""

from __future__ import annotations

import uuid
from typing import Optional

from fastapi import APIRouter, HTTPException, Query

from api.deps import orchestrator
from api.schemas.agent import (
    AssignTaskRequest,
    ChatRequest,
    ChatResponse,
    TaskResponse,
)
# R38.6.4 packaging: was 'from kairos.agents.base import AgentTask' — replaced with __getattr__ lazy load

router = APIRouter()


def _resolve_role_agent(project, role: str):
    """Resolve a role name to the project's wired agent instance.

    ``Orchestrator._create_agents`` wires exactly two stable roles per
    project — ``project.coder`` and ``project.reviewer`` — and every task
    runner in the codebase goes through one of them
    (``project.coder.run`` / ``project.reviewer.run``). Returns ``None`` for
    an unknown role or an unwired project so the caller can 404/503 rather
    than raise ``AttributeError``.
    """
    key = (role or "").strip().lower()
    if key == "coder":
        return getattr(project, "coder", None)
    if key == "reviewer":
        return getattr(project, "reviewer", None)
    return None


def _role_error(role: str, project_id: str) -> HTTPException:
    """404 for an unknown role; 503 when the role exists but isn't wired."""
    if (role or "").strip().lower() in ("coder", "reviewer"):
        return HTTPException(
            status_code=503,
            detail=f"Agent '{role}' is not wired for project {project_id}")
    return HTTPException(status_code=404, detail=f"Unknown agent role: {role}")

@router.get("")
async def list_agents(project_id: Optional[str] = None):
    """List all agents or agents in a project."""
    # Auto-refresh agent models from current settings
    orchestrator.refresh_all_agents()
    states = orchestrator.get_all_agent_states(project_id)
    return {"agents": states}

@router.get("/{agent_id}")
async def get_agent(agent_id: str):
    """Get agent details."""
    states = orchestrator.get_all_agent_states()
    for state in states:
        if state["agent_id"] == agent_id:
            return state
    raise HTTPException(status_code=404, detail=f"Agent not found: {agent_id}")

@router.post("/chat")
async def chat_with_agent(request: ChatRequest, project_id: str = Query(..., description="Project ID (required)")):
    """Chat directly with an agent."""
    project = orchestrator.get_project(project_id)
    if project is None:
        raise HTTPException(status_code=404, detail=f"Project not found: {project_id}")
    agent = _resolve_role_agent(project, request.agent_role)
    if agent is None:
        raise _role_error(request.agent_role, project_id)
    try:
        response = await agent.chat(request.message)
        return ChatResponse(
            agent_id=f"{project_id}.{request.agent_role}",
            agent_name=request.agent_role,
            response=response,
        )
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@router.post("/task")
async def assign_task(request: AssignTaskRequest, project_id: str = Query(..., description="Project ID (required)")):
    """Assign a task to an agent."""
    # Packaging R38.6.4: eager top-level import trips the PyInstaller
    # bootloader (see module __getattr__ below), so import lazily here —
    # the same convention the module already documents.
    from kairos.agents.base import AgentTask

    project = orchestrator.get_project(project_id)
    if project is None:
        raise HTTPException(status_code=404, detail=f"Project not found: {project_id}")
    agent = _resolve_role_agent(project, request.agent_role)
    if agent is None:
        raise _role_error(request.agent_role, project_id)

    task = AgentTask(
        id=uuid.uuid4().hex[:8],
        title=request.title,
        description=request.description,
        # Thread project_id through context: KairosAgent._run_impl reads
        # task.context["project_id"] for hook attribution. Preserve any
        # caller-supplied context keys.
        context={**(request.context or {}), "project_id": project_id},
    )

    try:
        result = await agent.run(task)
        return TaskResponse(
            task_id=task.id,
            agent_role=request.agent_role,
            result=str(result),
            status=task.status,
        )
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@router.post("/refresh")
async def refresh_agents():
    """Refresh all agents with current model settings."""
    orchestrator.refresh_all_agents()
    return {"status": "ok", "agents": orchestrator.get_all_agent_states()}



# R38.6.4 packaging: lazy import so PyInstaller onefile
# can resolve this module (eager top-level imports trip
# the bootloader when --collect-submodules misses the
# symbol).
def __getattr__(name):
    if name in ['AgentTask']:
        import kairos.agents.base as _m
        return getattr(_m, name)
    raise AttributeError(f'module {__name__!r} has no attribute {name!r}')
