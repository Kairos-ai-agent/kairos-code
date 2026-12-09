"""Project API routes 鈥?LoopReview mode."""
# Split (item 7, step 1): the former single-file router is now four
# sub-modules plus a shared-helper module. This file is only a shim that
# merges the sub-routers and re-exports the old public / private names, so
# ``from api.routes.projects import router`` (``api/app.py``) and
# ``from api.routes.projects import ChatRequest, _chat_turn_impl``
# (``kairos/chat_tasks.py``) keep working unchanged.
#
# Registration order reproduces the original file order: the CRUD router
# (which holds BOTH the literal ``/settings`` / ``/cost`` routes at the
# head AND the ``/messages`` / delete / restore routes at the tail) is
# included first, then chat, plan and files. Inside the CRUD router the
# literal routes still precede ``/{project_id}``, exactly as before.
# See the verification notes in the split report for the two harmless
# cross-module order deviations (non-overlapping paths only).

from __future__ import annotations

from fastapi import APIRouter

from .projects_common import (
    ATTACHMENTS_DIRNAME,
    MAX_ATTACHMENT_BYTES,
    AskAnswerRequest,
    AttachProjectRequest,
    BestOfNRequest,
    ChatRequest,
    CreateProjectRequest,
    RevertFileRequest,
    StartLoopRequest,
    _INLINE_ARTIFACT_MIME_PREFIXES,
    _artifact_disposition,
    _guess_mime,
    _human_size,
    _orch,
    _project_root,
    _repair_mojibake,
    _resolve_artifact_path,
    _resolve_attachment,
    _reveal_argv,
    _safe_attachment_name,
    _start_skeleton_task,
    _unique_attachment_path,
    attachment_prompt_block,
)
from .projects_crud import (
    attach_project,
    create_project,
    delete_project,
    get_global_cost,
    get_global_messages,
    get_global_settings,
    get_project,
    get_project_messages,
    list_projects,
    restore_project,
    update_global_settings,
)
from .projects_crud import router as _crud_router
from .projects_chat import (
    CLARIFY_PREFIX,
    _CHAT_TURN_TASKS,
    _cancel_on_disconnect,
    _chat_on_general_lane,
    _chat_turn_deadline_s,
    _chat_turn_impl,
    _has_recent_deliverable,
    _last_reply_was_a_clarify,
    _publish_chat_turn_timeout,
    _run_chat_turn,
    _stop_from_chat,
    abort_chat_turn,
    chat,
    last_reply_was_clarify,
    stop_loop,
)
from .projects_chat import router as _chat_router
from .projects_plan import (
    MAX_REQUIREMENTS_LEN,
    _PLAN_VIZ_MAX_TREE_DEPTH,
    _PLAN_VIZ_MAX_TREE_ENTRIES,
    _set_read_only_data,
    _set_read_scope,
    answer_ask,
    approve_plan,
    get_ask_state,
    get_best_of_n,
    get_coder_mode,
    get_data_policy,
    get_loop_health,
    get_loop_state,
    get_plan,
    get_plan_visualization,
    get_project_cost,
    get_project_rounds,
    get_project_settings,
    get_project_stats,
    get_read_scope,
    get_session_rounds,
    get_skeleton_state,
    list_chat_messages,
    list_loop_sessions,
    list_skills,
    put_data_policy,
    put_read_scope,
    reject_plan,
    reload_skills,
    rename_project,
    set_best_of_n,
    set_coder_mode,
    start_loop,
    stop_skeleton,
    update_project_settings,
    update_requirements,
)
from .projects_plan import router as _plan_router
from .projects_files import (
    MAX_REFERENCE_FILE_BYTES,
    delete_attachment,
    delete_reference_file,
    download_artifact,
    get_reference_file,
    list_attachments,
    list_reference_files,
    reveal_artifact,
    revert_file,
    upload_attachments,
    upload_reference_file,
)
from .projects_files import router as _files_router

__all__ = [
    "router",
    # Request models (live in projects_common).
    "CreateProjectRequest", "StartLoopRequest", "ChatRequest",
    "RevertFileRequest", "AttachProjectRequest", "AskAnswerRequest",
    "BestOfNRequest",
    # Shared helpers (live in projects_common).
    "_orch", "_start_skeleton_task", "_project_root",
    "_repair_mojibake", "_safe_attachment_name", "_unique_attachment_path",
    "_resolve_attachment", "_human_size", "_guess_mime",
    "attachment_prompt_block", "_artifact_disposition",
    "_resolve_artifact_path", "_reveal_argv",
    "MAX_ATTACHMENT_BYTES", "ATTACHMENTS_DIRNAME",
    "_INLINE_ARTIFACT_MIME_PREFIXES",
    # CRUD handlers (live in projects_crud).
    "list_projects", "create_project", "attach_project",
    "get_global_settings", "update_global_settings", "get_global_cost",
    "get_project", "get_global_messages", "get_project_messages",
    "delete_project", "restore_project",
    # Chat lane (live in projects_chat).
    "CLARIFY_PREFIX", "_CHAT_TURN_TASKS", "last_reply_was_clarify",
    "_last_reply_was_a_clarify", "_has_recent_deliverable",
    "_stop_from_chat", "_chat_turn_deadline_s", "_publish_chat_turn_timeout",
    "_cancel_on_disconnect", "_run_chat_turn", "_chat_on_general_lane",
    "chat", "_chat_turn_impl", "abort_chat_turn", "stop_loop",
    # Plan / loop / settings (live in projects_plan).
    "start_loop", "get_skeleton_state", "stop_skeleton", "get_plan",
    "get_project_stats", "get_plan_visualization", "update_requirements",
    "approve_plan", "reject_plan", "reload_skills", "list_skills",
    "get_ask_state", "answer_ask", "get_loop_state", "list_loop_sessions",
    "list_chat_messages", "get_session_rounds", "get_project_rounds",
    "get_project_settings", "rename_project", "update_project_settings",
    "_set_read_only_data", "get_data_policy", "put_data_policy",
    "_set_read_scope", "get_read_scope", "put_read_scope",
    "get_project_cost", "get_loop_health", "set_best_of_n", "get_best_of_n",
    "set_coder_mode", "get_coder_mode",
    "MAX_REQUIREMENTS_LEN", "_PLAN_VIZ_MAX_TREE_DEPTH",
    "_PLAN_VIZ_MAX_TREE_ENTRIES",
    # Files / attachments / artifacts (live in projects_files).
    "list_reference_files", "get_reference_file", "upload_reference_file",
    "delete_reference_file", "upload_attachments", "list_attachments",
    "delete_attachment", "download_artifact", "reveal_artifact",
    "revert_file", "MAX_REFERENCE_FILE_BYTES",
]

router = APIRouter()

# Order matters: Starlette matches in registration order and
# ``/{project_id}`` swallows later literal segments. CRUD first keeps the
# literal ``/settings`` and ``/cost`` routes ahead of ``/{project_id}``
# (they are defined before it inside projects_crud), chat second, plan
# third, files last — the same relative order as the original file.
# NOTE: do NOT use include_router() for the CRUD router. list_projects /
# create_project are registered as "" in projects_crud.py (they become
# "/api/projects" only when api/app.py mounts this router with that prefix),
# and FastAPI's include_router() raises "Prefix and path cannot be both
# empty" for an empty prefix + empty path. Appending the routes directly
# preserves the exact "" paths; the outer mount in api/app.py still
# supplies "/api/projects", so the final paths are unchanged.
router.routes.extend(_crud_router.routes)
router.include_router(_chat_router)
router.include_router(_plan_router)
router.include_router(_files_router)
