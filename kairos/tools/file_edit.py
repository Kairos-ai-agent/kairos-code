"""File Edit Tool - writes or modifies files (sandboxed)."""

from __future__ import annotations

from typing import Any, Dict, Optional

from kairos.tools.base import BaseTool, ToolResult
from kairos.tools.edit_match import (
    LEVEL_EXACT,
    match_and_replace,
)

class FileEditTool(BaseTool):
    """Write or overwrite file contents inside the project directory.
    
    Creates the file if it doesn't exist, overwrites if it does.
    Always read the file first using file_read to understand its
    current state before writing. Creates parent directories as needed.
    
    Example usage:
        {"path": "src/new_file.py", "content": "# Python code here"}
    """

    name = "file_write"
    description = (
        "Create or overwrite a file with the given content. Use this for "
        "creating new files or replacing entire file contents. For targeted "
        "edits to existing files, prefer file_edit_replace or multi_edit."
    )

    def to_schema(self) -> dict:
        return {
            "name": self.name,
            "description": self.description,
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Path to the file to write (relative to project dir)"},
                    "content": {"type": "string", "description": "Content to write to the file"},
                },
                "required": ["path", "content"],
            },
        }

    async def execute(self, path: str = "", content: str = "", **kwargs) -> ToolResult:
        try:
            file_path = self._resolve_safe(path)
        except PermissionError as e:
            return ToolResult(success=False, output="", error=str(e))
        # R38.6 §30: auto-checkpoint BEFORE the write. A failed
        # snapshot is logged but never blocks the write — we
        # don't want a permission bug in the checkpointer to
        # brick the agent.
        snap_err: Optional[str] = None
        if self._checkpointer is not None:
            snap_err = self._checkpointer.before_write(path)
        try:
            file_path.parent.mkdir(parents=True, exist_ok=True)
            file_path.write_text(content, encoding="utf-8")
            # Invalidate the per-round read cache so a read-after-write in the
            # same round doesn't return the stale pre-edit contents.
            self._invalidate_cache(path, file_path)
            meta: Dict[str, Any] = {"bytes_written": len(content)}
            if snap_err:
                meta["auto_checkpoint_error"] = snap_err
            return ToolResult(
                success=True,
                output=f"File written: {path} ({len(content)} bytes)",
                metadata=meta,
            )
        except PermissionError as e:
            return ToolResult(success=False, output="", error=str(e))
        except Exception as e:
            return ToolResult(success=False, output="", error=str(e))

class FileEditReplaceTool(BaseTool):
    """Replace text in a file inside the project directory."""

    name = "file_edit_replace"
    description = (
        "Replace the FIRST occurrence of old_text with new_text in a file. "
        "Exact matching is tried first; trailing whitespace, CRLF, indentation "
        "and full/half-width punctuation differences are tolerated as a "
        "fallback. For multiple replacements across files, use multi_edit."
    )

    def to_schema(self) -> dict:
        return {
            "name": self.name,
            "description": self.description,
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Path to the file"},
                    "old_text": {"type": "string", "description": "Text to find and replace (exact match preferred; whitespace/punctuation tolerated)"},
                    "new_text": {"type": "string", "description": "Replacement text"},
                },
                "required": ["path", "old_text", "new_text"],
            },
        }

    async def execute(self, path: str = "", old_text: str = "", new_text: str = "", **kwargs) -> ToolResult:
        try:
            file_path = self._resolve_safe(path)
        except PermissionError as e:
            return ToolResult(success=False, output="", error=str(e))

        if not file_path.exists():
            return ToolResult(success=False, output="", error=f"File not found: {path}")

        # R38.6 §30: auto-checkpoint BEFORE the read-modify-write
        # cycle so a single restore can undo the whole edit.
        snap_err: Optional[str] = None
        if self._checkpointer is not None:
            snap_err = self._checkpointer.before_write(path)
        try:
            content = file_path.read_text(encoding="utf-8")
            replaced, level, err = match_and_replace(content, old_text, new_text)
            if replaced is None:
                return ToolResult(success=False, output="", error=err)
            file_path.write_text(replaced, encoding="utf-8")
            self._invalidate_cache(path, file_path)
            meta: Dict[str, Any] = {"path": path, "match_level": level}
            if snap_err:
                meta["auto_checkpoint_error"] = snap_err
            note = "" if level == LEVEL_EXACT else f" (matched via {level})"
            return ToolResult(success=True,
                               output=f"Replaced text in {path}{note}",
                               metadata=meta)
        except Exception as e:
            return ToolResult(success=False, output="", error=str(e))

class MultiEditTool(BaseTool):
    """Apply many edits across many files in a single call.

    Each edit is {path, old_text, new_text}. Edits are applied in order; on
    the first failure the whole call returns an error and the file is left
    in whatever state the partial edits produced (we don't roll back —
    that would require tracking original contents and writing them back,
    which is expensive and the Coder can retry).

    Designed to mirror the agentic CLI's MultiEdit: one round-trip, atomic-ish,
    and the Reviewer can see all changes in one tool invocation.
    """

    name = "multi_edit"
    description = (
        "Apply multiple text replacements across multiple files in one call. "
        "Each edit has path, old_text, and new_text. Edits are applied in order. "
        "If any edit fails, the whole call returns an error but partial edits "
        "remain applied. Whitespace and punctuation differences are tolerated. "
        "Use this for coordinated changes across multiple files."
    )

    def to_schema(self) -> dict:
        return {
            "name": self.name,
            "description": self.description,
            "parameters": {
                "type": "object",
                "properties": {
                    "edits": {
                        "type": "array",
                        "description": "List of edits to apply, in order. Each edit has path, old_text, and new_text.",
                        "items": {
                            "type": "object",
                            "properties": {
                                "path": {"type": "string",
                                         "description": "Path to the file (relative to project dir)"},
                                "old_text": {"type": "string"},
                                "new_text": {"type": "string"},
                            },
                            "required": ["path", "old_text", "new_text"],
                        },
                    },
                },
                "required": ["edits"],
            },
        }

    async def execute(self, edits: Optional[list] = None, **kwargs) -> ToolResult:
        if not edits:
            return ToolResult(success=False, output="", error="No edits provided")
        # R38.6 §30: snapshot every path that's about to be
        # modified, in one batch, BEFORE we touch anything. If
        # any single snapshot fails, we continue — a failed
        # checkpoint is logged but doesn't block the edit.
        snap_errors: dict = {}
        if self._checkpointer is not None and edits:
            for e in edits:
                p = e.get("path", "")
                if p and p not in snap_errors:
                    err = self._checkpointer.before_write(p)
                    if err:
                        snap_errors[p] = err
        applied = 0
        failed = []
        levels: Dict[str, int] = {}
        for i, e in enumerate(edits):
            try:
                path = e.get("path", "")
                old = e.get("old_text", "")
                new = e.get("new_text", "")
                fp = self._resolve_safe(path)
                if not fp.exists():
                    failed.append(f"#{i}: file not found: {path}")
                    continue
                content = fp.read_text(encoding="utf-8")
                replaced, level, err = match_and_replace(content, old, new)
                if replaced is None:
                    failed.append(f"#{i}: {err} in {path}")
                    continue
                fp.write_text(replaced, encoding="utf-8")
                self._invalidate_cache(path, fp)
                levels[level] = levels.get(level, 0) + 1
                applied += 1
            # ``exc``, not ``e``: the loop above binds ``e`` to the edit dict,
            # and Python deletes an ``except ... as e`` variable when the
            # block ends — which would delete the loop's own variable.
            except PermissionError as exc:
                failed.append(f"#{i}: permission denied ({exc})")
            except Exception as exc:
                failed.append(f"#{i}: {exc}")
        meta: Dict[str, Any] = {
            "applied": applied,
            "files": len({e.get('path', '') for e in edits}),
            "match_levels": levels,
        }
        if snap_errors:
            meta["auto_checkpoint_errors"] = snap_errors
        if failed:
            return ToolResult(
                success=False,
                output=f"Applied {applied}/{len(edits)} edits.",
                error="; ".join(failed),
                metadata=meta,
            )
        return ToolResult(
            success=True,
            output=f"Applied {applied} edits across {meta['files']} file(s).",
            metadata=meta,
        )
