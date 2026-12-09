"""``doc_search`` — search the *content* of a project's uploaded documents.

Why this tool exists: ``kairos/memory/doc_search.py`` has been building an FTS5
index over ``project_files.content`` for a while, and nothing in ``kairos/tools``
ever called it. The only way a document reached a prompt was ``doc_read``
(whole file, truncated) or the reference digest (first 8 files, upload order) —
"read it all" with no notion of what the question actually asks for. So the
retrieval layer existed, worked, was tested, and was unreachable from the one
place that needed it: the agent.

This is the missing caller. It answers "where in these documents is X
mentioned?" with ranked fragments plus the source file, and it is honest about
an empty result: ``status``/``note`` say whether the index is empty, the query
was empty, or nothing matched — never a bare empty list.

Read-only: declares only :data:`Capability.READ_FILE`. It never touches the
filesystem, only the project's own index.
"""
from __future__ import annotations

import logging
import sqlite3
from pathlib import Path
from typing import Any, Optional, Union

from kairos.capabilities import Capability
from kairos.tools.base import INTENT_READ, BaseTool, ToolResult

logger = logging.getLogger(__name__)

DEFAULT_TOP_K = 5
MAX_TOP_K = 20
#: One snippet per hit, capped so ten hits cannot flood the context window.
MAX_SNIPPET_CHARS = 400


def _default_db_path() -> Path:
    """The app database that holds ``project_files``.

    Resolved lazily (and through ``data_guard``) so ``KAIROS_DATA_DIR`` — which
    is what tests and a relaunch with a different data dir set — is honoured.
    """
    from kairos.data_guard import data_dir
    return Path(data_dir()) / "kairos.db"


class DocSearchTool(BaseTool):
    """Ranked search over the text of a project's uploaded documents."""

    name = "doc_search"
    path_intent = INTENT_READ
    description = (
        "Search INSIDE the content of the project's uploaded documents "
        "(PDF/txt/markdown/docx converted on upload) and get back the best "
        "matching fragments with their source file. Use this BEFORE doc_read "
        "when the answer is 'somewhere in these documents': doc_read returns "
        "one whole file from the top, doc_search tells you which file and "
        "which passage actually mentions the thing you asked about. Returns "
        "nothing useful only when the project has no indexed documents — the "
        "result then says so explicitly."
    )

    capabilities = frozenset({Capability.READ_FILE})

    def __init__(
        self,
        allowed_root: Optional[Union[str, Path]] = None,
        *,
        project_id: str = "",
        db_path: Optional[Path] = None,
    ) -> None:
        # ``allowed_root`` accepts a str like every other tool's does
        # (``BaseTool.__init__`` takes ``str | Path`` and resolves it); the
        # narrower ``Path``-only annotation was rejecting the string roots
        # the orchestrator passes.
        super().__init__(allowed_root=allowed_root or Path("."))
        self.project_id = project_id or ""
        self._db_path = Path(db_path) if db_path else None

    def to_schema(self) -> dict:
        return {
            "name": self.name,
            "description": self.description,
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": ("What to look for. Natural language or "
                                        "keywords; the index matches substrings "
                                        "and CJK terms as well as words."),
                    },
                    "top_k": {
                        "type": "integer",
                        "default": DEFAULT_TOP_K,
                        "description": (f"How many fragments to return "
                                        f"(default {DEFAULT_TOP_K}, max "
                                        f"{MAX_TOP_K})."),
                    },
                },
                "required": ["query"],
            },
        }

    async def execute(self, query: str = "", top_k: Any = DEFAULT_TOP_K,
                      **kwargs: Any) -> ToolResult:
        q = (query or "").strip()
        if not q:
            return ToolResult(success=False, output="",
                              error="query is required")
        try:
            k = int(top_k)
        except (TypeError, ValueError):
            k = DEFAULT_TOP_K
        k = max(1, min(MAX_TOP_K, k))

        db_path = self._db_path or _default_db_path()
        if not db_path.is_file():
            return ToolResult(
                success=True,
                output=("(no document index yet — this project has no uploaded "
                        "documents, or none has been indexed. Upload reference "
                        "files to the project first.)"),
                metadata={"status": "empty-index", "hits": 0},
            )

        try:
            from kairos.memory import doc_search

            with sqlite3.connect(db_path) as conn:
                result = doc_search.search(
                    conn, q, k=k,
                    project_id=self.project_id or None,
                )
        except Exception as exc:  # noqa: BLE001 - one readable line
            logger.debug("doc_search failed", exc_info=True)
            return ToolResult(
                success=False, output="",
                error=(f"document search failed: {type(exc).__name__}: {exc} "
                       f"— the index may need a rebuild; doc_read still works "
                       f"per file."),
            )

        hits = result.get("hits") or []
        status = result.get("status") or "ok"
        meta = {
            "status": status,
            "hits": len(hits),
            "index": result.get("index"),
            "vector_enabled": result.get("vector_enabled", False),
            "note": result.get("note", ""),
        }
        if not hits:
            # Never a silent empty list: say WHY there is nothing.
            reason = result.get("note") or (
                "no indexed document mentions that — try different wording, "
                "or read the file directly with doc_read"
            )
            return ToolResult(
                success=True,
                output=f"(no matches for {q!r}: {reason})",
                metadata=meta,
            )

        lines = [f"# doc_search: {q!r} — {len(hits)} fragment(s)"
                 f" (index: {result.get('index')})"]
        for i, hit in enumerate(hits, start=1):
            snippet = (hit.get("snippet") or "").strip()
            if len(snippet) > MAX_SNIPPET_CHARS:
                snippet = snippet[:MAX_SNIPPET_CHARS] + " …"
            lines.append(
                f"\n[{i}] {hit.get('file') or hit.get('file_id') or '?'}"
                f"  (score {hit.get('score')}, {hit.get('mode') or 'keyword'})"
                f"\n{snippet}"
            )
        if result.get("note"):
            lines.append(f"\n({result['note']})")
        return ToolResult(success=True, output="\n".join(lines), metadata=meta)
