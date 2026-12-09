"""``make_document`` -- turn database rows into a md / xlsx / pdf deliverable.

The user's requirement, in one sentence: a WeChat bot that may only *read* a
database must still be able to hand back a markdown note, an Excel sheet or a
PDF built from what it read. The read half is the ``terminal`` screen
(``kairos.data_guard``); this tool is the write half, and it is the whole reason
the read-only data档 does not have to cripple the bot:

* the query it runs is judged by the **same** whitelist the command-line screen
  uses (:func:`kairos.data_guard.classify_sql_statement`), so ``UPDATE ...`` is
  refused with the same readable reason and never reaches the database;
* the SQLite connection is opened with ``mode=ro``, so the file cannot be
  written even if a statement slipped past the whitelist;
* the document is written inside the project root, through the same
  ``_resolve_safe`` fence every other file tool uses.

Capabilities: ``READ_FILE`` (the database file) + ``WRITE_FILE`` (the
document). No process execution and no network -- which is exactly why it works
in the shipped, sandboxed default (where ``terminal`` may not run ``python``).
"""
from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any, List, Optional

from kairos.capabilities import Capability
from kairos.docgen import PDFFontUnavailableError, read_sqlite_rows, write_document
from kairos.tools.base import INTENT_READ, BaseTool, ToolResult

logger = logging.getLogger(__name__)

#: Formats this tool writes, and the extension each one gets.
FORMAT_SUFFIXES = {"md": ".md", "markdown": ".md", "xlsx": ".xlsx", "pdf": ".pdf"}


class MakeDocumentTool(BaseTool):
    """Build a md / xlsx / pdf document from rows read out of a database."""

    name = "make_document"
    description = (
        "Turn tabular data into a real deliverable file (.md, .xlsx or .pdf) "
        "inside the project directory. Give the data either as `db` + `query` "
        "(a SQLite file and a read-only SELECT) or as `rows` (a JSON array of "
        "objects or arrays). Only read statements are accepted: this tool can "
        "read a database and report it, never change it. Use it instead of "
        "running python/pandoc, which the sandbox may not allow. Chinese (CJK) "
        "text works in all three formats: the PDF embeds a CJK font taken from "
        "the fonts already installed on this machine, so no font is shipped. "
        "If the machine has no such font the PDF is refused with a reason "
        "rather than written with '?' placeholders."
    )
    capabilities = frozenset({Capability.READ_FILE, Capability.WRITE_FILE})
    max_output = 4000

    def to_schema(self) -> dict:
        return {
            "name": self.name,
            "description": self.description,
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": ("Where to write the document, relative "
                                        "to the project directory. The "
                                        "extension is added from `format` when "
                                        "the path has none."),
                    },
                    "format": {
                        "type": "string",
                        "enum": ["md", "xlsx", "pdf"],
                        "description": "Document format to write.",
                    },
                    "db": {
                        "type": "string",
                        "description": ("Path to a SQLite database file (read "
                                        "only). Use this with `query`."),
                    },
                    "query": {
                        "type": "string",
                        "description": ("A read-only SQL statement (SELECT / "
                                        "WITH ... SELECT / PRAGMA ...). Any "
                                        "write statement is refused."),
                    },
                    "rows": {
                        "type": "array",
                        "description": ("The data, if it did not come from a "
                                        "database: a JSON array of objects "
                                        "({\"col\": value}) or arrays."),
                    },
                    "columns": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Column order/names (optional).",
                    },
                    "title": {
                        "type": "string",
                        "description": "Document title (optional).",
                    },
                    "note": {
                        "type": "string",
                        "description": ("Free text under the title (md / pdf): "
                                        "e.g. the source and the query."),
                    },
                },
                "required": ["path", "format"],
            },
        }

    # -- helpers ---------------------------------------------------------

    def _rows_from_args(self, db: str, query: str,
                        rows: Any) -> tuple[List[List[Any]], List[str], str]:
        """``(rows, columns, source_note)`` from either the db or inline rows."""
        if db and query:
            try:
                # The database is a *read* (it may live outside the workspace
                # when the project's read scope allows it); the document written
                # below stays a *write*, confined to the workspace.
                db_path = self._resolve_safe(db, intent=INTENT_READ)
            except PermissionError as exc:
                raise ValueError(str(exc)) from exc
            if not db_path.is_file():
                raise ValueError(f"database file not found: {db}")
            try:
                columns, data = read_sqlite_rows(str(db_path), query)
            except ValueError:
                raise
            except Exception as exc:  # noqa: BLE001 - one readable line
                raise ValueError(
                    f"could not read {db}: {type(exc).__name__}: {exc}") from exc
            note = f"Source: `{db}` — query: `{query.strip()}`"
            return data, columns, note

        if rows is None:
            raise ValueError("give either `db` + `query` or `rows`")
        if isinstance(rows, str):
            try:
                rows = json.loads(rows)
            except (json.JSONDecodeError, TypeError) as exc:
                raise ValueError(f"`rows` is not valid JSON: {exc}") from exc
        if not isinstance(rows, list):
            raise ValueError("`rows` must be a JSON array")
        return rows, [], ""

    # -- execute ---------------------------------------------------------

    async def execute(self, path: str = "", format: str = "",  # noqa: A002
                      db: str = "", query: str = "", rows: Any = None,
                      columns: Optional[List[str]] = None, title: str = "",
                      note: str = "", **kwargs) -> ToolResult:
        fmt = (format or "").strip().lower().lstrip(".")
        if fmt not in FORMAT_SUFFIXES:
            return ToolResult(
                success=False, output="",
                error=(f"unsupported format {format!r}: use md, xlsx or pdf"))
        if not path:
            return ToolResult(success=False, output="",
                              error="`path` is required")
        try:
            out_path = self._resolve_safe(path)
        except PermissionError as exc:
            return ToolResult(success=False, output="", error=str(exc))
        if not out_path.suffix:
            out_path = out_path.with_suffix(FORMAT_SUFFIXES[fmt])

        try:
            data, cols, source_note = self._rows_from_args(db, query, rows)
        except ValueError as exc:
            # A refused write statement lands here: say whose rule refused it.
            return ToolResult(success=False, output="", error=str(exc))

        if not data:
            # An empty result is not a failure, but an empty *document* is
            # useless: write the header so the file is still a valid document
            # and say so plainly in the result.
            logger.info("make_document: no rows (%s) for %s", fmt, out_path)

        note = "\n".join(x for x in (source_note, note) if x)
        try:
            meta = write_document(fmt, data, out_path, title=title,
                                  columns=cols or columns, note=note)
        except PDFFontUnavailableError as exc:
            # A PDF that would have to say '?' is not written at all: the reason
            # goes back to the caller, and the log carries the searched paths.
            logger.error("make_document: refused to write %s: %s", out_path, exc)
            return ToolResult(success=False, output="", error=f"refused: {exc}")
        except ValueError as exc:
            return ToolResult(success=False, output="", error=str(exc))
        except Exception as exc:  # noqa: BLE001 - one readable line, not a crash
            return ToolResult(success=False, output="",
                              error=(f"could not write {out_path.name}: "
                                     f"{type(exc).__name__}: {exc}"))

        meta["rows"] = len(data)
        out = (f"Wrote {meta['format']} document: {out_path.name} "
               f"({meta['bytes']} bytes, {meta['rows']} data row(s), "
               f"{meta['columns']} column(s))")
        font = meta.get("pdf_font") or {}
        if font:
            out += (f"; text drawn with {Path(font['file']).name} (embedded "
                    f"subset of a font already installed on this machine)")
        if meta.get("pdf_missing_glyphs"):
            out += (f"; {meta['pdf_missing_glyphs']} character(s) have no glyph "
                    f"in that font and were left blank")
        meta = {**meta, "path": str(out_path),
                "relative_path": str(_rel(out_path, self._allowed_root))}
        logger.info("make_document: %s -> %s (%d bytes, %d rows)",
                    fmt, out_path, meta["bytes"], len(data))
        return ToolResult(success=True, output=out, metadata=meta)


def _rel(path: Path, root: Path) -> Path:
    try:
        return path.relative_to(root)
    except ValueError:
        return path
