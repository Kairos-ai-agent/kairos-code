"""GitTool — read-only git introspection (sandboxed).

Allows: status, diff, log, show, branch, add, commit.
Blocks: push, force-push, reset --hard on main, clean -fd.

The point: Reviewer needs `git diff` to grade changes; Coder needs
`git status` to see what's untracked. We don't want either agent pushing
to a remote without explicit user action.
"""

from __future__ import annotations

import asyncio
import os
import shlex
from pathlib import Path

from kairos.platform_flags import hidden_kwargs
from kairos.tools.base import BaseTool, ToolResult

# Subcommands we permit.
ALLOWED_SUBCMDS = {
    "status", "diff", "log", "show", "branch", "add", "commit",
    "rev-parse", "ls-files", "remote", "config",
}

# Args we never allow — even on otherwise-OK subcommands.
FORBIDDEN_ARGS = {
    "--force", "-f",            # force push etc.
    "--no-verify",              # skip hooks
    "--mirror",                 # mirror clone
    "push",                     # disallow pushes entirely
    "clean",                    # git clean -fd removes untracked
    "reset",                    # destructive
}

# `git config` is on the allowed-subcommand list because Reviewer reads
# settings with it. Writing the keys below is a different matter: each one
# turns a later, innocuous-looking git command into code execution or a
# rerouted network call (`git config core.sshCommand "<cmd>"` followed by
# `git fetch` runs `<cmd>`). Comparison is on the lowercased key, so casing
# cannot slip a grant past the check. Read-only `config --get` is unaffected.
_DANGEROUS_CONFIG_KEYS = frozenset({
    "core.sshcommand",
    "core.hookspath",
    "http.proxy",
    "core.pager",
})
_CONFIG_READ_FLAGS = frozenset({
    "--get", "--get-all", "--get-regexp", "--list", "-l",
})


def _is_dangerous_config_key(token: str) -> bool:
    """Whether ``token`` names a config key whose value is executed/reroutes."""
    base = token.lstrip("-").split("=", 1)[0].lower()
    if base in _DANGEROUS_CONFIG_KEYS:
        return True
    if base.startswith("alias."):
        return True
    # url.<base>.insteadOf rewrites remotes; spelling of <base> is irrelevant.
    if base.startswith("url.") and ".insteadof" in base:
        return True
    return False


def _config_file_outside_root(tokens: list, root: Path) -> bool:
    """A ``--file`` / ``-f`` target that resolves outside ``root``."""
    for i, tok in enumerate(tokens):
        target = ""
        if tok in ("--file", "-f"):
            target = tokens[i + 1] if i + 1 < len(tokens) else ""
        elif tok.startswith("--file="):
            target = tok.split("=", 1)[1]
        elif tok.startswith("-f") and len(tok) > 2:
            target = tok[2:]
        if not target:
            continue
        candidate = Path(os.path.expanduser(str(target)))
        resolved = candidate.resolve() if candidate.is_absolute() \
            else (root / candidate).resolve()
        try:
            resolved.relative_to(root)
        except ValueError:
            return True
    return False


class GitTool(BaseTool):
    name = "git"
    description = (
        "Run git commands for version control operations. Allowed subcommands: "
        "status, diff, log, show, branch, add, commit, rev-parse, ls-files, "
        "remote, config. Blocked: push, force operations, clean, reset. "
        "Use 'diff' to see changes, 'log' for history, 'status' for working tree state."
    )

    def to_schema(self) -> dict:
        return {
            "name": self.name,
            "description": self.description,
            "parameters": {
                "type": "object",
                "properties": {
                    "subcommand": {"type": "string",
                                   "description": "Git subcommand: status|diff|log|show|branch|add|commit|rev-parse|ls-files|remote|config"},
                    "args": {"type": "string",
                             "description": "Additional arguments to pass to git. Optional."},
                },
                "required": ["subcommand"],
            },
        }

    async def execute(self, subcommand: str = "", args: str = "",
                      **kwargs) -> ToolResult:
        if not subcommand:
            return ToolResult(success=False, output="", error="subcommand is required")
        sub = subcommand.strip()
        if sub not in ALLOWED_SUBCMDS:
            return ToolResult(success=False, output="", error=f"git subcommand '{sub}' is not allowed")

        # Tokenize args to inspect per-token. Use shlex (not str.split) so a
        # quoted arg like ``--format="%H %s"`` isn't split on the inner space.
        try:
            arg_tokens = shlex.split(args, posix=True) if args else []
        except Exception:
            return ToolResult(success=False, output="", error="could not parse args")

        for tok in arg_tokens:
            base = tok.lstrip("-").split("=")[0]
            if tok in FORBIDDEN_ARGS or base in FORBIDDEN_ARGS:
                return ToolResult(success=False, output="",
                                  error=f"git argument '{tok}' is forbidden")

        # P0-2: `config` may read, but must not write a key that executes code
        # or reroutes traffic on a later git call. An out-of-workspace --file
        # target is refused even for a read (it is how a value is smuggled in
        # from outside the sandbox in the first place).
        if sub == "config":
            root = Path(str(self._allowed_root)).resolve()
            if _config_file_outside_root(arg_tokens, root):
                return ToolResult(
                    success=False, output="",
                    error="git config --file/-f must stay inside the workspace")
            is_read = any(tok in _CONFIG_READ_FLAGS for tok in arg_tokens)
            if not is_read:
                for tok in arg_tokens:
                    if _is_dangerous_config_key(tok):
                        return ToolResult(
                            success=False, output="",
                            error=(f"git config key '{tok}' is forbidden: it "
                                   "can execute code or reroute network calls"))

        cmd = ["git", sub] + arg_tokens
        cwd = str(self._allowed_root)
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE, cwd=cwd,
                **hidden_kwargs(),
            )
            try:
                stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=30.0)
            except asyncio.TimeoutError:
                proc.kill()
                await proc.wait()
                return ToolResult(success=False, output="", error="git timed out after 30s")
            out = stdout.decode("utf-8", errors="replace")
            err = stderr.decode("utf-8", errors="replace")
            combined = out if not err else f"{out}\n[stderr]\n{err}"
            if len(combined) > 50000:
                combined = combined[:50000] + "\n... (truncated)"
            return ToolResult(
                success=proc.returncode == 0,
                output=combined,
                error=err if proc.returncode != 0 else None,
                metadata={"subcommand": sub, "return_code": proc.returncode},
            )
        except FileNotFoundError:
            return ToolResult(success=False, output="",
                              error="git is not installed or not on PATH")
        except Exception as e:
            return ToolResult(success=False, output="", error=str(e))