"""Reference files, chat attachments, chat artifacts and per-file
revert routes (``api.routes.projects`` split).

Source lines 2014-2498 of the former single ``projects.py``.
The attachment / artifact helpers themselves live in
``projects_common`` and are imported here.
"""

from __future__ import annotations

import logging
from pathlib import Path

from fastapi import APIRouter, File, HTTPException, Query, UploadFile

from .projects_common import (ATTACHMENTS_DIRNAME,
                              MAX_ATTACHMENT_BYTES, RevertFileRequest,
                              _artifact_disposition, _guess_mime, _orch,
                              _project_root, _resolve_artifact_path,
                              _resolve_attachment, _reveal_argv,
                              _safe_attachment_name,
                              _unique_attachment_path)

logger = logging.getLogger(__name__)

router = APIRouter()


# ============================================================================
# Reference files
# ============================================================================
#
# Each project can carry user-uploaded reference material (PDF, markdown,
# text, ...). The Coder gets a digest of these in its first-round prompt
# and can read the full text via `file_read` (the file is also stored
# under the project workspace so terminal tools can see it).

@router.get("/{project_id}/files")
async def list_reference_files(project_id: str):
    project = _orch().get_project(project_id)
    if not project:
        raise HTTPException(status_code=404, detail=f"Project not found: {project_id}")
    files = _orch().list_reference_files(project_id)
    return {"files": files}

@router.get("/{project_id}/files/{file_id}")
async def get_reference_file(project_id: str, file_id: str):
    project = _orch().get_project(project_id)
    if not project:
        raise HTTPException(status_code=404, detail=f"Project not found: {project_id}")
    record = _orch().get_reference_file(file_id)
    if record is None:
        raise HTTPException(status_code=404, detail=f"File not found: {file_id}")
    if record.get("project_id") != project_id:
        raise HTTPException(status_code=403, detail="File does not belong to this project")
    return record

# 5 MB cap 鈥?reference files are kept inline in SQLite, so we have
# to guard against accidental uploads of large files that would bloat
# the DB and slow every subsequent read.
MAX_REFERENCE_FILE_BYTES = 5 * 1024 * 1024

@router.post("/{project_id}/files")
async def upload_reference_file(project_id: str, file: UploadFile = File(...)):
    """Upload a reference file to a project.

    The multipart payload is a single `file` part; the filename and
    content type come from the part itself, not from separate Form
    fields (this matches the FastAPI `UploadFile` convention and keeps
    the UI simple). The endpoint enforces a 5 MB cap to keep SQLite
    happy and returns 413 when the upload is too large.
    """
    project = _orch().get_project(project_id)
    if not project:
        raise HTTPException(status_code=404, detail=f"Project not found: {project_id}")
    name = file.filename or "upload.bin"
    mime = file.content_type or "application/octet-stream"
    content = await file.read()
    if len(content) > MAX_REFERENCE_FILE_BYTES:
        raise HTTPException(
            status_code=413,
            detail=f"File too large (max {MAX_REFERENCE_FILE_BYTES} bytes)"
        )
    file_id = _orch().add_reference_file(project_id, name, mime, content)
    return {
        "status": "ok",
        "file": {
            "id": file_id,
            "name": name,
            "size": len(content),
            "mime": mime,
        },
    }

@router.delete("/{project_id}/files/{file_id}")
async def delete_reference_file(project_id: str, file_id: str):
    project = _orch().get_project(project_id)
    if not project:
        raise HTTPException(status_code=404, detail=f"Project not found: {project_id}")
    record = _orch().get_reference_file(file_id)
    if record is None or record.get("project_id") != project_id:
        raise HTTPException(status_code=404, detail=f"File not found: {file_id}")
    ok = _orch().delete_reference_file(file_id)
    return {"status": "deleted" if ok else "not_found", "file_id": file_id}


@router.post("/{project_id}/attachments")
async def upload_attachments(project_id: str, files: list[UploadFile] = File(...)):
    """Upload one or more chat attachments — any file format.

    The multipart payload is repeated ``files`` parts (one per attachment).
    Each is written to ``<project root>/attachments/<name>`` and the
    response returns the relative path to send back with the chat message.
    """
    project = _orch().get_project(project_id)
    if not project:
        raise HTTPException(status_code=404,
                            detail=f"Project not found: {project_id}")
    if not files:
        raise HTTPException(status_code=400, detail="no files provided")

    root = _project_root(project)
    out_dir = root / ATTACHMENTS_DIRNAME
    try:
        out_dir.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        raise HTTPException(status_code=500,
                            detail=f"cannot create attachments dir: {e}")

    saved: list[dict] = []
    for upload in files:
        data = await upload.read()
        if len(data) > MAX_ATTACHMENT_BYTES:
            raise HTTPException(
                status_code=413,
                detail=(f"{upload.filename} is too large "
                        f"(max {MAX_ATTACHMENT_BYTES // (1024 * 1024)} MB)"))
        name = _safe_attachment_name(upload.filename or "")
        target = _unique_attachment_path(out_dir, name)
        try:
            target.write_bytes(data)
        except OSError as e:
            raise HTTPException(status_code=500,
                                detail=f"cannot write {name}: {e}")
        # Many clients send no content-type (or a generic octet-stream) for
        # the part; fall back to the filename so the [附件] block is useful.
        mime = (upload.content_type or "").strip()
        if not mime or mime == "application/octet-stream":
            mime = _guess_mime(target.name)
        saved.append({
            "name": target.name,
            "size": len(data),
            "mime": mime,
            "rel_path": f"{ATTACHMENTS_DIRNAME}/{target.name}",
        })

    logger.info("attachments: project=%s saved=%s", project_id,
                [s["name"] for s in saved])
    return {"status": "ok", "attachments": saved}


@router.get("/{project_id}/attachments")
async def list_attachments(project_id: str):
    """List the attachments currently sitting in the project directory."""
    project = _orch().get_project(project_id)
    if not project:
        raise HTTPException(status_code=404,
                            detail=f"Project not found: {project_id}")
    root = _project_root(project)
    out_dir = root / ATTACHMENTS_DIRNAME
    items: list[dict] = []
    if out_dir.is_dir():
        for path in sorted(out_dir.iterdir()):
            if not path.is_file():
                continue
            items.append({
                "name": path.name,
                "size": path.stat().st_size,
                "mime": _guess_mime(path.name),
                "rel_path": f"{ATTACHMENTS_DIRNAME}/{path.name}",
            })
    return {"attachments": items}


@router.delete("/{project_id}/attachments/{rel_path:path}")
async def delete_attachment(project_id: str, rel_path: str):
    """Remove an attachment (the composer calls this when a chip is removed)."""
    project = _orch().get_project(project_id)
    if not project:
        raise HTTPException(status_code=404,
                            detail=f"Project not found: {project_id}")
    root = _project_root(project)
    target = _resolve_attachment(root, rel_path)
    try:
        target.unlink()
    except OSError as e:
        raise HTTPException(status_code=500, detail=f"cannot delete: {e}")
    return {"status": "deleted", "rel_path": target.relative_to(root).as_posix()}


@router.get("/{project_id}/artifacts/download")
async def download_artifact(project_id: str, path: str = Query(...)):
    """Download a file a chat turn produced, by project-relative ``path``.

    Containment is the whole point: the path is resolved inside the project root
    and a path that escapes it -- an absolute path, a ``..`` traversal, or a
    symlink that leaves the tree -- is refused with a 400. Text and markdown are
    served ``inline`` (so they preview in a tab); everything else is an
    attachment.
    """
    from fastapi.responses import Response

    project = _orch().get_project(project_id)
    if not project:
        raise HTTPException(status_code=404,
                            detail=f"Project not found: {project_id}")
    root = _project_root(project)
    target = _resolve_artifact_path(root, path)   # 400 on escape, 404 if gone
    mime = _guess_mime(target.name)
    try:
        data = target.read_bytes()
    except OSError as e:
        raise HTTPException(status_code=500, detail=f"cannot read file: {e}")
    return Response(
        content=data,
        media_type=mime,
        headers={"Content-Disposition": _artifact_disposition(target.name, mime)},
    )


@router.post("/{project_id}/artifacts/reveal")
async def reveal_artifact(project_id: str, path: str = Query(...)):
    """Show a produced file in the OS file manager (its containing folder).

    The delivery list in the chat hands the user a file; "where did it go?"
    is the next question, and a browser cannot answer it (no ``file://`` from
    JS). So the backend spawns the platform's own file manager:

    * Windows — ``explorer /select,<file>``: opens the folder **with the file
      selected**;
    * macOS — ``open -R <file>``: same, in Finder;
    * Linux — ``xdg-open <folder>``: opens the containing directory (the
      desktops have no portable "select this file" verb).

    ``path`` is the same project-relative key the download route takes and is
    resolved with the same containment rule: absolute paths, ``..`` escapes
    and symlink escapes are refused (400), a missing file is 404.
    """
    import subprocess
    import sys

    from kairos.platform_flags import hidden_kwargs

    project = _orch().get_project(project_id)
    if not project:
        raise HTTPException(status_code=404,
                            detail=f"Project not found: {project_id}")
    root = _project_root(project)
    target = _resolve_artifact_path(root, path)   # 400 on escape, 404 if gone
    argv = _reveal_argv(target)
    extra = ({"creationflags": getattr(subprocess, "DETACHED_PROCESS", 0)}
             if sys.platform.startswith("win")
             else {"start_new_session": True})
    try:
        subprocess.Popen(argv, **hidden_kwargs(extra))
    except FileNotFoundError as exc:
        raise HTTPException(
            status_code=500,
            detail=f"no file manager available: {exc}")
    except Exception as exc:
        raise HTTPException(
            status_code=500,
            detail=f"failed to open the folder: {type(exc).__name__}: {exc}")
    return {
        "ok": True,
        "path": str(target),
        "folder": str(target.parent),
        "name": target.name,
        "command": Path(argv[0]).name,
    }


# ============================================================================
# Per-file revert (uses git SHA captured at auto-checkpoint)
# ============================================================================

@router.post("/{project_id}/checkpoint/revert_file")
async def revert_file(project_id: str, request: "RevertFileRequest"):
    project = _orch().get_project(project_id)
    if not project:
        raise HTTPException(status_code=404, detail=f"Project not found: {project_id}")
    ok, err = _orch().revert_file(project_id, request.sha, request.path)
    if not ok:
        raise HTTPException(status_code=400, detail=err or "revert failed")
    return {"status": "reverted", "project_id": project_id,
            "path": request.path, "sha": request.sha}

