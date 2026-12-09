"""Normalise model-produced tool-call arguments before dispatch.

Why this exists
--------------
Real chat history showed a steady stream of ``terminal: No command provided``
failures. The calls that produced them were not empty by intent -- the model
had written the arguments in a shape this codebase did not accept::

    {"arguments": "dir"}
    {"args": "python -c \"...\""}
    {"parameter=arguments": "{\"command\": \"...\"}"}
    {"{}": true}
    "{\"command\": \"echo hi\"}"      (a JSON *string*, not an object)

``AgentToolMixin._dispatch_tool_with_args`` only unwrapped the last case
(``json.loads`` on a string). Everything else reached ``tool.execute(**args)``:
the tool either ran on its defaults (``command=""`` -> "No command provided")
or raised ``TypeError: unexpected keyword argument``. Both were recorded as a
failed step even though the model had supplied a usable command.

Strategy (deliberately conservative)
------------------------------------
* A well-formed argument dict is returned **byte-for-byte unchanged**. No
  alias rewriting, no key filtering, no behaviour change for working calls.
* Only when the payload looks malformed (wrapper keys, junk keys, no known
  parameter, empty dict) do we unwrap, rename aliases and drop keys the
  tool's ``execute`` signature cannot accept.
* If we still cannot produce a usable call we return an explicit error that
  names the expected parameters. We never let a malformed call silently run
  on defaults -- that teaches the model the bad shape is fine.

Pure Python, no third-party dependencies, no I/O. Safe to unit-test directly.
"""

from __future__ import annotations

import inspect
import json
import logging
import re
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional

__all__ = ["NormalizedArgs", "normalize_tool_arguments"]

logger = logging.getLogger(__name__)


#: Keys some providers use to wrap the *real* arguments object. ``name`` is
#: included because a whole function-call object is sometimes nested inside
#: ``arguments`` (``{"name": "terminal", "arguments": {...}}``).
_WRAPPER_KEYS = frozenset({
    "arguments", "args", "parameters", "kwargs", "params",
    "parameter=arguments", "tool_input", "input",
})

#: Provider-specific aliases seen in the wild. Only applied when the canonical
#: key is absent, and the alias key is removed so ``execute(**args)`` does not
#: raise ``unexpected keyword argument``.
_ALIASES: Dict[str, Dict[str, str]] = {
    "terminal": {
        "cmd": "command", "shell": "command", "command_line": "command",
        "script": "command", "text": "command", "argv": "command",
        "workdir": "cwd", "directory": "cwd", "dir": "cwd",
    },
    "file_read": {
        "file": "path", "filename": "path", "file_path": "path",
        "filepath": "path", "target": "path",
    },
    "file_write": {
        "file": "path", "filename": "path", "file_path": "path",
        "filepath": "path", "text": "content", "data": "content",
        "body": "content",
    },
    "file_edit_replace": {
        "file": "path", "filename": "path", "file_path": "path",
        "filepath": "path", "old": "old_text", "new": "new_text",
    },
    "grep": {
        "query": "pattern", "text": "pattern", "regex": "pattern",
        "file": "path", "directory": "path", "target": "path",
    },
    "find": {
        "query": "pattern", "text": "pattern", "directory": "path",
    },
    "python_run": {
        "script": "code", "source": "code", "text": "code",
    },
}

#: A key that is not a Python identifier, or contains ``=``/braces, is almost
#: always a provider artefact rather than a real parameter name.
_JUNK_KEY = re.compile(r"[^A-Za-z0-9_]|[={}]")

#: One message for every way a terminal call can arrive without a command, so
#: the model always reads the same instruction (and the UI one stable line).
_TERMINAL_EMPTY_COMMAND = (
    "terminal requires a non-empty 'command' argument. Re-issue the "
    "call as {\"command\": \"<your shell command>\"}.")


def _terminal_command_missing(args: Dict[str, Any]) -> bool:
    """True when ``args`` is a terminal call with no usable command.

    Shape-valid is not the same as usable: ``{"command": ""}`` and
    ``{"command": "   "}`` pass every structural check above and then run the
    tool on its default, which is the exact "No command provided" failure this
    module exists to kill. The payload is checked, not just the shape.
    """
    return not str(args.get("command") or "").strip()


@dataclass
class NormalizedArgs:
    """Result of :func:`normalize_tool_arguments`.

    ``args`` is ``None`` only when ``error`` is set. ``fixes`` lists what was
    repaired, for logging/telemetry; it is empty for well-formed calls.
    """

    args: Optional[Dict[str, Any]] = None
    error: Optional[str] = None
    fixes: List[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.args is not None and self.error is None


def _accepted_params(tool: Any) -> tuple[set[str], bool]:
    """``(parameter names of execute, accepts **kwargs)``; empty set if unknown."""
    try:
        sig = inspect.signature(tool.execute)
    except (TypeError, ValueError, AttributeError):
        return set(), True  # unknown shape -> do not filter anything
    names = {n for n in sig.parameters if n != "self"}
    accepts_kwargs = any(
        p.kind is inspect.Parameter.VAR_KEYWORD
        for p in sig.parameters.values()
    )
    return names, accepts_kwargs


def _parse_payload(value: Any) -> Any:
    """Turn a wrapped payload into something dict-like or a plain string."""
    if isinstance(value, str):
        stripped = value.strip()
        if stripped.startswith("{") or stripped.startswith("["):
            try:
                return json.loads(stripped)
            except (json.JSONDecodeError, ValueError) as exc:
                # Not JSON after all — keep the raw string; the caller treats
                # the value as text.
                logger.debug("payload looked like JSON but failed to parse: %s",
                             exc)
        return value
    return value


def _unwrap(args: Dict[str, Any], fixes: List[str]) -> Dict[str, Any]:
    """Peel one layer of provider wrapper off ``args``."""
    out = dict(args)
    for key in list(out):
        if key not in _WRAPPER_KEYS and not _JUNK_KEY.search(key):
            continue
        payload = _parse_payload(out.pop(key))
        fixes.append(f"unwrapped {key!r}")
        if isinstance(payload, dict):
            # A full function-call object carries its own "arguments".
            if "arguments" in payload and len(payload) <= 3 and "name" in payload:
                inner = _parse_payload(payload["arguments"])
                if isinstance(inner, dict):
                    payload = inner
            for k, v in payload.items():
                out.setdefault(k, v)
        elif isinstance(payload, str) and payload.strip():
            out.setdefault("_positional", payload)
    return out


def _apply_aliases(tool_name: str, args: Dict[str, Any],
                   accepted: Iterable[str], fixes: List[str]) -> Dict[str, Any]:
    out = dict(args)
    aliases = dict(_ALIASES.get(tool_name, {}))
    # Generic fallbacks, but only when the tool has no specific mapping and
    # the canonical key is actually accepted by ``execute``.
    for rename in ("command", "path", "content", "code", "pattern", "cwd"):
        if rename in accepted:
            for alias in (f"{rename}_str", f"{rename}_text"):
                aliases.setdefault(alias, rename)
    for alias, canonical in aliases.items():
        if alias in out and canonical not in out:
            out[canonical] = out.pop(alias)
            fixes.append(f"renamed {alias!r}->{canonical!r}")
    return out


def _positional_to_command(tool_name: str, args: Dict[str, Any],
                           accepted: Iterable[str], fixes: List[str]) -> Dict[str, Any]:
    """A bare string payload becomes the tool's primary parameter."""
    out = dict(args)
    value = out.pop("_positional", None)
    if value is None or not isinstance(value, str):
        return out
    primary = next(
        (n for n in ("command", "code", "pattern", "content", "path")
         if n in accepted), None)
    if primary is None or primary in out:
        return out
    out[primary] = value
    fixes.append(f"bare payload -> {primary!r}")
    return out


def normalize_tool_arguments(tool_name: str, raw: Any,
                             tool: Any = None) -> NormalizedArgs:
    """Return a dispatchable argument dict, or an explicit error to send back.

    ``raw`` is ``ToolCall.arguments`` (dict or JSON string). ``tool`` is the
    matching ``BaseTool`` instance; it is optional, and when omitted no
    signature-based filtering or aliases relying on ``accepted`` are applied.
    """
    fixes: List[str] = []

    # 1. Strings: parse once, tolerating a markdown fence around the JSON.
    args = raw
    if isinstance(args, str):
        text = args.strip()
        if text.startswith("```"):
            text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text).strip()
        try:
            args = json.loads(text)
            fixes.append("parsed JSON string")
        except (json.JSONDecodeError, ValueError) as exc:
            return NormalizedArgs(
                error=(f"arguments for {tool_name} were not valid JSON ({exc}). "
                       f"Re-issue the call with a single JSON object of named "
                       f"parameters."))
    if args is None:
        args = {}
    if not isinstance(args, dict):
        return NormalizedArgs(error=(
            f"arguments for {tool_name} must be a JSON object, got "
            f"{type(args).__name__}. Re-issue the call with a single JSON "
            f"object of named parameters."))
    # NOTE: an EMPTY dict is legitimate. Zero-argument tools (MCP ``list``,
    # ``git status`` wrappers, ``write_todos`` with no diff) all send ``{}``.
    # Refusing it here would stop those tools from ever running.

    accepted, accepts_kwargs = _accepted_params(tool) if tool is not None else (set(), True)
    known = {k for k in args if k in accepted} if accepted else set(args.keys())

    # 2. Well-formed calls pass through untouched. This is the overwhelming
    #    majority; keeping it byte-identical avoids changing gate/telemetry.
    has_wrapper = any(
        k in _WRAPPER_KEYS or _JUNK_KEY.search(k) for k in args
    )
    has_unknown = bool(accepted) and bool(set(args) - accepted) and not accepts_kwargs
    if not has_wrapper and not has_unknown and known:
        if tool_name == "terminal" and _terminal_command_missing(args):
            return NormalizedArgs(error=_TERMINAL_EMPTY_COMMAND)
        return NormalizedArgs(args=dict(args), fixes=fixes)

    # 3. Malformed: unwrap, rename, map a bare payload, then drop what the
    #    tool's signature cannot accept.
    out = _unwrap(args, fixes)
    out = _apply_aliases(tool_name, out, accepted, fixes)
    out = _positional_to_command(tool_name, out, accepted, fixes)
    out.pop("name", None)  # a nested function-call object, never a parameter

    if accepted and not accepts_kwargs:
        dropped = sorted(set(out) - accepted)
        for key in dropped:
            out.pop(key, None)
        if dropped:
            fixes.append("dropped unknown keys: " + ", ".join(dropped[:6]))

    if not out:
        # Only refuse when the tool genuinely requires at least one argument.
        # A no-argument tool is perfectly happy with ``{}``.
        required: List[str] = []
        if tool is not None:
            try:
                required = [
                    n for n, p in inspect.signature(tool.execute).parameters.items()
                    if n != "self" and p.default is inspect.Parameter.empty
                    and p.kind not in (inspect.Parameter.VAR_KEYWORD,
                                      inspect.Parameter.VAR_POSITIONAL)
                ]
            except (TypeError, ValueError, AttributeError):
                required = []
        if required:
            expected = ", ".join(sorted(accepted)[:12]) or ", ".join(required[:12])
            return NormalizedArgs(error=(
                f"could not recover usable arguments for {tool_name}. Expected "
                f"named parameters such as: {expected}. Re-issue the call as a "
                f"single JSON object with those keys."))

    # 4. The specific failure we set out to kill: terminal running on its
    #    default empty command. Never dispatch that as a "real" call.
    if tool_name == "terminal" and _terminal_command_missing(out):
        return NormalizedArgs(error=_TERMINAL_EMPTY_COMMAND)

    return NormalizedArgs(args=out, fixes=fixes)
