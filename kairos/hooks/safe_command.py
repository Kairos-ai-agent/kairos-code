"""Allowlisted, shell-free parsing of hook command strings.

Hook commands used to be handed to a shell (via a shell-mode subprocess
call). A command registered via the API or a YAML file could therefore inject
arbitrary shell syntax and run any program — an indirect RCE. This module
turns a command string into an ``argv`` list that is safe to pass to
``exec``-style subprocess APIs:

* no shell metacharacters (no chaining, redirection, substitution, globs),
* a small explicit allowlist of executable basenames,
* no batch/shell-script executables and no shell interpreters,
* no inline-code flags for interpreters (``-c``, ``-e``, ``/c`` ...), which
  closes the ``python -c "..."`` / ``node -e "..."`` hole (security P2-3).

The returned list is meant for ``subprocess.run(argv, shell=False)`` and
``asyncio.create_subprocess_exec(*argv)``. Never pass it to a shell. This
policy does not sandbox what an *allowed* executable does; it only guarantees
the command string cannot smuggle extra programs or shell syntax past parsing.
"""
from __future__ import annotations

import os
import shlex

#: Executables a hook may invoke, by lower-cased basename with any ``.exe``
#: suffix removed. Public so tests and operators can assert the exact policy.
SAFE_HOOK_EXECUTABLES = frozenset({
    "python", "python3", "py", "node", "npm", "npx", "pnpm", "yarn",
    "uv", "uvx", "git", "pytest", "ruff", "mypy", "black", "eslint",
    "prettier", "tsc", "go", "cargo", "echo", "true", "false", "curl",
    "wget", "kairos",
})

# Characters meaningful to a shell. Commands are NOT run through a shell, so
# any of these in the raw string is a sign of an attempted injection. Checked
# on the raw text *before* shlex parsing so quoting cannot hide them.
_FORBIDDEN_CHARS = frozenset(";|&$><\n\r`(){}!*?")

# Extensions that execute a script rather than a vetted binary.
_BANNED_SCRIPT_EXTS = (".bat", ".cmd", ".ps1", ".sh")

# Shell interpreters exist to run arbitrary command strings; never allow one
# as the executable.
_BANNED_SHELLS = frozenset({"cmd", "bash", "sh", "powershell", "pwsh"})

# Inline-code flags. Exact match plus a prefix match (to also catch the glued
# ``-c"code"`` / ``-enc....`` forms that shlex leaves as a single token).
_INLINE_EXEC_FLAGS = frozenset({
    "-c", "-e", "--eval", "-command", "-encodedcommand", "-enc", "/c", "/k",
})
_INLINE_FLAG_PREFIXES = ("-c", "-e", "/c", "/k", "-command", "-enc",
                         "-encodedcommand", "--eval")

_MAX_COMMAND_LEN = 4000


def _basename(token: str) -> str:
    """Lower-cased executable basename without a trailing ``.exe``."""
    name = token.replace("\\", "/").rsplit("/", 1)[-1].lower()
    if name.endswith(".exe"):
        name = name[:-4]
    return name


def safe_hook_argv(command: str) -> list[str]:
    """Parse *command* into a safe ``argv`` list, or raise ``ValueError``.

    ``ValueError`` messages are deliberately generic (they never echo the raw
    command) so they can be surfaced in API error details without leaking the
    submitted payload.
    """
    if not isinstance(command, str):
        raise ValueError("hook command must be a string")
    if not command or not command.strip():
        raise ValueError("hook command is empty")
    if len(command) > _MAX_COMMAND_LEN:
        raise ValueError("hook command exceeds 4000 characters")
    if any(ch in _FORBIDDEN_CHARS for ch in command):
        raise ValueError("hook command contains forbidden shell metacharacters")

    # On Windows, shlex (posix mode) treats a backslash as an escape character
    # and would mangle ``C:\\path\\to\\script.py``. Normalise to forward slashes
    # first so parsing — and the resulting argv — is identical on every OS.
    text = command.replace("\\", "/") if os.name == "nt" else command

    try:
        argv = shlex.split(text, posix=True)
    except ValueError as exc:
        raise ValueError(f"hook command could not be parsed: {exc}") from exc
    if not argv:
        raise ValueError("hook command is empty")

    exe = _basename(argv[0])
    if any(argv[0].lower().endswith(ext) for ext in _BANNED_SCRIPT_EXTS):
        raise ValueError("script executables (.bat/.cmd/.ps1/.sh) are not allowed")
    if exe in _BANNED_SHELLS:
        raise ValueError("shell interpreters are not allowed as hook executables")
    if exe not in SAFE_HOOK_EXECUTABLES:
        raise ValueError(f"executable '{exe}' is not in the hook allowlist")

    for arg in argv[1:]:
        low = arg.lower()
        if low in _INLINE_EXEC_FLAGS or low.startswith(_INLINE_FLAG_PREFIXES):
            raise ValueError("inline execution flags are not allowed in hook commands")

    return argv
