"""Structured rolling-summary template and deterministic compaction helpers.

Design sources — NousResearch/hermes-agent, MIT, Copyright (c) 2025 Nous Research:

* ``agent/context_compressor.py:4021`` — ``_summary_template_sections()``
* ``agent/context_compressor_prompt_rules.py:13`` — ``EPISTEMIC_STANCE_RULE``
* ``trajectory_compressor.py:375`` — ``_snap_boundary()``

Pure string / pure functions only. No provider, session DB or telemetry coupling.
"""
from __future__ import annotations

import re
from typing import Any, Sequence

#: The fixed section skeleton of a handoff document. A free-text summary loses
#: the difference between "done", "blocked" and "guessed"; this does not.
SUMMARY_SECTIONS = (
    "Goal",
    "Constraints & Preferences",
    "Completed Actions",
    "Active State",
    "Blocked",
    "Key Decisions",
    "Errors & Fixes",
    "Resolved Questions",
    "Relevant Files",
    "Critical Context",
    "Unverified / Working Hypotheses",
)

EPISTEMIC_STANCE_RULE = (
    "EPISTEMIC STANCE: never compress a guess into a fact. Anything the "
    "transcript only suspected, assumed or planned must stay explicitly "
    "marked as unverified, with the wording that marked it. Do not invent a "
    "date, a result or a decision that the transcript did not record."
)

TEMPORAL_ANCHORING_RULE = (
    "TEMPORAL ANCHORING: write completed actions in the past tense with their "
    "outcome. Never phrase a finished action as if it still needs doing. "
    "Active State is the present; Completed Actions is the past."
)

_SECTION_BODY = """## Goal
[The user's actual request, in one or two sentences. Quote the wording if the
user corrected the direction.]

## Constraints & Preferences
[Rules the user gave, plus constraints discovered in the work.]

## Completed Actions
[Numbered list of concrete actions, each with tool, target and outcome.
Format: N. ACTION target — outcome [tool: name]
Be specific: file paths, commands, line numbers, test counts, exact results.]

## Active State
[Working directory and branch; modified/created files; test status (X/Y
passing); running processes; environment details that matter.]

## Blocked
[Unresolved errors or blockers, with exact error messages.]

## Key Decisions
[Important technical decisions and WHY they were made, including approaches
that were rejected so they are not retried.]

## Errors & Fixes
[Errors hit during the compacted turns and how each was resolved. Pay special
attention to corrections the USER gave: quote the correction and record what
changed as a result.]

## Resolved Questions
[Questions that were settled, with the answer.]

## Relevant Files
[Files read, modified or created, each with a brief note.]

## Critical Context
[Specific values, error messages, configuration details or data that would be
lost without explicit preservation. NEVER include API keys, tokens, passwords
or credentials — write [REDACTED] instead.]

## Unverified / Working Hypotheses
[Anything still suspected rather than confirmed. If nothing, write "none".]
"""


def build_summary_prompt(
    transcript: str,
    prior: str = "",
    target_words: int = 350,
) -> str:
    """Build the rolling-summary request.

    ``prior`` is the previous summary; the model is asked to merge into it
    rather than restate it, which is what keeps a long run from re-losing the
    same facts every time compaction fires.
    """
    head = (
        "You are compressing a long agent transcript into a structured handoff "
        "document for the next turn. Fill in EVERY section below. Keep the "
        "section headings verbatim.\n\n"
        f"{_SECTION_BODY}\n"
        "Preserve, in this order: decisions made and the rationale; "
        "Decisions rejected and why; Files and paths created, changed or read; "
        "Commands and tools that worked with the exact invocation; errors hit "
        "and how they were resolved; Constraints and instructions the user "
        "gave; State of the work (finished vs in flight); open questions and "
        "remaining work; anything the next turn would otherwise redo.\n"
        "Drop: restated tool output, reasoning that led nowhere, and anything "
        "already visible in the files themselves.\n"
        f"Target ~{target_words} words total. Be CONCRETE — include file paths, "
        "command outputs, error messages, line numbers and specific values. "
        "Avoid vague descriptions like 'made some changes'.\n\n"
        f"{EPISTEMIC_STANCE_RULE}\n\n{TEMPORAL_ANCHORING_RULE}\n\n"
        "Write only the summary body. Do not include a preamble.\n\n"
    )
    if prior:
        return (
            head
            + "# Existing summary (merge into, do not repeat)\n"
            + f"{prior}\n\n# New turns to fold in\n{transcript}"
        )
    return head + f"# Turns to summarize\n{transcript}"


def _role(message: Any) -> str:
    if isinstance(message, dict):
        return str(message.get("role") or "")
    return str(getattr(message, "role", "") or "")


def _content(message: Any) -> str:
    if isinstance(message, dict):
        return str(message.get("content") or "")
    return str(getattr(message, "content", "") or "")


def _has_tool_calls(message: Any) -> bool:
    if isinstance(message, dict):
        return bool(message.get("tool_calls"))
    return bool(getattr(message, "tool_calls", None))


def snap_boundary(
    messages: Sequence[Any], idx: int,
    min_idx: int = 0, max_idx: int | None = None,
) -> int:
    """Move a compaction cut so it never splits a tool_call / tool_reply pair.

    ``_sanitize_memory`` repairs orphan tool messages *after* the fact; this
    avoids creating them in the first place. A cut landing on a ``tool``
    message moves back to the assistant message that opened the group; a cut
    just after an assistant message with ``tool_calls`` moves forward past all
    of its replies.
    """
    n = len(messages)
    hi = n if max_idx is None else min(max_idx, n)
    idx = max(max(0, min_idx), min(idx, hi))
    if idx >= n or idx <= 0:
        return idx
    if _role(messages[idx]) == "tool":
        while idx > min_idx and _role(messages[idx - 1]) == "tool":
            idx -= 1
        if idx > min_idx and _role(messages[idx - 1]) == "assistant":
            idx -= 1
    if (idx > 0 and _role(messages[idx - 1]) == "assistant"
            and _has_tool_calls(messages[idx - 1])):
        while idx < hi and _role(messages[idx]) == "tool":
            idx += 1
    return idx


_FILE_PATH_RE = re.compile(
    r"(?:[A-Za-z]:[\\/]|(?:\./|\.\./|/)?[\w.-]+[\\/])+[\w.-]+\.\w{1,6}"
)
_ERROR_RE = re.compile(
    r"(?:error|exception|traceback|failed|failure|fatal|denied|not found|"
    r"错误|失败|异常|拒绝)", re.I,
)


def deterministic_handoff(messages: Sequence[Any], max_chars: int = 2400) -> str:
    """A no-LLM summary for when the summariser is unavailable.

    Mechanical extraction only: the user's request, the most recent error
    lines and the file paths mentioned. It is deliberately less rich than an
    LLM summary, but it keeps compaction from becoming purely destructive.
    """
    parts: list[str] = ["## Goal", "[Recovered without an LLM summary call.]"]
    for m in messages:
        if _role(m) == "user":
            body = _content(m).strip()
            if body:
                parts.append(body[:600])
                break
    errors: list[str] = []
    paths: list[str] = []
    for m in messages:
        body = _content(m)
        if not body:
            continue
        for line in body.splitlines():
            line = line.strip()
            if not line:
                continue
            if _ERROR_RE.search(line) and len(errors) < 6:
                errors.append(line[:240])
            for match in _FILE_PATH_RE.finditer(body):
                if match.group(0) not in paths and len(paths) < 12:
                    paths.append(match.group(0))
    if errors:
        parts += ["", "## Errors & Fixes", "- " + "\n- ".join(errors)]
    if paths:
        parts += ["", "## Relevant Files", "- " + "\n- ".join(paths)]
    parts += ["", "## Unverified / Working Hypotheses",
              "- This handoff was generated mechanically; details may be incomplete."]
    text = "\n".join(parts)
    return text[:max_chars]


__all__ = [
    "SUMMARY_SECTIONS", "EPISTEMIC_STANCE_RULE", "TEMPORAL_ANCHORING_RULE",
    "build_summary_prompt", "snap_boundary", "deterministic_handoff",
]
