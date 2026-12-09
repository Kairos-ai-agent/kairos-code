"""Shared helpers and request models for the ``api.routes.projects``
package (split from the former single ``projects.py``, 2498 lines).

Only this module holds the shared state: the orchestrator accessor
``_orch``, the skeleton-task helper, the attachment / artifact
helpers and every request model. Sub-modules import from here and
never from each other, so there is no import cycle.
"""
from __future__ import annotations

import logging
import uuid
from pathlib import Path

from fastapi import HTTPException
from pydantic import BaseModel

from api import deps

logger = logging.getLogger(__name__)


class CreateProjectRequest(BaseModel):
    name: str
    description: str = ""
    work_dir: str = ""


class StartLoopRequest(BaseModel):
    requirement: str
    # R38.7: chat attachments (paths returned by POST /{id}/attachments).
    # They are appended to the requirement as an "[附件]" block so the Coder
    # can read the uploaded files with its own file tools.
    attachments: list[str] = []
    # General-skeleton routing (see kairos/task_router.py). A caller that
    # declares a non-code task ("docs", "report", ...) has the request run on
    # the domain-neutral Workspace/Worker/Verifier skeleton instead of the
    # Coder <-> Reviewer loop, and gets the structured Verdict back. The
    # default (empty / absent) is unchanged: the request goes to the loop.
    kind: str = ""
    # Accepted alias for callers that speak "workspace_kind".
    workspace_kind: str = ""


class ChatRequest(BaseModel):
    """Round 37: payload for the single-turn /chat endpoint."""
    message: str
    # R38.6 §34: when true, the agent's task starts with
    # the Plan Mode flow — the LLM lays out a TODO and the
    # user must approve it before execution begins. Mirrors
    # the the the plan-mode pattern's "Plan Mode" toggle.
    require_plan: bool = False
    # Pre-generated plan_id (from /api/borrowed/.../plan/generate)
    # — when set, the agent reads the plan's step list and
    # asks the user to approve each step before executing.
    plan_id: str = ""
    # R38.7: attachments uploaded through POST /{project_id}/attachments.
    # Paths are relative to the project root; they are folded into the
    # message (and therefore into the persisted history) as an "[附件]" block.
    attachments: list[str] = []
    # Voice mode: the reply will be read aloud, so the agent is asked to answer
    # briefly and without Markdown. Sent per message rather than stored, so the
    # switch in the interface is the only source of truth.
    voice_mode: bool = False


class RevertFileRequest(BaseModel):
    sha: str
    path: str


class AttachProjectRequest(BaseModel):
    repo: str
    name: str = ""


class AskAnswerRequest(BaseModel):
    answer: str


class BestOfNRequest(BaseModel):
    best_of_n: int = 1


def _orch():
    """Resolve the live orchestrator via the deps module.

    Routes call `orch().method(...)` so tests that monkeypatch
    `api.deps.orchestrator` are seen by every handler without needing
    to also patch a stale `from api.deps import orchestrator`
    reference (which is what bit us with test_checkpoints_api /
    test_sessions_api). New routes should prefer
    `Depends(get_orchestrator)` 鈥?this shim exists for the 37
    existing call sites we'd otherwise have to rewrite.
    """
    return deps.orchestrator


def _start_skeleton_task(project_id: str, project, requirement: str,
                         decision) -> dict:
    """Schedule a routed non-code task on the skeleton and return at once.

    This is the loop's shape applied to the skeleton route: the request does the
    cheap, synchronous setup (resolve a model, build the state) and hands the
    slow worker+verifier to a **background asyncio task** -- mirroring
    ``Orchestrator.start_loop``'s ``asyncio.create_task(run_loop(...))`` -- so the
    response carries a run id and ``status="running"`` immediately instead of
    blocking for the whole run. The run's live state lives on
    ``project.skeleton_state`` (read it via ``GET /{project_id}/skeleton``), its
    structured ``Verdict`` is persisted to ``<project>/.kairos/skeleton-runs/``,
    published to the message bus, and a terminal ``skeleton.ended`` event fires
    when it finishes or is stopped.
    """
    from kairos.skeleton.runner import start_skeleton_run
    from kairos.skeleton.service import default_generator

    # Resolve the model *now* -- a cheap, synchronous config read -- so a
    # misconfigured deployment fails the request honestly (the same 503 the
    # previous synchronous version returned) instead of a run that dies silently
    # in the background. Only the (slow) generation runs in the task.
    generator = default_generator()
    if generator is None:
        logger.error("skeleton route failed for project %s: no model provider",
                     project_id)
        raise HTTPException(
            status_code=503,
            detail=("skeleton route failed: RuntimeError: no model provider is "
                    "configured for the general skeleton"),
        )

    prev = getattr(project, "skeleton_state", None)
    if prev is not None and prev.running():
        raise HTTPException(
            status_code=409,
            detail="A skeleton run is already running for this project",
        )

    state = start_skeleton_run(
        project=project,
        kind=decision.workspace_kind,
        root=str(_project_root(project)),
        instruction=requirement,
        generate=generator,
        bus=getattr(_orch(), "message_bus", None),
        origin=decision.source,
        reason=decision.reason,
    )
    logger.info(
        "skeleton route: project=%s kind=%s source=%s run=%s (background)",
        project_id, decision.workspace_kind, decision.source, state.run_id,
    )
    return {
        "status": "running",
        "route": "skeleton",
        "project_id": project_id,
        "workspace_kind": decision.workspace_kind,
        "route_source": decision.source,
        "route_reason": decision.reason,
        "run_id": state.run_id,
        "session_id": state.session_id,
        "run_file": state.run_file,
        "message": requirement,
    }


# ============================================================================
# Chat attachments (any file format)
# ============================================================================
#
# Reference files (above) are inline in SQLite with a 5 MB cap and get
# digest-injected into the loop prompt. Attachments are what the user drops
# into the chat composer: any format, kept verbatim on disk inside the
# project root so the Coder's sandboxed file tools (``file_read``, ``grep``,
# ...) can open them by relative path. The path list is appended to the user
# message so the model knows what was attached. Binaries are deliberately NOT
# copied into SQLite — base64-ing a 20 MB PDF into a TEXT column would bloat
# the DB and poison the reference digest.

MAX_ATTACHMENT_BYTES = 50 * 1024 * 1024      # 50 MB per file
ATTACHMENTS_DIRNAME = "attachments"


def _project_root(project) -> Path:
    """Directory the Coder's file tools are sandboxed to.

    Mirrors the orchestrator's project bootstrap (``work_dir`` when set, else ``workspace``)
    so an attachment written here is readable by ``file_read`` with a plain
    relative path.
    """
    raw = getattr(project, "work_dir", "") or getattr(project, "workspace", "")
    return Path(str(raw)).expanduser().resolve()


def _repair_mojibake(name: str) -> str:
    """Undo a latin-1/UTF-8 double decode in an uploaded filename.

    Browsers send the filename as raw UTF-8 bytes; clients that instead let
    the multipart header be decoded as latin-1 (some curl/proxy stacks) hand
    us "½çÃ¦..." for "界面...". Encoding back to
    latin-1 and decoding as UTF-8 restores the original name. Anything that
    isn't that exact pattern is returned untouched.
    """
    if not name or name.isascii():
        return name
    try:
        repaired = name.encode("latin-1").decode("utf-8")
    except (UnicodeEncodeError, UnicodeDecodeError):
        return name
    return repaired or name


def _safe_attachment_name(name: str) -> str:
    """Basename only: strip any path part / traversal, keep the extension."""
    base = Path(_repair_mojibake(str(name or ""))).name.replace("\\", "_").strip()
    if base in ("", ".", ".."):
        base = "attachment.bin"
    for ch in '<>:"|?*\x00':
        base = base.replace(ch, "_")
    return base[:180]


def _unique_attachment_path(dir_path: Path, name: str) -> Path:
    """``cat.png`` → ``cat.png`` / ``cat-1.png`` / ``cat-2.png`` …"""
    target = dir_path / name
    if not target.exists():
        return target
    stem, suffix = target.stem, target.suffix
    for i in range(1, 1000):
        cand = dir_path / f"{stem}-{i}{suffix}"
        if not cand.exists():
            return cand
    return dir_path / f"{stem}-{uuid.uuid4().hex[:6]}{suffix}"


def _resolve_attachment(root: Path, rel_path: str) -> Path:
    """Resolve a client-supplied attachment path inside ``root``.

    Raises 400 when the path escapes the project root (the client controls
    this string), 404 when it doesn't exist.
    """
    rel = str(rel_path or "").strip().lstrip("/\\")
    if not rel:
        raise HTTPException(status_code=400, detail="empty attachment path")
    target = (root / rel).resolve()
    try:
        target.relative_to(root)
    except ValueError:
        raise HTTPException(
            status_code=400,
            detail=f"attachment outside the project directory: {rel_path}")
    if not target.is_file():
        raise HTTPException(status_code=404,
                            detail=f"attachment not found: {rel_path}")
    return target


def _human_size(n: int) -> str:
    val = float(n or 0)
    for unit in ("B", "KB", "MB"):
        if val < 1024 or unit == "MB":
            return f"{val:.0f} {unit}" if unit == "B" else f"{val:.1f} {unit}"
        val /= 1024
    return f"{val:.1f} MB"


# Windows' mimetypes module only knows what the registry maps, so common
# dev/text formats (.md, .py, .csv, ...) come back as None. The model reads
# the mime in the [附件] block, so fill the gaps explicitly. The table and the
# lookup now live in the neutral ``kairos.mime_guess`` (shared with the chat
# artifact entries and the download endpoint); ``_EXTRA_MIME_TYPES`` is kept as
# a name bound to that same table for any existing reader.


def _guess_mime(name: str) -> str:
    """Mime type for a filename -- delegated to the shared table.

    ``kairos.mime_guess.guess_mime`` is the single source of truth (the table
    wins over ``mimetypes`` so the answer doesn't depend on the host's
    registry -- Windows maps ``.csv`` to ``application/vnd.ms-excel``, which is
    useless to the model reading the [附件] block).
    """
    from kairos.mime_guess import guess_mime
    return guess_mime(name)


def attachment_prompt_block(root: Path, attachments) -> str:
    """Render the ``[附件]`` block appended to a user message.

    Single source of truth for ``/chat`` and ``/start`` so the model always
    sees the same shape: paths relative to the project root, size and mime
    type. Returns "" when there is nothing attached.
    """
    lines: list[str] = []
    for rel in attachments or []:
        path = _resolve_attachment(root, rel)
        stat = path.stat()
        mime = _guess_mime(path.name)
        lines.append(
            f"- {path.relative_to(root).as_posix()} "
            f"({_human_size(stat.st_size)}, {mime})")
    if not lines:
        return ""
    return ("[附件 / attachments] 用户上传了以下文件，已经保存在项目目录里，"
            "可以直接用 file_read / grep 等工具按相对路径读取：\n"
            + "\n".join(lines))


# ============================================================================
# Chat artifacts: download a file a chat turn produced
# ============================================================================
#
# POST /{project_id}/chat returns the files a general-lane turn created or
# changed (the ``artifacts`` array, each {path, name, size, mime}). This is how
# the frontend fetches one: the raw bytes, with a Content-Disposition the
# browser can honour (inline preview for text / markdown, a download for
# everything else). ``path`` is the same project-relative key the response and
# the reply message's ``metadata.artifacts`` carry.

#: Mime prefixes the browser may render *inline* (text / markdown and the
#: textual data formats). Anything else is served as a download -- a produced
#: binary is not something to render in a tab.
_INLINE_ARTIFACT_MIME_PREFIXES = (
    "text/", "application/json", "application/yaml", "application/xml",
    "image/svg+xml",
)


def _artifact_disposition(name: str, mime: str) -> str:
    """A ``Content-Disposition`` value: inline for text/markdown, else attach.

    Non-ASCII filenames ride in the RFC 5987 ``filename*`` parameter, with an
    ASCII fallback in ``filename`` for older clients. A quote in the name is
    neutralised so it cannot break out of the header value.
    """
    from urllib.parse import quote

    inline = (mime or "").startswith(_INLINE_ARTIFACT_MIME_PREFIXES)
    kind = "inline" if inline else "attachment"
    ascii_name = name.encode("ascii", "ignore").decode("ascii") or "artifact"
    ascii_name = ascii_name.replace('"', "_")
    quoted = quote(name, safe="")
    return f'{kind}; filename="{ascii_name}"; filename*=UTF-8\'\'{quoted}'


def _resolve_artifact_path(root: Path, rel: str) -> Path:
    """Resolve a client-supplied artifact path **strictly inside** ``root``.

    Unlike the attachment resolver (which re-roots a leading ``/``), an
    artifact path must already be relative: an absolute path is refused, and so
    is anything that resolves outside ``root`` after ``..`` and symlink
    resolution. Raises 400 on escape, 404 when the file is absent.
    """
    raw = str(rel or "").strip()
    if not raw:
        raise HTTPException(status_code=400, detail="path is required")
    candidate = Path(raw)
    if candidate.is_absolute():
        raise HTTPException(
            status_code=400,
            detail=f"artifact path must be project-relative: {raw}")
    target = (root / candidate).resolve()
    try:
        target.relative_to(root)
    except ValueError:
        raise HTTPException(
            status_code=400,
            detail=f"artifact path escapes the project directory: {raw}")
    if not target.is_file():
        raise HTTPException(status_code=404,
                            detail=f"artifact not found: {raw}")
    return target


def _reveal_argv(target: Path) -> list[str]:
    """The command that shows ``target`` in this platform's file manager.

    Split out from the route so the platform behaviour is testable on any CI:
    the test asserts the argv it would run, instead of opening a window.
    """
    import sys

    if sys.platform.startswith("win"):
        # explorer wants "/select,<path>" as ONE argument (no space after the
        # comma). It also exits 1 on success — the exit code is not a signal.
        return ["explorer", f"/select,{target}"]
    if sys.platform == "darwin":
        return ["open", "-R", str(target)]
    return ["xdg-open", str(target.parent)]
