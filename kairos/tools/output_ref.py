"""Recoverable tool-output elision.

An elided tool body used to leave only "re-run the tool if you still need it",
which costs a whole tool turn and re-reads a file that may since have changed.
This module gives every elided body a session-scoped ``ref`` plus a tiny tool
that retrieves the exact original text — "re-run" becomes "fetch".

The store is in-memory only: no database change, no new on-disk state, and a
restart simply starts with an empty store (old refs then answer "not found").
"""
from __future__ import annotations

import threading
from collections import OrderedDict
from typing import Optional

from kairos.capabilities import Capability
from kairos.tools.base import INTENT_READ, BaseTool, ToolResult

ELIDED_PLACEHOLDER_WITH_REF = (
    "[{tool} output elided to save context — {chars} chars removed. "
    "Retrieve the full text with output_ref_get(ref=\"{ref}\"); "
    "do NOT re-run the tool.]"
)


class OutputRefStore:
    """Bounded, thread-safe registry of elided tool bodies."""

    def __init__(self, max_entries: int = 256) -> None:
        self._entries: "OrderedDict[str, tuple[str, str]]" = OrderedDict()
        self._counter = 0
        self._max = max_entries
        self._lock = threading.Lock()

    def put(self, tool_name: str, body: str) -> str:
        with self._lock:
            self._counter += 1
            ref = f"out-{self._counter}"
            self._entries[ref] = (tool_name, body)
            while len(self._entries) > self._max:
                self._entries.popitem(last=False)
            return ref

    def get(self, ref: str) -> Optional[str]:
        with self._lock:
            entry = self._entries.get(ref)
            return entry[1] if entry else None

    def tool_name(self, ref: str) -> Optional[str]:
        with self._lock:
            entry = self._entries.get(ref)
            return entry[0] if entry else None

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()

    def __len__(self) -> int:
        with self._lock:
            return len(self._entries)


#: One store per process. All agents share it so a ref minted in one lane can
#: still be resolved if the conversation is handed to another agent.
GLOBAL_OUTPUT_REF_STORE = OutputRefStore()


def make_stub(tool_name: str, chars: int, ref: str) -> str:
    return ELIDED_PLACEHOLDER_WITH_REF.format(
        tool=tool_name, chars=chars, ref=ref,
    )


class OutputRefGetTool(BaseTool):
    """Fetch the full text of a tool result that was elided for context."""

    name = "output_ref_get"
    description = (
        "Return the full original text of a tool result that was elided from "
        "the context. Pass the ref shown in the elision notice. Prefer this "
        "over re-running the tool: the original output is exact and free."
    )
    path_intent = INTENT_READ
    capabilities = frozenset({Capability.READ_FILE})

    def to_schema(self) -> dict:
        return {
            "name": self.name,
            "description": self.description,
            "parameters": {
                "type": "object",
                "properties": {
                    "ref": {
                        "type": "string",
                        "description": "The ref id from an elision notice, e.g. 'out-12'.",
                    },
                },
                "required": ["ref"],
            },
        }

    async def execute(self, ref: str = "", **kwargs) -> ToolResult:
        if not ref:
            return ToolResult(success=False, output="", error="ref is required")
        body = GLOBAL_OUTPUT_REF_STORE.get(ref)
        if body is None:
            return ToolResult(
                success=False, output="",
                error=(f"ref {ref!r} not found — the session may have restarted. "
                       "Re-run the tool to get the current output."),
            )
        return ToolResult(success=True, output=body,
                          metadata={"ref": ref, "chars": len(body)})


__all__ = [
    "ELIDED_PLACEHOLDER_WITH_REF", "OutputRefStore",
    "GLOBAL_OUTPUT_REF_STORE", "make_stub", "OutputRefGetTool",
]
