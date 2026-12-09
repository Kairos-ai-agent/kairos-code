"""Tolerant ``old_text`` matching for file_edit_replace / multi_edit.

Motivation: an exact ``old_text not in content`` check fails on a trailing
space, CRLF line endings or a full-width colon copied from a model's reply.
The old behaviour forced the Coder to re-read the file and retry — one whole
tool turn spent on a purely cosmetic difference.

Four escalation levels, all resolved against the ORIGINAL text so the returned
span is exact and the replacement never changes surrounding whitespace:

1. ``exact``            — byte-for-byte ``str.find``
2. ``line-whitespace``  — trailing spaces/tabs and CRLF tolerated
3. ``whitespace``       — any whitespace run tolerated
4. ``unicode-punctuation`` — level 3 plus full/half-width punctuation

The tool interface (``old_text``/``new_text``) is deliberately unchanged: a
``*** Begin Patch`` style primitive only works when the model was trained on
it, and Kairos runs against five different providers.
"""
from __future__ import annotations

import re
from typing import Optional, Tuple

LEVEL_EXACT = "exact"
LEVEL_LINE_WHITESPACE = "line-whitespace"
LEVEL_WHITESPACE = "whitespace"
LEVEL_UNICODE_PUNCTUATION = "unicode-punctuation"

MATCH_LEVELS = (
    LEVEL_EXACT,
    LEVEL_LINE_WHITESPACE,
    LEVEL_WHITESPACE,
    LEVEL_UNICODE_PUNCTUATION,
)

#: Full-width <-> half-width punctuation pairs seen in model-generated patches.
_PUNCT_PAIRS = (
    "＝=", "（）()", "，,", "；;", "：:", "！!", "？?", "～~",
    "“”\"\"", "‘’''", "【】[]", "、,", "。.", "｛｝{}", "＜＞<>",
)
_PUNCT_ALTERNATIVES: dict[str, str] = {}
for _pair in _PUNCT_PAIRS:
    for _ch in _pair:
        _alts = "".join(sorted({c for c in _pair if c != _ch}))
        _PUNCT_ALTERNATIVES[_ch] = _PUNCT_ALTERNATIVES.get(_ch, "") + _alts


def _punct_pattern(ch: str, enabled: bool) -> str:
    if enabled and ch in _PUNCT_ALTERNATIVES:
        alts = "".join(sorted(set(_PUNCT_ALTERNATIVES[ch])))
        return "(?:[" + re.escape(ch + alts) + "])"
    return re.escape(ch)


def _pattern(old_text: str, level: str) -> Optional[re.Pattern]:
    """Compile a regex that finds ``old_text`` in the original file text."""
    if not old_text:
        return None
    if level == LEVEL_LINE_WHITESPACE:
        lines = old_text.split("\n")
        parts = []
        for i, line in enumerate(lines):
            if i:
                parts.append(r"\r?\n")
            parts.append(re.escape(line.rstrip(" \t\r")) + r"[ \t]*")
        return re.compile("".join(parts), re.DOTALL)
    if level in (LEVEL_WHITESPACE, LEVEL_UNICODE_PUNCTUATION):
        punct = level == LEVEL_UNICODE_PUNCTUATION
        pieces: list[str] = []
        i = 0
        while i < len(old_text):
            ch = old_text[i]
            if ch.isspace():
                while i < len(old_text) and old_text[i].isspace():
                    i += 1
                pieces.append(r"\s*")
                continue
            pieces.append(_punct_pattern(ch, punct))
            i += 1
        return re.compile("".join(pieces), re.DOTALL)
    return None


def match_and_replace(
    content: str, old_text: str, new_text: str,
) -> Tuple[Optional[str], str, str]:
    """Return ``(new_content, level, error)``.

    ``new_content`` is ``None`` on failure. On success ``level`` records which
    rung matched, so callers can report it in ``ToolResult.metadata`` and we
    can measure how often the model's patches need tolerance.
    """
    if not old_text:
        return None, "", "old_text is empty"
    if old_text in content:
        return content.replace(old_text, new_text, 1), LEVEL_EXACT, ""
    for level in MATCH_LEVELS[1:]:
        pattern = _pattern(old_text, level)
        if pattern is None:
            continue
        try:
            found = pattern.search(content)
        except re.error:
            continue
        if found is None:
            continue
        start, end = found.span()
        if end <= start:
            continue
        return content[:start] + new_text + content[end:], level, ""
    return None, "", "old_text not found in file (all 4 match levels tried)"


__all__ = [
    "LEVEL_EXACT", "LEVEL_LINE_WHITESPACE", "LEVEL_WHITESPACE",
    "LEVEL_UNICODE_PUNCTUATION", "MATCH_LEVELS", "match_and_replace",
]
