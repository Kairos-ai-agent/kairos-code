"""Terminal Tool - executes shell commands in a sandboxed directory."""

from __future__ import annotations

import asyncio
import logging
import os
import re
import shlex
import shutil
import time
from pathlib import Path
from typing import Any, Callable, List, Optional, Tuple

from kairos.access_control import is_full_access
from kairos.platform_flags import hidden_kwargs
from kairos.tools.base import BaseTool, ToolResult

logger = logging.getLogger(__name__)


def _data_guard_denial(command: str) -> Optional[str]:
    """The project's data read-only policy's ruling, or ``None``.

    Kept as a module-level indirection so a trimmed install (no
    ``kairos.data_guard``) keeps running with the screen absent, and so the
    one import never sits inside the hot path. It is consulted **before**
    ``is_full_access`` splits the validator: "the user can run any command"
    and "this project may not write to someone's database" are two different
    questions, and the second is a property of the project, not of the shell.
    """
    try:
        from kairos import data_guard
    except Exception:  # noqa: BLE001 - no guard module, no guard
        logger.warning("data-guard unavailable; command screen not applied",
                       exc_info=True)
        return None
    return data_guard.deny_reason_for_command(command)


#: Keys a model-produced tool call may not use to reshape the child's process.
#: ``env`` is the dangerous one: it used to pass straight through because
#: ``normalize_tool_arguments`` filters by ``execute``'s *signature*, and
#: ``execute`` accepted ``env`` even though ``to_schema`` never advertised it.
#: A PATH / LD_PRELOAD override turns a benign allow-listed head into arbitrary
#: code execution, so it is refused even for internal callers (defence in
#: depth); no legitimate test or caller overrides these.
_UNSAFE_ENV_OVERRIDES = frozenset({
    "PATH", "PATHEXT", "LD_PRELOAD", "LD_LIBRARY_PATH", "DYLD_INSERT_LIBRARIES",
    "DYLD_LIBRARY_PATH", "PYTHONPATH", "PYTHONHOME", "PYTHONSTARTUP",
    "COMSPEC", "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "SHELL",
    "HOME", "USERPROFILE", "TEMP", "TMP", "TMPDIR",
})


def redacted_command(command: str, limit: int = 500) -> str:
    """The command text safe to put in a result / on the message bus.

    Goes through the project's single credential redactor
    (:func:`kairos.data_guard.redact_for_reporting`) so ``token=…`` /
    ``password=…`` / bearer values never land in a persisted ``ToolResult``.
    Kept as a module-level indirection so a trimmed install still works.
    """
    try:
        from kairos.data_guard import redact_for_reporting

        return redact_for_reporting(command)[:limit]
    except Exception:  # noqa: BLE001 - the guard must never break execution
        logger.warning("terminal: command redactor unavailable", exc_info=True)
        return (command or "")[:limit]


def undeclared_argument_keys(tool: Any, args: Optional[dict]) -> List[str]:
    """Keys in ``args`` the tool's advertised schema does not declare.

    The tool-call dispatch boundary uses this to reject a model-produced call
    that smuggles a capability (``env`` / ``stdin`` / ``stream`` / callbacks)
    which is not in the model-facing contract. A tool with no declared schema
    properties is left alone: there is no contract to violate there.
    """
    if not isinstance(args, dict):
        return []
    try:
        params = (tool.to_schema().get("parameters") or {})
        declared = set((params.get("properties") or {}).keys())
    except Exception:  # noqa: BLE001 - a schema probe must not break a call
        return []
    if not declared:
        return []
    return sorted(str(k) for k in args if str(k) not in declared)


def _reject_unsafe_env(env: Optional[dict]) -> Optional[str]:
    """Refuse an environment override of a process-control variable."""
    if not env:
        return None
    for key in env:
        if str(key).upper() in _UNSAFE_ENV_OVERRIDES:
            return str(key).upper()
    return None


def _console_encodings() -> List[str]:
    """Code pages a shell may have written its own messages in.

    Asked of Windows itself (kernel32's OEM/ANSI code pages) rather than of
    ``locale``: under PEP 540 UTF-8 mode -- which this app can be started in --
    ``locale.getpreferredencoding()`` answers "utf-8" no matter what the console
    actually emits, so the fallback silently never fired.
    """
    if os.name != "nt":
        return ["utf-8"]
    found: List[str] = []
    try:
        import ctypes

        for cp in (ctypes.windll.kernel32.GetOEMCP(),
                   ctypes.windll.kernel32.GetACP()):
            try:
                enc = "cp%d" % int(cp)
                "x".encode(enc)  # Validate the codec exists in this build.
            except Exception:
                continue
            if enc not in found:
                found.append(enc)
    except Exception:  # pragma: no cover - no ctypes / no kernel32
        pass
    return found or ["utf-8"]


def _decode_console_output(raw: bytes,
                           console_encodings: Optional[List[str]] = None) -> str:
    """Decode command output without turning real text into tofu.

    Output arrives in whatever encoding the program chose, and on Windows that
    is usually the console code page rather than UTF-8: ``cmd`` and friends
    print 找不到文件 as cp936 bytes. Decoding everything as UTF-8 with
    ``errors="replace"`` turned that into a row of replacement characters --
    what the user saw as "terminal - 失败: ??????" in a tool summary, and what
    the model was handed instead of the actual error message.

    Strict UTF-8 first (ASCII and UTF-8 output are byte-identical under both
    attempts), then the console code page, and only then give up on the bytes.
    """
    if not raw:
        return ""
    for enc in ["utf-8"] + list(console_encodings or _console_encodings()):
        try:
            return raw.decode(enc)
        except (UnicodeDecodeError, LookupError):
            continue
    return raw.decode("utf-8", errors="replace")


def _split_command(command: str) -> List[str]:
    """Split a command line into argv without a shell.

    On POSIX we use ``shlex.split(..., posix=True)``. On Windows we use the
    real ``CommandLineToArgvW`` parser so backslash paths (``C:\\dir\\x``)
    and quoted arguments survive intact — ``shlex(posix=True)`` would treat
    ``\\`` as an escape and mangle them.
    """
    if os.name != "nt":
        return shlex.split(command, posix=True)
    try:
        import ctypes
        cmd_line = ctypes.windll.shell32.CommandLineToArgvW
        cmd_line.argtypes = [ctypes.c_wchar_p, ctypes.POINTER(ctypes.c_int)]
        cmd_line.restype = ctypes.POINTER(ctypes.c_wchar_p)
        argc = ctypes.c_int()
        argv = cmd_line(command, ctypes.byref(argc))
        if not argv or argc.value <= 0:
            return shlex.split(command, posix=True)
        try:
            return [argv[i] for i in range(argc.value)]
        finally:
            local_free = ctypes.windll.kernel32.LocalFree
            local_free.argtypes = [ctypes.c_void_p]
            local_free.restype = ctypes.c_void_p
            local_free(ctypes.cast(argv, ctypes.c_void_p))
    except Exception:  # noqa: BLE001
        return shlex.split(command, posix=True)


# ``C:\Windows\System32\bash.exe`` is the WSL launcher, not git-bash: it boots
# a Linux distribution, so git-bash syntax (and even plain Windows paths)
# behaves completely differently. Any candidate under System32 is skipped.
_WSL_BASH_MARKERS = ("\\windows\\system32", "/windows/system32")

# ``C:\dir\file`` is meaningless to a POSIX shell: ``\`` is an escape there, so
# the shell hands the program ``C:dirfile``. A cmd-flavoured absolute path has
# to be spelled the MSYS way (``C:/dir/file``) before git-bash can resolve it.
_WINDOWS_DRIVE_PATH = re.compile(
    r"(?<![0-9A-Za-z_])([A-Za-z]):\\([^\s\"'|&;<>]*)")

# Shell syntax that *requires* a real shell: chaining, pipelines, redirection,
# variable expansion and command substitution. Used only to decide whether the
# no-shell fallback can honestly run a command (see ``TerminalTool.execute``).
_SHELL_SYNTAX = re.compile(r"&&|\|\||;|\||>>|>|<|&|\$\(|\$\{|\$[A-Za-z_]|`")


def _find_git_bash() -> Optional[str]:
    """Return the absolute path of a real git-bash, or ``None``.

    Windows only. The order mirrors how Git for Windows installs itself, so a
    normal installation is found by path without spawning anything;
    ``shutil.which("bash")`` is consulted last because on a machine with WSL
    enabled it can answer with ``C:\\Windows\\System32\\bash.exe`` — the WSL
    launcher, which is *not* git-bash. Every candidate living under
    ``Windows\\System32`` is rejected for that reason, and only real files are
    accepted.
    """
    if os.name != "nt":
        return None
    candidates: List[str] = [
        r"C:\Program Files\Git\bin\bash.exe",
        r"C:\Program Files (x86)\Git\bin\bash.exe",
    ]
    local_app_data = os.environ.get("LOCALAPPDATA", "")
    if local_app_data:
        candidates.append(os.path.join(
            local_app_data, "Programs", "Git", "bin", "bash.exe"))
    try:
        found = shutil.which("bash")
    except Exception:  # noqa: BLE001 - PATH lookups must never blow up here
        found = None
    if found:
        candidates.append(found)
    for cand in candidates:
        if not cand:
            continue
        normalized = os.path.normcase(os.path.normpath(cand))
        if any(marker in normalized for marker in _WSL_BASH_MARKERS):
            continue
        try:
            if os.path.isfile(cand):
                return os.path.abspath(cand)
        except (OSError, ValueError):
            continue
    return None


def _bashify_windows_paths(command: str) -> str:
    """Rewrite ``C:\\a\\b`` → ``C:/a/b`` so git-bash can resolve the path.

    Only drive-letter-prefixed paths are touched; everything else (including
    ``$VAR``, ``&&`` and already-POSIX ``C:/a/b`` spellings) is left alone.
    Every backslash inside the matched path is turned into ``/``: bash treats
    ``\\`` as an escape, so ``C:\\Users\\leohu`` reaches the program as
    ``C:Usersleohu`` and the command fails with "No such file or directory".
    """
    return _WINDOWS_DRIVE_PATH.sub(
        lambda m: f"{m.group(1)}:/" + m.group(2).replace("\\", "/"),
        command)


def _head_tail(text: str, limit: int, *, head_ratio: float = 0.4) -> str:
    """Clip ``text`` to ``limit`` chars, keeping BOTH ends.

    Keeping only the head was the wrong half for exactly the commands agents
    run: a test run, a build, a traceback — the failing assertion, the compiler
    error and the stack frame that matters are all at the END. The model got
    10k chars of passing test names and then "… (truncated)", so it had to run
    the command again with a filter, spending a whole extra turn to learn what
    was already on screen.

    The elision marker carries the real size and line count so the model can
    tell "this is everything" from "this is a window", and can decide to
    re-run with a narrower command instead of guessing.
    """
    if len(text) <= limit:
        return text
    head_len = max(1, int(limit * head_ratio))
    tail_len = max(1, limit - head_len)
    lines = text.count("\n") + 1
    return (
        f"{text[:head_len]}\n"
        f"... [{len(text)} chars / {lines} lines total — middle elided; "
        f"the end is kept because that is where errors are] ...\n"
        f"{text[-tail_len:]}"
    )


class TerminalTool(BaseTool):
    """Execute a command in a sandboxed project directory.

    On POSIX (and in the default, sandboxed mode everywhere) the command is
    parsed to argv and run with ``create_subprocess_exec`` — no shell. When the
    user turns on full access the command *is* handed to a real shell, and on
    Windows that shell is **git-bash** (``<bash> -lc``) when one can be found:
    ``cmd.exe`` is not a POSIX shell at all — ``mkdir -p a/b/c`` fails there and
    cmd still creates directories literally named ``-p`` / ``%WT%``, which is
    how junk directories kept appearing inside user projects. If no git-bash is
    present we do **not** silently degrade to cmd; the command runs with argv
    semantics (no shell) and anything that needs a shell is refused with an
    actionable error instead.

    Safety model (R38.6 hardening):
      - in the sandboxed default the command is parsed with ``shlex`` /
        ``CommandLineToArgvW`` and executed via ``create_subprocess_exec`` —
        there is **no shell**, so shell chaining (``&&`` / ``;`` / ``|``),
        redirection, ``$()`` and backticks are impossible, and the allow-listed
        head *is* the real executable.
      - the head must be on an allow-list; interpreter / leak-prone heads
        (``python``, ``node``, ``env``, ``cat``, …) are excluded, and the
        package-manager / build-tool RCE heads (``npm`` / ``pnpm`` / ``yarn``
        / ``go`` / ``cargo`` / ``rustc`` / ``make`` / ``cmake``) are OFF by
        default — enable them explicitly (``enable_build_commands=True`` or
        ``KAIROS_ENABLE_BUILD_COMMANDS``) once the build/test workflow needs
        them.
      - shell-control tokens are rejected in that no-shell mode (they would be
        meaningless there) and the destructive deny-patterns are rejected in
        **every** mode, shell or not.
      - the portable ``kairos.sandbox`` deny-list is also applied, and the
        child is handed to the OS-level sandbox: on Linux a Landlock ruleset
        is applied in the forked child (via ``preexec_fn``); on Windows the
        child PID is attached to a Job Object (KILL_ON_JOB_CLOSE) so the
        process tree dies with the parent.

    The list of "safe" heads is intentionally conservative — production
    usage should extend it via subclassing, not by relaxing the defaults.
    """

    name = "terminal"
    description = "Execute a shell command inside the project directory"
    max_output = 10000

    # Commands agents are allowed to invoke by default. Each entry is
    # (head, allowed_arg_substrings) — if allowed_arg_substrings is empty, no
    # flag-level restriction is applied to that head.
    #
    # SECURITY (default-tightened): the DEFAULT allow-list contains NO
    # arbitrary-code-exec head. ``python -c`` / ``node -e`` / ``env`` /
    # ``cat`` are excluded outright, and the package-manager / build-tool
    # RCE primitives (``npm`` / ``pnpm`` / ``yarn`` / ``go`` / ``cargo`` /
    # ``rustc`` / ``make`` / ``cmake``) are **opt-in** — they run arbitrary
    # code *through project config* (install scripts, Makefile recipes,
    # ``go test``) and are only enabled when BUILD_COMMANDS is turned on
    # (see ``enable_build_commands`` / ``KAIROS_ENABLE_BUILD_COMMANDS``).
    ALLOWED_COMMANDS = {
        # Test runner used by the Reviewer loop (Python-first project).
        # NOTE: ``pytest`` still executes the project's test code — the
        # genuinely-sandboxed path is the OS-layer (see sandbox.py).
        "pytest": (), "pyright": (),
        # Read-only inspection (no code exec, no env/secret dump)
        "ls": (), "dir": (), "grep": (), "rg": (), "find": (),
        "wc": (), "echo": (), "pwd": (),
        # VCS (read-ish subcommands by default; write ones stay available)
        "git": ("status", "log", "diff", "show", "branch", "remote",
                "add", "commit", "push", "pull", "fetch", "merge",
                "checkout", "switch", "stash", "tag", "init", "clone",
                "config", "rev-parse", "ls-files", "ls-tree"),
    }

    # Arbitrary-code-exec build/test toolchain. OFF by default; merged into
    # ALLOWED_COMMANDS only when explicitly enabled (constructor flag or
    # KAIROS_ENABLE_BUILD_COMMANDS env). ``npx`` was removed permanently:
    # `npx <pkg>` is remote code-exec and has no safe subset.
    BUILD_COMMANDS = {
        "npm": (), "pnpm": (), "yarn": (),
        "go": (), "cargo": (), "rustc": (),
        "make": (), "cmake": (),
        # Formatter/linter used by the /lint and /format slash commands.
        # Opt-in like the rest of this set: `ruff format` rewrites files in
        # the workspace, and the agent can already do that through file_edit.
        "ruff": (),
    }

    # Tokens that only ever appear as shell control operators.
    #
    # These are rejected **in the sandboxed, no-shell mode**: there is no
    # shell there, so a lone ``&&`` / ``;`` / ``|`` / ``>`` token cannot do
    # anything except be handed to a program as a literal argument — which is
    # how ``mkdir -p x && mkdir -p y`` used to end up creating a directory
    # named ``&&``. Chaining in that mode is meaningless, so it stays refused.
    #
    # When the command genuinely runs through git-bash (full access), these
    # tokens are ALLOWED: ``mkdir -p a && cd a`` is ordinary, correct shell
    # usage that the user explicitly asked for by turning the sandbox off.
    # The deny-patterns below still run on the raw command string in that mode,
    # so ``rm -rf /`` or ``curl … | bash`` remain blocked no matter what.
    SHELL_OPERATORS = {"&&", "||", ";", "|", ">", ">>", "<", "&", "<&", ">&"}

    # Patterns that are NEVER allowed, even if the head looks innocent.
    # These match anywhere in the command string (post-shlex reassembly too).
    DENY_PATTERNS = [
        # Destructive rm / dd / mkfs / chmod
        r"\brm\s+-[a-z]*[rf][a-z]*\s+[/~]",
        r"\brm\s+-[a-z]*[rf][a-z]*\s+\*",
        r"\bdd\s+if=",
        r"\bmkfs\b",
        r"\bchmod\s+-R\s+777",
        r"\bchown\s+-R\b",
        # The home tree, however it is spelled. The ``[/~]`` anchor above only
        # matches a *literal* path, so ``rm -rf $HOME`` (and the Windows
        # spellings) went straight through — the variable only becomes the
        # whole home tree at run time, and under full access this list is the
        # last net: there is no approval step left to catch it.
        r"""\brm\s+-[a-z]*[rf][a-z]*\s+["']?(?:\$\{?HOME\}?|%USERPROFILE%|\$USERPROFILE)(?![A-Za-z0-9_])""",
        r"""\brm\s+-[a-z]*[rf][a-z]*\s+["']?/(?:home|Users)/?["']?\s*$""",
        # Recursive delete / format on Windows
        r"\bdel\s+/[fFsS].*C:\\",
        r"\bformat\s+[C-Z]:",
        r"\brd\s+/s\s+/q\s+[C-Z]:",
        r"\bdel\s+/[fFsS].*%USERPROFILE%",
        r"\brd\s+/s\s+/q\s+%USERPROFILE%",
        # Privilege escalation / system mods
        r"\bsudo\b",
        r"\breg\s+delete\b",
        r"\bsc\s+delete\b",
        r"\bbcdedit\b",
        r"\bdiskpart\b",
        r"\bshutdown\b",
        r"\breboot\b",
        # Fork bomb
        r":\(\)\s*\{\s*:\s*\|\s*:\s*&\s*\}\s*;\s*:",
        # Remote-download-into-shell
        r"\|\s*(bash|sh|powershell|cmd|py|python)\b",
        r"\bcurl\s+.*\|\s*(bash|sh)",
        r"\bwget\s+.*\|\s*(bash|sh)",
        # Disk-level wipes
        r"\bshred\b",
        # Any raw-device redirect, with or without the ``: >`` idiom. Covers
        # ``mmcblk`` too — removable media is a real target here, not a
        # hypothetical one.
        r">\s*/dev/(sd|nvme|hd|mmcblk)",
        # Network exfiltration / shells
        r"\bnc\s+-e\b",
        r"\bbash\s+-i\b.*>/dev/tcp/",
        # find -exec / -execdir followed by an interpreter or shell: even
        # without a shell, `find . -exec rm -rf {} +` (or `... ;`) runs an
        # arbitrary command when the '+'/';' terminator is present.
        r"\s-exec(?:dir)?\s+(rm|sh|bash|zsh|python|python3|node|nodejs|perl|ruby|php|powershell|pwsh|cmd|curl|wget|nc|ncat|socat)\b",
        # `find ... -delete` — the bare recursive-delete action. The `-exec rm`
        # pattern above does NOT catch it, so `find / -delete` wiped disks
        # under full access.
        r"\bfind\b.*-delete\b",
        # `rm -rf .` / `./` / `.*` / `./*` — the current directory itself, and
        # the `*` globs that reach into it. The dot part must *end* the path:
        # `rm -rf ./build` is an ordinary in-project cleanup and has to stay
        # legal, so the `/` may not be followed by a name. Flag-order-
        # independent (`rm -fr` too). The `/~` anchor above only matches a
        # literal path, so this is the last net.
        r"\brm\s+-[a-z]*[rf][a-z]*\s+\./?\*?(?:\s|$)",
        # `rm -rf ..` / `../anything` — the parent tree. Refused wherever it
        # leads, because it is outside the project by construction. A name
        # like `..foo` is a plain directory inside the project, not a parent
        # walk, so it must NOT match (hence the `/` requirement after `..`).
        r"\brm\s+-[a-z]*[rf][a-z]*\s+\.\.(?:/.*)?(?:\s|$)",
        # `rm --recursive` / `rm --force` (long options, any order, mixed
        # with short flags) pointed at `/`, `~`, `$HOME`, `.` or `..`. The
        # short-flag patterns above only see `-r`/`-f`, so the long spellings
        # went straight through. The lookahead pins "--recursive or --force
        # somewhere in the flag run"; the run itself may hold any other
        # flags. Like the short-flag anchor, any absolute path is refused,
        # not just bare `/`. The structural screen in kairos.shell_guard
        # refuses these targets too; this is the regex net for when that
        # screen is unavailable (trimmed install) or bypassed.
        r"\brm(?=(?:\s+(?:--[a-z][a-z-]*|-[a-zA-Z]+)){0,7}\s+--(?:recursive|force)\b)(?:\s+(?:--[a-z][a-z-]*|-[a-zA-Z]+))+\s+(?:--\s+)?[\"\']?(?:/[^\s]*|~(?:/[^\s]*)?|\$\{?HOME\}?(?:/[^\s]*)?|%USERPROFILE%|\$USERPROFILE)(?:\s|$|[\"\'])",
        r"\brm(?=(?:\s+(?:--[a-z][a-z-]*|-[a-zA-Z]+)){0,7}\s+--(?:recursive|force)\b)(?:\s+(?:--[a-z][a-z-]*|-[a-zA-Z]+))+\s+(?:--\s+)?(?:\./?\*?|\.\.(?:/.*)?)(?:\s|$)",
        # `git config` writing a command-execution key: core.sshCommand runs
        # on every ssh transport, core.fsmonitor runs on status, and
        # core.hooksPath redirects hook scripts -- each turns a later
        # innocent git command into arbitrary code execution. The same keys
        # are reachable without `git config`: `git -c <key>=...` before any
        # subcommand, and `git clone -c/--config <key>=...`. Deliberately a
        # deny-pattern, NOT dropping `config` from ALLOWED_COMMANDS: the
        # allow-list is lifted under full access, so only the pattern list
        # covers both modes, and plain `git config user.name` / `--list`
        # stays usable. (Reads of these keys, e.g. `git config --get
        # core.sshCommand`, are refused too -- the agent can read .gitconfig
        # through file_read instead.)
        r"\bgit\s+(?:-[a-zA-Z]\s+\S+\s+)*config\b[^|;&]*\bcore\.(?:sshCommand|fsmonitor|hooksPath)\b",
        r"\bgit\s+-c\s+[\"\']?core\.(?:sshCommand|fsmonitor|hooksPath)\b",
        r"\bgit\s+(?:-c\s+\S+\s+)*clone\b[^|;&]*(?:--config=|--config\s+|-c\s+)[\"\']?core\.(?:sshCommand|fsmonitor|hooksPath)\b",
    ]

    # Command heads that are never allowed, regardless of deny-pattern outcome.
    ALWAYS_DENY_HEADS = {"rm", "del", "rd", "format", "mkfs", "dd", "shred",
                          "powershell", "cmd", "reg", "sc", "bcdedit",
                          "diskpart", "shutdown", "reboot", "sudo", "su"}

    # Heads whose command line can only ever *read*: none of them can execute
    # another program or write a file with any flag, so when one of these is
    # pointed at a path outside the project the terminal may let it through if
    # the acting project's read scope allows that path
    # (``kairos.read_scope``; see ``_escapes_cwd``). Deliberately narrow:
    #
    # * ``find`` is NOT here -- ``-delete`` / ``-exec`` / ``-fprint`` write;
    # * ``rg``   is NOT here -- ``--pre COMMAND`` executes an arbitrary program;
    # * ``sort`` is NOT here -- ``-o FILE`` writes; ``awk``/``sed``/``cat`` are
    #   not on the command allow-list at all (and ``awk`` can write files with
    #   its own ``>`` redirection, without any shell operator).
    #
    # Everything in this set is also on ``ALLOWED_COMMANDS``, so the widening
    # only ever affects commands the sandbox already considers safe.
    READ_ONLY_HEADS = frozenset({"ls", "dir", "grep", "wc", "pwd", "echo"})

    # Heads that stay blocked even when full access is on: these do not
    # sandbox the agent, they destroy the machine (partition tables, the
    # boot config, a whole-disk wipe). The user asked for "any command",
    # not "any way to brick the box", so this minimal set is retained.
    FULL_ACCESS_ALWAYS_DENY_HEADS = {"format", "mkfs", "diskpart", "shred",
                                     "bcdedit"}

    def to_schema(self) -> dict:
        """The function-calling contract the model actually reads.

        Without this override the base class advertised
        ``{"properties": {}, "required": None, "additionalProperties": False}``
        -- a tool that accepts no parameters at all. A model honouring that
        schema can only send ``terminal({})``, which the tool then refuses with
        "No command provided". Live evidence (2026-11-18): six logged
        ``Calling terminal({})`` calls in one project while ``find`` / ``git``
        calls in the same turns carried correct arguments -- those tools
        declare their own schema and this one did not.
        """
        return {
            "name": self.name,
            "description": self.description,
            "parameters": {
                "type": "object",
                "properties": {
                    "command": {
                        "type": "string",
                        "description": (
                            "The command to run, e.g. 'git status' or "
                            "'pytest tests -q'. Required: a call without it "
                            "is refused and does nothing."),
                    },
                    "cwd": {
                        "type": "string",
                        "description": (
                            "Working directory for the command, relative to "
                            "the project root. Omit to run at the project "
                            "root."),
                    },
                    "timeout_s": {
                        "type": "number",
                        "description": (
                            "Seconds before the command is killed. Omit for "
                            "the 60s default; set a larger value for slow "
                            "builds or full test suites."),
                    },
                },
                "required": ["command"],
                # The model-facing contract is closed: the extra knobs
                # ``execute`` keeps for first-party callers (env/stdin/stream/
                # callbacks) are intentionally NOT advertised here and are
                # refused on model-produced calls by the dispatch boundary.
                "additionalProperties": False,
            },
        }

    def __init__(self, allowed_cwd: str | Path = ".",
                 enable_build_commands: bool | None = None):
        self._allowed_cwd = Path(allowed_cwd).resolve()
        self._allowed_cwd.mkdir(parents=True, exist_ok=True)
        # Which shell the command will really be handed to. On Windows this is
        # either a real git-bash or nothing — never cmd (see ``execute``).
        self._bash_path = _find_git_bash()
        # The schema the model sees must describe *this* machine, not a
        # hypothetical one: whether ``mkdir -p`` / ``&&`` / ``$VAR`` work here
        # is exactly what the agent kept getting wrong.
        self.description = self._describe_environment()
        # Build/test RCE heads are OFF by default. They can be turned on
        # explicitly (``enable_build_commands=True``) or via the
        # KAIROS_ENABLE_BUILD_COMMANDS env var. Default = no RCE surface.
        if enable_build_commands is None:
            enable_build_commands = bool(
                os.environ.get("KAIROS_ENABLE_BUILD_COMMANDS", "").strip()
                and os.environ["KAIROS_ENABLE_BUILD_COMMANDS"].strip().lower()
                not in ("0", "false", "no", "off")
            )
        if enable_build_commands:
            self.ALLOWED_COMMANDS = {**self.ALLOWED_COMMANDS, **self.BUILD_COMMANDS}

    def _shell_kind(self) -> str:
        """How the *shell-using* path will run: 'git-bash', 'cmd' or 'sh'.

        ``cmd`` never means "we ran it through cmd.exe" — it means this is a
        Windows host with no git-bash, so only Windows-native semantics exist.
        """
        if os.name == "nt":
            return "git-bash" if self._bash_path else "cmd"
        return "sh"

    def _describe_environment(self) -> str:
        """Description for the LLM schema, stating the *real* shell here."""
        base = ("Execute a shell command inside the project directory. The "
                "result metadata field ``shell`` says how it actually ran.")
        if os.name != "nt":
            return base + (" This host runs commands through sh: ``mkdir -p``, "
                           "``&&`` and ``$VAR`` all work.")
        if self._bash_path:
            return base + (
                f" This Windows host runs commands through git-bash "
                f"(``{self._bash_path}``): ``mkdir -p a/b/c``, ``&&``, "
                f"``$VAR``, pipes and redirection are supported — write "
                f"POSIX/bash syntax, never cmd syntax. Write files with the "
                f"file_write tool rather than shell redirection.")
        return base + (" This Windows host has NO bash (git-bash) and only "
                       "offers cmd semantics — do NOT use Unix-only syntax "
                       "such as ``mkdir -p``, ``&&`` or ``$VAR``; use "
                       "cmd-style paths (``mkdir a\\b\\c``). Git for Windows "
                       "gives the tool full bash support.")

    def _next_step_hint(self, shell_kind: str) -> Optional[str]:
        """Actionable follow-up text appended when a command fails.

        The model gets one concrete next step instead of a bare stderr blob.
        """
        if shell_kind == "cmd":
            return ("[terminal] 未找到 bash (git-bash)，本机按无 shell 语义执行。"
                    "不要使用 Unix 专有语法：请用 cmd 语法，例如 mkdir a\\b\\c "
                    "而不是 mkdir -p a/b/c。安装 Git for Windows（确保 "
                    "C:\\Program Files\\Git\\bin\\bash.exe 存在）即可启用 bash 语法。")
        return None

    def _is_safe_command(self, command: str) -> Optional[str]:
        """Return the rule that blocked the command, or None if allowed."""
        # The project's data read-only policy is checked first and in *both*
        # branches below: full access lifts the file sandbox (the user is
        # running on their own machine), it does not grant a WeChat bot the
        # right to write to somebody's database.
        denial = _data_guard_denial(command)
        if denial:
            return denial
        if is_full_access():
            return self._is_safe_command_full_access(command)
        # 1. Parse with shlex so spacing tricks ("rm  -rf /") collapse.
        #    ``_split_command`` is Windows-aware (CommandLineToArgvW) so
        #    backslash paths aren't mangled.
        try:
            tokens = _split_command(command)
        except ValueError:
            return "could not parse command safely"

        if not tokens:
            return "empty command"

        # 1b. Reject shell control operators. A lone ``&&`` / ``;`` / ``|``
        #     token can only come from a chaining/redirect attempt, which is
        #     impossible under argv execution and bypasses the head allowlist.
        for tok in tokens:
            if tok in self.SHELL_OPERATORS:
                return f"shell operator '{tok}' is not allowed (chaining and redirection are disabled)"

        head = tokens[0]
        head_lower = head.lower()

        # 2. Disallow known-dangerous heads outright.
        if head_lower in self.ALWAYS_DENY_HEADS:
            return f"head '{head_lower}' is on the deny list"

        # 3. Head must be on the allowlist.
        if head_lower not in self.ALLOWED_COMMANDS:
            return f"head '{head_lower}' is not on the command allowlist"

        # 4. Per-head argument restrictions (e.g. git push is fine, git push --force is not).
        allowed_args = self.ALLOWED_COMMANDS[head_lower]
        if allowed_args:
            # Only the first non-flag positional (subcommand) is constrained;
            # flags pass through.
            subcmds = [t for t in tokens[1:] if not t.startswith("-")]
            if subcmds and subcmds[0] not in allowed_args:
                return f"subcommand '{subcmds[0]}' not allowed for '{head_lower}'"

        # 5. Final deny-pattern scan over the original string (catches
        # things like `find / -name x -exec rm -rf {} \;`).
        normalized = re.sub(r"\s+", " ", command).strip()
        for pat in self.DENY_PATTERNS:
            if re.search(pat, normalized, re.IGNORECASE):
                return f"blocked by deny pattern: {pat}"

        # 6. Block argv tokens that resolve to an existing path OUTSIDE the
        #    allowed cwd (e.g. ``grep -r key C:\\Users\\...`` or
        #    ``grep -r x ../../etc/passwd``). The cwd lock only constrains
        #    the working directory, not absolute/``..`` paths a tool reads.
        #    A *read-only* head may cross that line when the acting project's
        #    read scope allows it (see ``READ_ONLY_HEADS`` / ``_escapes_cwd``):
        #    the terminal classifies itself -- an ``ls``/``grep`` of a data
        #    directory is a read, anything else stays fenced.
        escape = self._escapes_cwd(tokens, head=head_lower)
        if escape:
            return f"argument '{escape}' resolves to a path outside the project directory"

        return None

    def _escapes_cwd(self, tokens: List[str],
                     head: str = "") -> Optional[str]:
        """Return the first token that resolves to a path outside
        ``self._allowed_cwd``, else ``None``.  Flags are skipped; every other
        token is resolved against the cwd and checked.  A flag written as
        ``--flag=value`` has its value checked too, since that is where a
        destination hides (``--basetemp=C:/outside``, ``--prefix=D:/x``).

        Two rules, because a path argument means two different things:

        * a token that does **not exist** is inert when the head can only
          *read* (:data:`READ_ONLY_HEADS`): a grep pattern, a file somebody
          else is about to create.  This is the historical behaviour and it
          still holds -- see the read scope widening below;
        * for every other head the path is checked **whether or not it exists
          yet**.  A write-capable command *creates* its destination, so
          ``git clone <url> C:\\outside\\newdir`` (destination dangling at
          validation time) and ``git init ..\\..\\escaped`` used to pass the
          fence and then write outside the workspace.  "It does not exist" is
          not evidence of innocence for a command that makes it exist.

        When ``head`` is a member of :data:`READ_ONLY_HEADS` the token is not
        called an escape if the acting project's read scope permits it
        (:func:`kairos.read_scope.allows_read`) -- a command whose head can
        neither write nor execute can only *read* what it is pointed at. The
        widening is the read scope's, not the terminal's: with no scope
        configured (every project that is not an IM conversation) this behaves
        exactly as it did before it existed. The scope consultation is
        fail-closed and logged, never silent.

        Known limit: a *relative* destination inside the workspace is never an
        escape (``git clone url sub`` -- correct), and a flag whose value is not
        a path is left alone (it resolves inside the cwd).  A commit message
        that is itself an absolute outside path would be refused -- the honest
        trade for closing the dangling-destination hole.
        """
        crosses = head in self.READ_ONLY_HEADS
        for tok in tokens:
            if tok.startswith("-"):
                # ``--flag=value``: the value is where a destination hides.
                if "=" not in tok:
                    continue
                tok = tok.split("=", 1)[1]
                if not tok:
                    continue
            # ``shlex(..., posix=True)`` treats ``\\`` as an escape on every
            # OS, so a Windows drive path may arrive de-cased; also try the
            # backslash-normalized form so ``C:\\Windows\\...`` is still seen.
            for cand in (tok, tok.replace("\\", "/")):
                try:
                    if (os.path.isabs(cand) or cand.startswith("/")
                            or cand.startswith("\\\\")
                            or re.match(r"^[A-Za-z]:[\\/]", cand)):
                        resolved = Path(cand).resolve()
                    else:
                        resolved = (self._allowed_cwd / cand).resolve()
                except (OSError, ValueError):
                    continue
                try:
                    resolved.relative_to(self._allowed_cwd)
                except ValueError:
                    # Outside the allowed cwd.
                    if crosses:
                        # A read-only head: an absent path is only ever an
                        # argument (a pattern, a name), so it stays inert.
                        if not resolved.exists():
                            continue
                        if self._outside_read_allowed(resolved, head):
                            continue
                        return tok
                    # Any other head may create what it names.  Dangling or
                    # not, this is a path outside the project.
                    logger.info(
                        "TERMINAL_PATH_ESCAPE_DENY head=%s target=%s "
                        "exists=%s cwd=%s", head, resolved,
                        resolved.exists(), self._allowed_cwd)
                    return tok
        return None

    @staticmethod
    def _outside_read_allowed(resolved: Path, head: str) -> bool:
        """May this read-only-head command touch ``resolved`` outside the cwd?

        Fail-closed and never silent: a missing / broken ``kairos.read_scope``
        is logged, and the answer is "no" -- the pre-existing refusal stands.
        Allow/deny decisions are logged by the scope module itself
        (``READ_SCOPE_ALLOW`` / ``READ_SCOPE_DENY``), which is the single place
        that knows *why*.
        """
        try:
            from kairos import read_scope
        except Exception:  # noqa: BLE001 - a trimmed install may not ship it
            logger.warning("read scope unavailable; '%s' stays fenced to the "
                           "project directory", head, exc_info=True)
            return False
        try:
            return bool(read_scope.allows_read(resolved))
        except Exception:  # noqa: BLE001 - a policy bug must not open a path
            logger.warning("read scope raised for target=%s (head=%s); "
                           "refusing (fail-closed)", resolved, head,
                           exc_info=True)
            return False

    @classmethod
    def _is_retained_deny_head(cls, head: str) -> bool:
        """True if *head* is one of the always-denied disk-destroy tools.

        Matches the bare executable name and its stem so
        ``C:\\Windows\\System32\\format.com`` and ``/sbin/mkfs.ext4`` are
        both caught.
        """
        base = Path(head).name.lower()
        stem = base.split(".", 1)[0]
        return (base in cls.FULL_ACCESS_ALWAYS_DENY_HEADS
                or stem in cls.FULL_ACCESS_ALWAYS_DENY_HEADS)

    def _structure_denial(self, command: str) -> Optional[str]:
        """Ask :mod:`kairos.shell_guard` whether the command's *targets* are safe.

        The pattern list below can only read the text; it cannot see that
        ``rm -r -f ~`` (separate flags), ``rm -rf "$X"`` (a variable),
        ``xargs rm -rf {}`` or ``cd / && rm -rf home`` are the same act. The
        guard parses the line the way the shell will and refuses a destructive
        verb whose target cannot be proven to be ordinary workspace.

        A missing guard module (trimmed install) is logged and skipped: the
        pattern list still runs, and the guard is the second net, not the only
        one.
        """
        try:
            from kairos import shell_guard
        except Exception:  # noqa: BLE001 - trimmed install keeps the patterns
            logger.warning("shell guard unavailable; full-access command was "
                           "not structurally screened", exc_info=True)
            return None
        verdict = shell_guard.check(command, cwd=self._allowed_cwd)
        if verdict.allowed:
            return None
        return f"{verdict.reason} [{verdict.rule}]"

    def _inline_execution_refusal(self, command: str) -> Optional[str]:
        """A structured, auditable reason for an opaque inline script.

        Full access lifts the allow-list, so ``python -c ...`` / ``powershell
        -EncodedCommand ...`` would otherwise reach ``create_subprocess_shell``
        with no opinion recorded at all. The structural screen cannot prove such
        a script safe, so this returns an explicit "unprovable" reason plus a
        rule id instead of an empty reason or a silent allowance.

        DOCUMENTATION ONLY (user ruling 2026-11-11: tools silently allow by
        default; only system-level traits force approval). This signal is
        intentionally NOT escalated into a mandatory approval prompt: the sole
        caller (``_is_safe_command_full_access``) logs it via ``logger.warning``
        and returns the denial from ``_structure_denial`` exactly as before.
        It exists for audit / log visibility only — a deliberate trade-off, not
        a hook any caller consumes. No interception behaviour and no approval
        policy is changed here; the docstring no longer promises an approval
        escalation that the code never performed.

        The legacy full-access predicate intentionally keeps its return value
        (it hands back a hard block string, or ``None``): existing callers and
        the benign-command contract stay intact. This is the conservative
        equivalent of a hard refusal — an explicit "unprovable" signal plus a
        rule id, never an empty reason and never silent allowance.
        """
        try:
            from kairos import shell_guard
        except Exception:  # noqa: BLE001 - trimmed install keeps the patterns
            logger.warning("shell guard unavailable; inline execution screen skipped",
                           exc_info=True)
            return None
        reason = shell_guard.inline_execution_reason(command)
        if not reason:
            return None
        return "%s [shell.unprovable-inline-script]" % reason

    def _is_safe_command_full_access(self, command: str) -> Optional[str]:
        """Validation used only when ``is_full_access()`` is True.

        The command allow-list, the shell-operator ban, the head
        deny-list, the per-head argument rules and the cwd/argument
        escape checks are all lifted — the user explicitly opted into
        running arbitrary commands (shell pipelines included) on their
        own machine. What survives is the minimal disk-destroy deny
        (``FULL_ACCESS_ALWAYS_DENY_HEADS``), the regex deny-list, and the
        structural screen in :meth:`_structure_denial` (targets, wrappers,
        ``cd`` tracking) — three nets, none of them a substitute for the other.
        """
        try:
            tokens = _split_command(command)
        except ValueError:
            tokens = []
        if tokens and self._is_retained_deny_head(tokens[0]):
            return (f"head '{tokens[0].lower()}' is on the permanent deny "
                    f"list")
        normalized = re.sub(r"\s+", " ", command).strip()
        for pat in self.DENY_PATTERNS:
            if re.search(pat, normalized, re.IGNORECASE):
                return f"blocked by deny pattern: {pat}"
        # An interpreter running an inline script is opaque to both the regex
        # and the structural nets. Record an explicit, structured "needs
        # approval" reason (and log it) without changing this predicate's
        # return value, so the existing full-access contract stays intact.
        approval = self._inline_execution_refusal(command)
        if approval:
            logger.warning("terminal: inline execution requires approval: %s",
                           approval)
        return self._structure_denial(command)

    def _resolve_cwd(self, cwd: Optional[str]) -> Path:
        """Resolve the working directory, refusing a non-directory target.

        Windows raises ``NotADirectoryError: [WinError 267] 目录名称无效`` from
        ``CreateProcess`` when ``cwd`` does not exist (or points at a file).
        That message tells the model nothing, and it used to show up as a
        mysterious failed step for every PowerShell-shaped command in a
        project whose directory had been moved. A requested cwd that is not a
        directory falls back to the project root; if even that is gone we
        refuse with a word the model can act on.
        """
        target = Path(cwd).resolve() if cwd else self._allowed_cwd
        if not is_full_access():
            try:
                target.relative_to(self._allowed_cwd)
            except ValueError:
                raise PermissionError(f"cwd outside allowed path: {target}")
        if target.is_dir():
            return target
        if self._allowed_cwd.is_dir():
            logger.info("terminal: cwd %s is not a directory; using project root %s",
                        target, self._allowed_cwd)
            return self._allowed_cwd
        raise PermissionError(
            f"working directory does not exist: {target}. "
            f"Re-open the project or pass an existing 'cwd'.")

    async def execute(self, command: str = "", cwd: Optional[str] = None,
                      *,
                      timeout_s: Optional[float] = None,
                      env: Optional[dict] = None,
                      stdin: Optional[str] = None,
                      stream: bool = False,
                      on_stdout: Optional[Callable[[str], None]] = None,
                      on_stderr: Optional[Callable[[str], None]] = None,
                      kill_process_group: bool = True,
                      **kwargs) -> ToolResult:
        """Run a shell command with full Bash semantics.

        New parameters (all optional, all backwards compatible):

        - ``timeout_s`` — per-call override of the 60s default. Set
          to a large number (or ``None`` for the default) for slow
          operations like ``pytest -x``.
        - ``env`` — extra environment variables merged on top of
          ``os.environ``. Useful for setting ``PYTHONPATH``,
          ``HTTP_PROXY``, etc., without leaking them into the
          agent's outer process.
        - ``stdin`` — string piped to the child's stdin. Useful for
          feeding input to ``python -c`` snippets or ``bc``.
        - ``stream`` + ``on_stdout`` / ``on_stderr`` — when ``stream``
          is true, the tool invokes the callbacks on every chunk
          the child writes, instead of waiting for completion. The
          final ``ToolResult`` still carries the full output, so the
          agent can keep doing "show me the result" without
          re-running the command.
        - ``kill_process_group`` — when true (default), the entire
          process group is killed on timeout / cancel, not just
          the leader. This prevents orphaned children from holding
          a port or a file lock after the parent dies.

        Returns a :class:`ToolResult` with metadata fields:
          ``return_code``, ``cwd``, ``duration_s``, ``timed_out``,
          ``command``.
        """
        if not command:
            return ToolResult(success=False, output="", error="No command provided")

        # --- tool-call argument boundary (P1-1) ----------------------------
        # A call that reaches here through ``**args`` may carry keys the model
        # never saw in ``to_schema()``. ``execute``'s Python signature still
        # accepts the internal-only knobs (``stdin`` / ``stream`` / callbacks /
        # ``kill_process_group``) used by first-party callers and tests, so a
        # *truly* unknown key is rejected here while the dispatch boundary in
        # ``agents/base.py`` applies the stricter schema-key rule to
        # model-produced calls. Environment overrides of process-control
        # variables are refused for every caller: they are the shadow
        # capability that would let an undeclared ``env`` replace PATH /
        # LD_PRELOAD and execute arbitrary code under an allow-listed head.
        import inspect

        try:
            signature_names = set(inspect.signature(
                type(self).execute).parameters)
        except (TypeError, ValueError):
            signature_names = set()
        unexpected = sorted(k for k in kwargs if k not in signature_names)
        if unexpected:
            return ToolResult(
                success=False, output="",
                error=(f"terminal: unknown argument(s): {', '.join(unexpected)}. "
                       f"Allowed: command, cwd, timeout_s."),
                metadata={"failure_kind": "bad_arguments"})
        unsafe_env = _reject_unsafe_env(env)
        if unsafe_env:
            return ToolResult(
                success=False, output="",
                error=(f"terminal: refusing to override the protected "
                       f"environment variable {unsafe_env} through a tool "
                       f"argument; it could change what the command executes."),
                metadata={"failure_kind": "bad_arguments"})

        # Safety check
        blocked = self._is_safe_command(command)
        if blocked:
            error = f"Blocked by safety: {blocked}"
            if "shell operator" in blocked and os.name == "nt" and self._bash_path:
                # There is a real bash here; the operator is only refused
                # because this call is running sandboxed (argv, no shell).
                error += (f"\n[terminal] 本机有 git-bash（{self._bash_path}），"
                          f"&& / | / 重定向等 shell 语法需要「完全访问」模式下才能使用。")
            return ToolResult(success=False, output="", error=error,
                              metadata={"shell": "none",
                                        "bash_path": self._bash_path,
                                        "command": redacted_command(command)})

        # Lock cwd
        try:
            safe_cwd = self._resolve_cwd(cwd)
        except PermissionError as e:
            return ToolResult(success=False, output="", error=str(e),
                              metadata={"failure_kind": "spawn_error"})
        cwd_fallback = bool(cwd) and Path(cwd or ".").resolve() != safe_cwd
        if not safe_cwd.is_dir():
            # Defence in depth: never hand a stale path to CreateProcess.
            return ToolResult(
                success=False, output="",
                error=(f"working directory does not exist: {safe_cwd}. "
                       f"Re-open the project or pass an existing 'cwd'."),
                metadata={"failure_kind": "spawn_error"})

        # Defense-in-depth: run the portable sandbox deny-list too. This
        # keeps the terminal aligned with kairos.sandbox even when the
        # allow-list here is extended by a subclass.
        policy = None
        try:
            from kairos.sandbox import SandboxPolicy, assign_child_to_sandbox, check_policy
            policy = SandboxPolicy(allowed_root=safe_cwd)
            rule = check_policy(policy, command)
            if rule:
                return ToolResult(success=False, output="",
                                  error=f"Blocked by sandbox policy: {rule}")
        except Exception:
            logger.warning("terminal: sandbox policy check failed; "
                           "continuing without sandbox policy",
                           exc_info=True)
            policy = None

        effective_timeout = float(timeout_s) if timeout_s is not None else 60.0
        full_env = dict(os.environ)
        if env:
            for k, v in env.items():
                if v is None:
                    full_env.pop(k, None)
                else:
                    full_env[str(k)] = str(v)

        start = time.perf_counter()
        # True when the spawn had to drop the OS-sandbox kwargs and
        # retry: the command still ran, but at reduced isolation.
        sandbox_degraded = False
        timed_out = False
        try:
            # On POSIX, start_new_session=True puts the child in its
            # own process group so we can SIGTERM the whole tree on
            # timeout. On Windows we don't have process groups, so
            # this is a no-op; the child process is killed directly.
            if os.name == "nt":
                new_session_kw = {}
            else:
                new_session_kw = {"start_new_session": True}

            # Decide what actually runs the command.
            #
            # SECURITY: in the sandboxed default the command is executed via
            # argv (no shell) so the head allow-list is the *actual*
            # executable and shell chaining/redirection is impossible. The
            # parsed argv is regenerated here (the parse in
            # ``_is_safe_command`` is only used for validation).
            #
            # Full access hands the command to a real shell so pipelines,
            # redirection and ``&&`` / ``;`` behave as the user expects. On
            # Windows that shell must be a real git-bash:
            # ``create_subprocess_shell`` uses ``cmd.exe``, which has no
            # ``-p`` flag and still creates directories literally named
            # ``-p`` / ``%WT%`` when the command fails — the junk directories
            # users kept finding inside their projects. When no git-bash
            # exists we do NOT fall back to cmd: the command runs argv-style
            # (no shell, so no argument can be mis-parsed into a path) and
            # anything only a shell could do is refused with a next step.
            full_access = is_full_access()
            shell_kind = "none"
            exec_argv: Optional[List[str]] = None
            run_via_shell = False

            if full_access:
                shell_kind = self._shell_kind()
                if self._bash_path:
                    # ``-lc``: login shell + command string, so ``$VAR``,
                    # ``&&``, pipes and redirection all work. Windows drive
                    # paths are rewritten to the MSYS spelling first — bash
                    # eats ``\`` and would otherwise never find ``C:\...``.
                    exec_argv = [self._bash_path, "-lc",
                                 _bashify_windows_paths(command)]
                elif os.name == "nt":
                    # No git-bash on Windows: refuse shell-only syntax
                    # instead of letting cmd.exe invent ``-p`` directories.
                    if _SHELL_SYNTAX.search(command):
                        return ToolResult(
                            success=False, output="",
                            error=("bash (git-bash) 未找到，本机没有可用的 POSIX "
                                   "shell，无法执行需要 shell 的命令"
                                   "（&& / | / > / $VAR 等）。请改用 cmd 语法，例如 "
                                   "mkdir a\\b\\c，或安装 Git for Windows 后重试。"),
                            metadata={"shell": shell_kind,
                                      "bash_path": None,
                                      "command": redacted_command(command)},
                        )
                    exec_argv = _split_command(command)
                else:
                    run_via_shell = True
            else:
                exec_argv = _split_command(command)

            popen_kwargs = {
                "stdout": asyncio.subprocess.PIPE,
                "stderr": asyncio.subprocess.PIPE,
                "stdin": asyncio.subprocess.PIPE if stdin else None,
                "cwd": str(safe_cwd),
                "env": full_env,
                **new_session_kw,
            }
            # Apply the OS-level sandbox to the spawn kwargs. On Linux this
            # attaches a ``preexec_fn`` + ``pass_fds`` so the Landlock
            # ruleset is applied in the forked CHILD (never the parent); on
            # Windows it's a no-op (Job Object is applied after spawn).
            if policy is not None:
                try:
                    from kairos.sandbox import apply_to_subprocess
                    popen_kwargs = apply_to_subprocess(policy, popen_kwargs)
                except Exception:
                    logger.warning("terminal: failed to apply OS sandbox "
                                   "to subprocess; continuing without it",
                                   exc_info=True)
                # macOS's Seatbelt integration stores a profile marker that
                # is NOT a valid subprocess kwarg; terminal doesn't wrap with
                # sandbox-exec, so drop it (macOS isolation stays best-effort).
                popen_kwargs.pop("__kairos_seatbelt_profile", None)

            try:
                if run_via_shell:
                    process = await asyncio.create_subprocess_shell(
                        command, **hidden_kwargs(popen_kwargs))
                else:
                    # ``exec_argv`` is always set on the non-shell path
                    # (both branches that build it leave ``run_via_shell``
                    # False); the guard is here so the type is not Optional.
                    if not exec_argv:
                        raise RuntimeError("no argv built for exec")
                    process = await asyncio.create_subprocess_exec(
                        *exec_argv, **hidden_kwargs(popen_kwargs))
            except (TypeError, ValueError):
                # Some asyncio loops / Popen builds reject preexec_fn/pass_fds;
                # retry without them so the command still runs (at reduced
                # isolation) rather than failing outright.
                logger.warning("terminal: subprocess spawn rejected sandbox "
                               "kwargs; retrying without preexec_fn/pass_fds "
                               "(sandbox degraded)", exc_info=True)
                sandbox_degraded = True
                for k in ("preexec_fn", "pass_fds"):
                    popen_kwargs.pop(k, None)
                if run_via_shell:
                    process = await asyncio.create_subprocess_shell(
                        command, **hidden_kwargs(popen_kwargs))
                else:
                    if not exec_argv:
                        raise RuntimeError("no argv built for exec")
                    process = await asyncio.create_subprocess_exec(
                        *exec_argv, **hidden_kwargs(popen_kwargs))

            # Wire the OS-level sandbox for this child (Windows Job Object
            # KILL_ON_JOB_CLOSE; called in the child for Linux via the
            # preexec_fn above). Kept best-effort so a sandbox failure never
            # breaks the command.
            if policy is not None:
                try:
                    assign_child_to_sandbox(policy, process.pid)
                except Exception:
                    logger.warning("terminal: failed to attach OS sandbox "
                                   "to child pid=%s; continuing without it",
                                   process.pid, exc_info=True)

            if stdin is not None:
                # ``process.stdin`` is None when the child was created
                # without a stdin pipe; the ``if`` below guards the write and
                # the close is best-effort either way.
                stdin_stream = process.stdin
                try:
                    if stdin_stream is not None:
                        stdin_stream.write(stdin.encode("utf-8"))
                        await stdin_stream.drain()
                except (BrokenPipeError, ConnectionResetError) as exc:
                    # The child closed stdin before we finished writing (common
                    # for pipes / commands that never read stdin, and on
                    # shutdown). Server-side only — the command's result is
                    # unaffected — but the dropped input must leave a trace.
                    logger.warning("terminal: stdin write failed, input not "
                                   "delivered (command=%r): %s",
                                   str(command)[:120], type(exc).__name__)
                try:
                    if stdin_stream is not None:
                        stdin_stream.close()
                except Exception:
                    pass

            if stream and (on_stdout or on_stderr):
                stdout_bytes, stderr_bytes = await self._stream_process(
                    process, on_stdout, on_stderr, effective_timeout,
                )
                if stdout_bytes is None:
                    timed_out = True
                    stdout_bytes, stderr_bytes = b"", b""
            else:
                try:
                    stdout_bytes, stderr_bytes = await asyncio.wait_for(
                        process.communicate(), timeout=effective_timeout,
                    )
                except asyncio.TimeoutError:
                    timed_out = True
                    await self._kill_tree(process, kill_process_group)
                    stdout_bytes, stderr_bytes = b"", b""

            # Both branches above produce bytes (a timeout yields empty
            # output), but the streaming helper types them as Optional
            # because a killed process may not have produced either.
            if stdout_bytes is None:
                stdout_bytes = b""
            if stderr_bytes is None:
                stderr_bytes = b""

            output = _decode_console_output(stdout_bytes)
            error_output = _decode_console_output(stderr_bytes)

            if len(output) > self.max_output:
                output = _head_tail(output, self.max_output)
            if len(error_output) > self.max_output:
                error_output = _head_tail(error_output, self.max_output)

            combined = output
            if cwd_fallback:
                combined = (f"[cwd] requested directory was not usable; "
                            f"ran in {safe_cwd} instead.\n") + combined
            if error_output:
                combined += f"\n[stderr]\n{error_output}"

            duration = time.perf_counter() - start
            success = (process.returncode == 0) and not timed_out
            err_msg = None
            # ``success`` stays False for a non-zero exit so the Coder still
            # sees the stderr (agents/base.py feeds ``error`` into memory).
            # But the UI must not count "pytest found 2 failures" / "grep had
            # no matches" as a broken tool: failure_kind separates a command
            # that RAN and returned a result from a call that never ran.
            if timed_out:
                failure_kind = "timeout"
                err_msg = f"Command timed out after {effective_timeout}s"
            elif process.returncode != 0:
                failure_kind = "command_nonzero"
                err_msg = error_output or f"exit code {process.returncode}"
            else:
                failure_kind = "ok"
            # Never leave the model with a bare stderr blob when the next step
            # is knowable (e.g. "there is no bash here, use cmd syntax").
            hint = self._next_step_hint(shell_kind)
            if hint and not success:
                err_msg = f"{err_msg}\n{hint}" if err_msg else hint

            return ToolResult(
                success=success,
                output=combined,
                error=err_msg,
                metadata={
                    "failure_kind": failure_kind,
                    "return_code": process.returncode,
                    "cwd": str(safe_cwd),
                    "cwd_fallback": cwd_fallback,
                    "duration_s": round(duration, 3),
                    "timed_out": timed_out,
                    "command": redacted_command(command),
                    # How the command actually ran — 'git-bash' means POSIX
                    # syntax is valid here; 'cmd' means no POSIX shell exists;
                    # 'none' means argv execution with no shell at all.
                    "shell": shell_kind,
                    "bash_path": self._bash_path,
                    "env_overrides": list((env or {}).keys()),
                    "had_stdin": stdin is not None,
                    "streamed": bool(stream),
                    "sandbox_degraded": sandbox_degraded,
                },
            )
        except Exception as e:
            msg = str(e)
            if isinstance(e, NotADirectoryError) or "267" in msg:
                msg = (f"could not start the command ({e}). The working "
                       f"directory is not usable — re-open the project or pass "
                       f"an existing 'cwd'.")
            return ToolResult(success=False, output="", error=msg,
                              metadata={"failure_kind": "spawn_error"})

    # -- helpers ----------------------------------------------------------

    async def _stream_process(
        self,
        process: "asyncio.subprocess.Process",
        on_stdout: Optional[Callable[[str], None]],
        on_stderr: Optional[Callable[[str], None]],
        timeout_s: float,
    ) -> Tuple[Optional[bytes], Optional[bytes]]:
        """Stream child output to callbacks while collecting the final bytes.

        Returns ``(stdout_bytes, stderr_bytes)``. Either may be ``None``
        if the process was killed because of a timeout.
        """
        import asyncio as _asyncio

        out_chunks: List[bytes] = []
        err_chunks: List[bytes] = []

        async def _drain(stream, sink: List[bytes], cb) -> None:
            assert stream is not None
            while True:
                chunk = await stream.read(4096)
                if not chunk:
                    return
                sink.append(chunk)
                if cb:
                    try:
                        cb(_decode_console_output(chunk))
                    except Exception:
                        pass

        try:
            await _asyncio.wait_for(
                _asyncio.gather(
                    _drain(process.stdout, out_chunks, on_stdout),
                    _drain(process.stderr, err_chunks, on_stderr),
                ),
                timeout=timeout_s,
            )
        except _asyncio.TimeoutError:
            await self._kill_tree(process, True)
            return None, None

        # Drain anything still in the pipe buffers.
        try:
            rest_out, rest_err = await process.communicate()
            if rest_out:
                out_chunks.append(rest_out)
            if rest_err:
                err_chunks.append(rest_err)
        except Exception:
            pass
        return b"".join(out_chunks), b"".join(err_chunks)

    async def _kill_tree(
        self, process: "asyncio.subprocess.Process", use_group: bool,
    ) -> None:
        """Kill the child (and its group, on POSIX) and wait for it."""
        try:
            if use_group and os.name != "nt":
                # POSIX: kill the whole process group.
                import signal
                # ``getpgid``/``killpg`` exist only on POSIX; the
                # ``os.name`` guard above keeps them off Windows, but the
                # type checker does not know that, so they are reached
                # through ``os`` attributes that are looked up safely.
                getpgid = getattr(os, "getpgid", None)
                killpg = getattr(os, "killpg", None)
                if getpgid is None or killpg is None:
                    raise ProcessLookupError("process groups unsupported")
                try:
                    pgid = getpgid(process.pid)
                    killpg(pgid, signal.SIGTERM)
                except (ProcessLookupError, PermissionError):
                    pass
                try:
                    await asyncio.wait_for(process.wait(), timeout=2.0)
                    return
                except asyncio.TimeoutError:
                    pass
                try:
                    # ``SIGKILL`` is POSIX-only; the ``os.name`` guard above
                    # keeps this off Windows, but the type checker does not
                    # know that, so the constant is looked up safely.
                    sigkill = getattr(signal, "SIGKILL", None)
                    if sigkill is None:
                        raise ProcessLookupError("SIGKILL unsupported")
                    killpg(pgid, sigkill)
                except (ProcessLookupError, PermissionError):
                    pass
            else:
                # Windows or no group requested.
                try:
                    process.terminate()
                except ProcessLookupError:
                    pass
                try:
                    await asyncio.wait_for(process.wait(), timeout=2.0)
                    return
                except asyncio.TimeoutError:
                    pass
                try:
                    process.kill()
                except ProcessLookupError:
                    pass
            try:
                await asyncio.wait_for(process.wait(), timeout=2.0)
            except asyncio.TimeoutError:
                pass
        except Exception:
            # Swallow — best-effort cleanup.
            pass