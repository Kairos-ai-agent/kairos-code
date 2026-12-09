"""Project CRUD / global routes (``api.routes.projects`` split).

Source lines 92-213 and 1936-2013 of the former single
``projects.py``. Registered FIRST in the shim so the literal
``/settings`` and ``/cost`` routes stay ahead of the
``/{project_id}`` catch-all (see the comment above
``get_global_settings``).
"""

from __future__ import annotations

import logging
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Request

from api.auth import (redact_sensitive_text, require_admin,
                      require_confirmed_write)
from .projects_common import AttachProjectRequest, CreateProjectRequest, _orch

logger = logging.getLogger(__name__)

router = APIRouter()


@router.get("")
async def list_projects():
    projects = _orch().list_projects()
    return {"projects": [p.to_dict() for p in projects]}


@router.post("")
async def create_project(request: "CreateProjectRequest"):
    # Validate / normalize work_dir BEFORE creating the project.
    # A folder picked in the BrowsePanel can vanish (deleted, or a
    # network / removable drive disconnected) between listing and
    # submit; give the user a clear message instead of a project
    # whose working directory 404s every workbench / fs call.
    if request.work_dir and request.work_dir.strip():
        try:
            wd = Path(request.work_dir.strip()).expanduser()
            if not wd.is_absolute():
                wd = wd.resolve()
            if not wd.exists():
                # Recreate the folder so the project is usable (the
                # orchestrator would create it anyway on agent attach).
                wd.mkdir(parents=True, exist_ok=True)
        except OSError:
            raise HTTPException(
                status_code=400,
                detail=f"工作目录不可访问: {request.work_dir}",
            )
    project = _orch().create_project(request.name, request.description, request.work_dir)
    return project.to_dict()


@router.post("/attach")
async def attach_project(request: AttachProjectRequest):
    """Find-or-create the one worker bound to a repository.

    This is the dispatch entry point for *another* agent (a main agent handing
    work to Kairos). Unlike ``POST /projects`` it is **idempotent**: called
    twice for the same repo it returns the same project, so a second task lands
    in the session that already has the notes, checkpoints and history —
    instead of a colleague who forgets everything between tasks. The binding
    lives in ``<repo>/.kairos/worker.json`` and survives restarts.

    ``kairos worker attach <repo>`` does the same thing on the CLI; this is the
    HTTP side of that contract, which previously existed only in the CLI, so an
    agent dispatching over HTTP had to create a new project (and a new session)
    for every task.
    """
    repo = (request.repo or "").strip()
    if not repo:
        raise HTTPException(status_code=400, detail="repo is required")
    path = Path(repo).expanduser()
    if not path.exists():
        raise HTTPException(status_code=400, detail=f"仓库目录不存在: {repo}")
    project = _orch().attach_project(str(path), name=request.name)
    return project.to_dict()


# --- Literal routes for /settings and /cost MUST be registered BEFORE
# /{project_id} — otherwise Starlette matches "settings" as a project_id
# and returns 404. Keep these above the {project_id} catch-all.
@router.get("/settings", dependencies=[Depends(require_admin)])
async def get_global_settings():
    """Return global settings with every credential masked (security P0-3)."""
    from kairos.settings_store import get_store, public_dict
    return public_dict(get_store().get())


@router.post("/settings", dependencies=[Depends(require_admin)])
async def update_global_settings(patch: dict, request: Request):
    """Merge a partial settings dict into the global settings."""
    from kairos.settings_store import (_to_dict, get_store,
                                       patch_requires_confirm, public_dict)
    if not isinstance(patch, dict):
        raise HTTPException(400, "settings patch must be a JSON object")
    # fullAccess disables path containment and the terminal allowlist. It
    # must never be reachable from an HTTP request (P0-3): use the CLI flag
    # or KAIROS_FULL_ACCESS instead.
    if "fullAccess" in patch:
        raise HTTPException(
            403, "fullAccess is read-only over HTTP; use the CLI / environment")
    store = get_store()
    if patch_requires_confirm(patch, _to_dict(store.get())):
        require_confirmed_write(request)
    try:
        s = store.update(patch or {})
        return public_dict(s)
    except Exception as e:
        import traceback
        logger.error("update_global_settings failed: %s",
                     traceback.format_exc())
        raise HTTPException(
            status_code=500,
            detail=redact_sensitive_text(f"{type(e).__name__}: {e}")[:400],
        )


@router.get("/cost")
async def get_global_cost():
    """Global cost summary (in-process ring buffer).

    ``by_project`` is always empty: ``kairos.cost`` records per-call entries
    with no project attribution, so there is nothing honest to put there. The
    key is kept so existing clients do not break on a missing field.
    """
    from kairos.cost import cost_summary

    return {"global": cost_summary(), "by_project": {}}


@router.get("/{project_id}")
async def get_project(project_id: str):
    project = _orch().get_project(project_id)
    if not project:
        raise HTTPException(status_code=404, detail=f"Project not found: {project_id}")
    return project.to_dict()



# Global message stream 鈥?see #27 / #28 for why this is at /api/messages
# (and not under /projects) 鈥?FastAPI'"'"'s dynamic-segment matching shadows
# literal paths under the same prefix.
@router.get("/messages")
async def get_global_messages(limit: int = 100):
    return {"messages": _orch().get_message_history(limit=limit)}


@router.get("/{project_id}/messages")
async def get_project_messages(project_id: str, limit: int = 50):
    project = _orch().get_project(project_id)
    if not project:
        raise HTTPException(status_code=404, detail=f"Project not found: {project_id}")
    messages = _orch().get_message_history(limit=limit, project_id=project_id)
    return {"messages": messages}


@router.delete("/{project_id}")
async def delete_project(project_id: str):
    """Archive (soft-delete) a project.

    R38.6: this no longer hard-deletes the row. We just set
    ``archived_at`` so the row is hidden from ``load_projects()``.
    The project record, sessions, files, and notes are preserved
    so the user can restore via ``POST /api/projects/{id}/restore``.
    The in-memory project + agents are torn down so the running
    loop stops, but the data on disk stays intact.
    """
    project = _orch().get_project(project_id)
    if not project:
        # ``get_project`` refuses to rehydrate an archived project (that is what
        # kept deleted projects reappearing in the sidebar), so an already
        # archived row lands here. Keep DELETE idempotent for exactly that case:
        # a second delete — the sidebar row that was still on screen, a cleanup
        # racing a manual delete — reports the archive it already has instead of
        # a 404 the caller would have to special-case.
        db = getattr(_orch(), "_db", None)
        loader = getattr(db, "load_project", None)
        row = loader(project_id) if callable(loader) else None
        if isinstance(row, dict) and row.get("archived_at"):
            return {"status": "archived",
                    "message": f"Project {project_id} archived (data preserved)"}
        raise HTTPException(status_code=404,
                            detail=f"Project not found: {project_id}")
    _orch().delete_project(project_id)
    return {"status": "archived",
            "message": f"Project {project_id} archived (data preserved)"}


@router.post("/{project_id}/restore")
async def restore_project(project_id: str):
    """Restore an archived project.

    R38.6: reverses a soft-delete. Clears ``archived_at`` so the
    row shows up in ``load_projects()`` again. The project's
    sessions, files, and notes were preserved on archive, so
    nothing is lost — the project comes back fully intact.
    """
    if not _orch().get_project(project_id):
        # The project might not be in memory (e.g. we just
        # restarted). The DB-level restore still works.
        pass
    ok = _orch().restore_project(project_id)
    if not ok:
        raise HTTPException(
            status_code=404,
            detail=f"Project not found (or not archived): {project_id}")
    return {"status": "restored",
            "message": f"Project {project_id} restored"}
