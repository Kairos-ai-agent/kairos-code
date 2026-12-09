"""Structural screen for shell commands run with *full access*.

Why this exists
---------------
With full access on, :class:`kairos.tools.terminal.TerminalTool` hands the
command line to a real shell and lifts the allow-list, the head deny-list and
the cwd fence. What remains in that mode is a list of regexes matched against
the raw string (``TerminalTool.DENY_PATTERNS``). A regex over text cannot see
the command's *structure*, so it misses commands that are only dangerous after
the shell has done its work. All of these were verified to pass the regexes
before this module existed::

    rm -r -f ~                       # flags are separate tokens
    rm -rf --no-preserve-root /      # a flag between the flags and the path
    X=$HOME; rm -rf "$X"             # the target is a variable
    rm -rf "$(echo $HOME)"           # command substitution
    xargs -I{} rm -rf {} < dirs.txt  # the verb is not the head
    cd / && rm -rf etc               # the target is relative to a *new* cwd

This module answers the same question, but by reading the line the way the
shell will: split into simple commands, unwrap wrappers (``bash -c``, ``env``,
``xargs``, ``sudo``), track ``cd``, then ask — per destructive verb — "what
does this target resolve to?".

The rule is *destination*, not spelling
---------------------------------------
A destructive verb (``rm``/``del``/``rd``/``shred``/``dd``/``truncate``/
``mkfs*``/``format``/``diskpart``, ``find … -delete``/``-exec``, ``chmod -R``)
is allowed only when every target it names resolves to a path that

1. is not inside a protected tree (``/etc``, ``/usr``, the home tree,
   ``C:\\Windows``, …) and is not the filesystem root, and
2. is not the workspace itself or one of its ancestors.

The target is resolved *textually* against the effective ``cd`` chain, so a
POSIX path means the POSIX tree even on Windows (where ``Path("/etc")`` would
silently rebase onto the current drive).

A target the guard cannot see through — an unknown ``$VAR``, ``$(…)``, a
backtick, an ``xargs`` placeholder, a ``cd`` into somewhere unprovable — is
refused rather than guessed at: for a destructive verb "cannot prove" and
"must not" are the same answer.

Known limits (deliberate, not oversights)
-----------------------------------------
* **Script bodies are not read — but they are no longer waved through.**
  ``python -c "shutil.rmtree(...)"``, ``node -e …``, a committed ``.sh``,
  ``powershell -EncodedCommand``: opaque here, exactly as
  :mod:`kairos.data_guard` documents for SQL. Guessing inside them would
  refuse legitimate work while remaining bypassable. Instead, an interpreter
  head combined with an inline-execution flag is now reported as *unprovable*
  with an explicit reason (:data:`Verdict.requires_approval` /
  :func:`inline_execution_reason`), so the caller can demand approval rather
  than treating an opaque script as proven safe.
* **This is a screen, not a jail.** The hard boundary is the OS account the
  process runs as. The guard exists so a *model's* mistake cannot become a
  wiped home directory; it sits behind the existing pattern list rather than
  replacing it.
* **False negatives remain possible by construction** — a shell is
  Turing-complete. Every refusal is therefore logged with the rule that fired,
  and the suite pins both the refusals and the everyday commands that must keep
  working.

Fail-open on *internal* error
-----------------------------
:func:`check` never raises: if it breaks it logs and returns "no opinion", so
the pre-existing patterns (which run first) still decide. Fail-*closed* is
reserved for statements the guard understood and could not prove safe.
"""
from __future__ import annotations

import logging
import os
import posixpath
import re
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import List, Optional, Sequence, Tuple

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Verdict
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Verdict:
    """The guard's ruling on one command line."""

    allowed: bool
    reason: str = ""
    rule: str = ""
    segment: str = ""
    #: True when the command is not provably safe and must be approved by a
    #: higher layer. ``allowed`` stays True for such commands so the existing
    #: full-access predicate (which only consults ``allowed``) keeps its
    #: behaviour; the structured signal is ``requires_approval`` + ``reason``.
    requires_approval: bool = False


_ALLOW = Verdict(allowed=True)


def _deny(reason: str, rule: str, segment: str = "") -> Verdict:
    logger.info("SHELL_GUARD_DENY rule=%s segment=%r reason=%s",
                rule, segment[:200], reason)
    return Verdict(allowed=False, reason=reason, rule=rule, segment=segment)


# ---------------------------------------------------------------------------
# Vocabulary
# ---------------------------------------------------------------------------

# Verbs that delete or overwrite what they point at. Narrow on purpose: a wider
# set means more legitimate commands wrongly refused, and the screen is about
# *destroying data*, not about "commands we dislike".
_DESTRUCTIVE_HEADS = frozenset({
    "rm", "del", "erase", "rd", "rmdir", "shred", "sdelete", "wipefs",
    "dd", "truncate", "format", "diskpart", "fdisk", "parted", "mkfs",
    "cfdisk", "sgdisk",
    # PowerShell's own delete cmdlets and the aliases that reach them.
    "remove-item", "ri", "clear-content", "clc",
})

# Recursive permission/ownership changes: not a delete, but on a system root it
# is equally unrecoverable.
_RECURSIVE_META_HEADS = frozenset({"chmod", "chown", "chgrp", "attrib", "icacls"})

# Heads that are transparent runners: drop them and look at what they run.
# See ``_strip_prefixes`` for how each group's arguments are handled.
_BARE_WRAPPERS = frozenset({"nohup", "exec", "command", "builtin"})
_FLAGGED_WRAPPERS = frozenset({"env", "time", "xargs", "arch"})
_VALUED_WRAPPERS = frozenset({"timeout", "nice", "ionice", "stdbuf", "chrt"})

# Shells whose ``-c`` payload is itself a command line we can parse.
_SHELL_WRAPPERS = frozenset({"bash", "sh", "zsh", "dash", "ksh", "fish"})
_WINDOWS_SHELLS = frozenset({"powershell", "pwsh", "cmd"})

# Escalation: still refused with full access (the pattern list blocks the bare
# word; this also catches the wrapped forms).
_PRIVILEGE_HEADS = frozenset({"sudo", "doas", "su", "runas"})

# Interpreters whose inline-execution flags run an opaque program body. The
# screen deliberately does not read script bodies (a screen cannot prove a
# Turing-complete script safe), so any such combination is "unprovable" and is
# reported with an explicit reason instead of falling through to a bare allow.
_INTERPRETER_HEADS = frozenset({
    "python", "python3", "python2", "pypy", "py",
    "node", "nodejs", "deno", "bun", "ruby", "perl", "php",
    "pwsh", "powershell", "cmd",
    "bash", "sh", "zsh", "dash", "ksh", "fish",
})

# Matched after stripping leading '-'/'/' and lower-casing, so -c, /c, -e,
# --eval, -Command, -EncodedCommand, -enc, /k and friends all land here.
_INLINE_EXEC_FLAGS = frozenset({
    "c", "e", "eval", "exec", "command", "commandline",
    "encodedcommand", "encodedarguments", "enc", "k",
})


def _inline_flag(tokens: Sequence[str]) -> Optional[str]:
    """The first inline-execution flag in ``tokens`` (after the head), or None."""
    for tok in tokens[1:]:
        token = str(tok).strip()
        if token.lower().lstrip("-/") in _INLINE_EXEC_FLAGS:
            return token
    return None


def inline_execution_reason(command: str) -> Optional[str]:
    """Why ``command`` runs an unprovable inline script, or ``None``.

    An interpreter head (python / node / pwsh / bash / ...) combined with an
    inline-execution flag (``-c`` / ``-e`` / ``--eval`` / ``-Command`` /
    ``-EncodedCommand`` / ``-enc`` / ``/c`` / ``/k``) hands an opaque program
    body to a real interpreter. The structural screen does not read script
    bodies, so such a command cannot be proven safe here. It is reported with
    an explicit, structured refusal reason — never an empty one — instead of
    being silently waved through.
    """
    for segment in _split_segments(command):
        tokens = _strip_prefixes(_tokenize(segment))
        if not tokens:
            continue
        head = _head_of(tokens)
        if head not in _INTERPRETER_HEADS:
            continue
        flag = _inline_flag(tokens)
        if not flag:
            continue
        if flag.lower().lstrip("-/") in ("encodedcommand",
                                          "encodedarguments", "enc"):
            return ("inline execution via '%s %s': the encoded script body is "
                    "not decoded, so it cannot be proven safe" % (head, flag))
        return ("inline execution via '%s %s': the script body is not read, "
                "so it cannot be proven safe" % (head, flag))
    return None


# Absolute trees where a destructive verb is never acceptable. ``/`` itself is a
# *container* (see ``_container_roots``): ``/tmp`` is a fine place to clean up.
_POSIX_ROOTS = (
    "/bin", "/boot", "/dev", "/etc", "/home", "/lib", "/lib64", "/opt",
    "/proc", "/root", "/sbin", "/srv", "/sys", "/usr", "/var",
    "/System", "/Library", "/Applications", "/Users", "/private",
)

# Windows sub-trees that are system-wide (drive roots are added separately).
_WINDOWS_ENV_ROOTS = ("SystemRoot", "windir", "ProgramFiles",
                      "ProgramFiles(x86)", "ProgramData")

_RAW_DEVICE_RE = re.compile(
    r"^/dev/(?:sd[a-z]|nvme\d|hd[a-z]|mmcblk\d|disk\d|vd[a-z]|xvd[a-z])")
_DEVICE_REDIRECT_RE = re.compile(
    r"(?:>>?|\|)\s*/dev/(?:sd[a-z]|nvme\d|hd[a-z]|mmcblk\d|disk\d|vd[a-z]|xvd[a-z])")

# Something the guard cannot resolve into a path.
_UNPROVABLE_RE = re.compile(r"[$`]")

# ``VAR=value`` prefix: an environment assignment, not a command.
_ASSIGNMENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")

# Glob spellings that mean "everything in the current directory".
_WHOLE_CWD_GLOBS = frozenset({"*", ".*", "./*", "./.*", "*/*"})

_DRIVE_RE = re.compile(r"^[A-Za-z]:/")


# ---------------------------------------------------------------------------
# Splitting
# ---------------------------------------------------------------------------


def _split_segments(command: str) -> List[str]:
    """Split a command line on control operators, quote-aware.

    ``&&``, ``||``, ``;``, ``|``, ``&`` and newlines start a new simple command;
    text inside single or double quotes stays put. Redirections stay with their
    segment — their targets are the pattern list's business.
    """
    segments: List[str] = []
    buf: List[str] = []
    quote = ""
    i = 0
    n = len(command)
    while i < n:
        ch = command[i]
        if quote:
            buf.append(ch)
            if ch == quote:
                quote = ""
            elif ch == "\\" and quote == '"' and i + 1 < n:
                buf.append(command[i + 1])
                i += 1
            i += 1
            continue
        if ch in ("'", '"'):
            quote = ch
            buf.append(ch)
            i += 1
            continue
        if ch == "\\" and i + 1 < n:
            buf.append(ch)
            buf.append(command[i + 1])
            i += 2
            continue
        if command[i:i + 2] in ("&&", "||"):
            segments.append("".join(buf))
            buf = []
            i += 2
            continue
        if ch in (";", "|", "&", "\n"):
            # ``2>&1`` / ``&>`` are redirects, not command separators.
            if ch == "&" and buf and buf[-1] in (">", "<", "2", "1"):
                buf.append(ch)
                i += 1
                continue
            segments.append("".join(buf))
            buf = []
            i += 1
            continue
        buf.append(ch)
        i += 1
    segments.append("".join(buf))
    return [s.strip() for s in segments if s.strip()]


def _tokenize(segment: str) -> List[str]:
    """argv for one simple command; never raises."""
    try:
        from kairos.tools.terminal import _split_command

        tokens = list(_split_command(segment))
        if tokens:
            return tokens
    except Exception:  # noqa: BLE001 - fall back to a local splitter
        logger.debug("shell-guard: %r not splittable by the terminal helper",
                     segment[:80], exc_info=True)
    try:
        import shlex

        return shlex.split(segment, posix=True)
    except (ValueError, TypeError):
        return segment.split()


# ---------------------------------------------------------------------------
# Paths — resolved as *text* against the effective cd chain
# ---------------------------------------------------------------------------


def _home() -> str:
    return str(Path.home())


def _container_roots() -> List[str]:
    """Roots where only the root itself is protected, not its contents."""
    roots = ["/"]
    if os.name == "nt":
        roots.append(os.environ.get("SystemDrive", "C:") + "/")
    return roots


def _tree_roots() -> List[Path]:
    """System / home trees whose *contents* are protected as well as the root."""
    roots = [Path(p) for p in _POSIX_ROOTS]
    home = Path.home()
    roots.append(home)
    # The directory holding every user profile (``C:\\Users``): deleting it
    # removes every account on the machine, not just this one.
    if home.parent != Path(home.anchor):
        roots.append(home.parent)
    if os.name == "nt":
        for env in _WINDOWS_ENV_ROOTS:
            value = os.environ.get(env)
            if value:
                roots.append(Path(value))
    out: List[Path] = []
    seen = set()
    for root in roots:
        key = str(root).replace("\\", "/").rstrip("/").lower()
        if key and key not in seen:
            seen.add(key)
            out.append(root)
    return out


def _norm(text: str) -> str:
    """Normalize a posix-style path textually (``..`` folds without disk I/O)."""
    out = posixpath.normpath(text.replace("\\", "/"))
    # ``F:/`` folds to ``F:``, which Windows then treats as *drive-relative* —
    # a different (and wandering) location. Keep the root visible as ``F:/``.
    if re.fullmatch(r"[A-Za-z]:", out):
        out += "/"
    return out


def _is_absolute_text(text: str) -> bool:
    return (text.startswith("/") or text.startswith("//")
            or bool(_DRIVE_RE.match(text)))


def _expand_text(token: str) -> Tuple[Optional[str], str]:
    """Expand variables/tildes in one token. ``(text_or_None, why_unprovable)``."""
    text = token.strip()
    if not text:
        return None, "empty target"
    while len(text) >= 2 and text[0] == text[-1] and text[0] in ("'", '"'):
        text = text[1:-1]
    if not text:
        return None, "empty target"
    if "$(" in text or "`" in text:
        return None, "command substitution hides the target"
    if "{}" in text:
        # An xargs placeholder: the real argument is unknowable here.
        return None, "an xargs placeholder hides the target"

    home = _home()
    # Replacements go through ``lambda`` so a Windows path's backslashes are
    # never read as a regex group reference (``\\U`` in ``C:\\Users``).
    text = re.sub(r"^~(?=$|[\\/])", lambda _m: home, text)
    text = re.sub(r"^%USERPROFILE%(?=$|[\\/])", lambda _m: home, text,
                  flags=re.IGNORECASE)
    text = re.sub(r"%([A-Za-z_][A-Za-z0-9_]*)%",
                  lambda m: os.environ.get(m.group(1).upper(), m.group(0)), text)
    text = re.sub(r"\$\{?HOME\}?(?![A-Za-z0-9_])", lambda _m: home, text)
    text = re.sub(r"\$\{?USERPROFILE\}?(?![A-Za-z0-9_])", lambda _m: home, text)
    text = re.sub(r"\$\{?(?:TMPDIR|TEMP|TMP)\}?",
                  lambda _m: tempfile.gettempdir(), text)
    if _UNPROVABLE_RE.search(text):
        return None, "an unresolved variable or substitution hides the target"
    if re.search(r"%[A-Za-z_][A-Za-z0-9_]*%", text):
        return None, "an unresolved %VAR% hides the target"
    return _norm(text), ""


def _join(cwd_text: str, text: str) -> str:
    """Resolve ``text`` against the effective cwd; ``""`` when that is unknown."""
    if _is_absolute_text(text):
        return _norm(text)
    if not cwd_text:
        return ""
    return _norm(cwd_text.rstrip("/") + "/" + text)


def _text_under_workspace(joined: str, origin: Optional[Path]) -> bool:
    """True when ``joined`` is strictly inside ``origin`` (text comparison).

    Textual on purpose: it has to answer before the path is resolved, because
    the refusal it bypasses (a protected tree such as ``/home``) is itself a
    textual check on the path as written.
    """
    if origin is None:
        return False
    base = str(origin).replace("\\", "/").rstrip("/").lower()
    target = joined.replace("\\", "/").rstrip("/").lower()
    return bool(base) and target != base and target.startswith(base + "/")


def _literal_reason(posix_text: str, origin: Optional[Path] = None) -> str:
    """Refuse devices and system roots *as written* (host-independent)."""
    text = posix_text.replace("\\", "/")
    if _RAW_DEVICE_RE.match(text):
        return f"{text} is a raw device"
    if text == "/":
        return f"{text} is the filesystem root"
    # A path inside the workspace is ordinary work even when the tree it sits
    # in is protected *as a whole* — a checkout under ``/home/...`` is the
    # normal POSIX layout, and where CI runners put it.
    if _text_under_workspace(text, origin):
        return ""
    for root in _POSIX_ROOTS:
        if text == root or text.startswith(root + "/"):
            return f"{text} is inside the protected tree {root}"
    return ""


def _is_under(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def _is_ancestor(candidate: Path, of: Path) -> bool:
    """True when ``candidate`` is ``of`` or one of its ancestors."""
    try:
        of.relative_to(candidate)
        return True
    except ValueError:
        return False


def _protected_reason(path: Path, cwd: Optional[Path],
                      origin: Optional[Path] = None) -> str:
    """Why ``path`` is off-limits to a destructive verb (``""`` when it is not).

    ``cwd`` is where the command chain has ``cd``-ed to; ``origin`` is the
    workspace the terminal was created with. Both are protected: after
    ``cd ..``, deleting the directory the chain came *from* is still deleting
    the workspace.
    """
    posix = str(path).replace("\\", "/")
    if _RAW_DEVICE_RE.match(posix):
        return f"{path} is a raw device"
    for root in _container_roots():
        if posix.lower().rstrip("/") == root.lower().rstrip("/"):
            return f"{path} is the filesystem root"
    for base in (cwd, origin):
        if base is not None and _is_ancestor(path, base):
            return f"{path} is the workspace {base} or one of its ancestors"
    # Strictly inside the workspace: that is where the agent is supposed to
    # work. The workspace root and its ancestors were refused just above, so
    # ``rm -rf build`` is allowed while ``rm -rf .`` is not. Needed because a
    # POSIX checkout normally lives under ``$HOME`` (CI runners put it there),
    # where the home-tree rule would otherwise refuse every in-project delete.
    if origin is not None and path != origin and _is_under(path, origin):
        return ""
    # The OS temp directory is *made* for deletion; living under the home tree
    # must not turn ordinary scratch cleanup into a refusal. Checked after the
    # workspace rule so a workspace inside /tmp stays protected.
    try:
        tmp = Path(tempfile.gettempdir()).resolve()
        if path != tmp and _is_under(path, tmp):
            return ""
    except (OSError, ValueError, RuntimeError) as exc:
        # Without the temp probe the tree checks still run; the only cost is
        # that a temp-dir cleanup may be refused as a home-tree wipe.
        logger.debug("shell-guard: temp-dir probe failed (%s)", exc)
    for tree in _tree_roots():
        if path == tree or _is_under(path, tree):
            return f"{path} is inside the protected tree {tree}"
    return ""


def _target_denial(token: str, cwd_text: str, cwd_path: Optional[Path],
                   origin: Optional[Path] = None) -> str:
    """Why ``token`` may not be a destructive target (``""`` when it may)."""
    text, why = _expand_text(token)
    if text is None:
        return why
    joined = _join(cwd_text, text)
    if not joined:
        return "the working directory is unknown, so this target cannot be proven"
    literal = _literal_reason(joined, origin)
    if literal:
        return literal
    try:
        path = Path(joined).expanduser().resolve()
    except (OSError, ValueError, RuntimeError) as exc:
        return f"target {token!r} cannot be resolved ({exc})"
    return _protected_reason(path, cwd_path, origin)


def _looks_unprovable(reason: str) -> bool:
    """True when a refusal means "could not see through it", not "protected"."""
    return ("hides the target" in reason or "cannot be resolved" in reason
            or "working directory is unknown" in reason)


def _denial_verdict(prefix: str, why: str, segment: str) -> Verdict:
    rule = ("shell.unprovable-target" if _looks_unprovable(why)
            else "shell.protected-target")
    return _deny(f"{prefix}: {why}", rule, segment)


# ---------------------------------------------------------------------------
# Statement analysis
# ---------------------------------------------------------------------------


def _basename(token: str) -> str:
    return token.replace("\\", "/").rsplit("/", 1)[-1].lower()


def _head_of(tokens: Sequence[str]) -> str:
    """The executable name that decides the verb, with suffixes folded."""
    if not tokens:
        return ""
    head = _basename(tokens[0])
    if " " in head:  # a quoted blob such as "rm -rf ~" arriving as one token
        head = head.split()[0]
    for suffix in (".exe", ".com", ".bat", ".cmd", ".ps1"):
        if head.endswith(suffix):
            head = head[: -len(suffix)]
    if head.startswith("mkfs."):
        return "mkfs"
    return head


def _strip_prefixes(tokens: Sequence[str]) -> List[str]:
    """Drop ``VAR=value`` assignments and transparent wrapper heads.

    The distinction matters: ``nohup``'s next token is always the command, so
    stripping flags after it would eat ``bash -c``'s ``-c`` and turn a refusal
    into an allowance (``nohup bash -c 'rm -rf ~'`` used to slip through).
    """
    toks = list(tokens)
    guard = 0
    while toks and guard < 12:
        guard += 1
        if _ASSIGNMENT_RE.match(toks[0]):
            toks.pop(0)
            continue
        base = _head_of(toks[:1])
        if base in _BARE_WRAPPERS:
            toks.pop(0)
            continue
        if base in _FLAGGED_WRAPPERS or base in _VALUED_WRAPPERS:
            toks.pop(0)
            while toks and (toks[0].startswith("-")
                            or (base == "xargs" and "{}" in toks[0])):
                toks.pop(0)
            if base in _VALUED_WRAPPERS and toks and not toks[0].startswith("-"):
                toks.pop(0)  # the duration / nice-level value
            continue
        break
    return toks


def _operands(tokens: Sequence[str]) -> List[str]:
    """Non-flag arguments, honouring ``--`` and ``-Flag:value``."""
    out: List[str] = []
    after_ddash = False
    for tok in tokens[1:]:
        if not after_ddash and tok == "--":
            after_ddash = True
            continue
        if not after_ddash and tok.startswith("-") and tok != "-":
            # ``-Path:C:\\x`` (PowerShell) hides the target after the colon.
            if ":" in tok:
                out.append(tok.split(":", 1)[1])
            continue
        out.append(tok)
    return out


def _check_targets(head: str, operands: Sequence[str], cwd_text: str,
                   cwd_path: Optional[Path], segment: str,
                   origin: Optional[Path] = None) -> Optional[Verdict]:
    """Refuse a destructive head whose target is protected or unprovable."""
    for tok in operands:
        if tok in _WHOLE_CWD_GLOBS:
            return _deny(
                f"'{tok}' would remove everything in the working directory",
                "shell.whole-cwd-glob", segment)
        why = _target_denial(tok, cwd_text, cwd_path, origin)
        if why:
            return _denial_verdict(head, why, segment)
    return None


def _check_dd(tokens: Sequence[str], cwd_text: str, cwd_path: Optional[Path],
              segment: str, origin: Optional[Path] = None) -> Optional[Verdict]:
    """``dd`` writes to ``of=``; that is the target that matters."""
    for tok in tokens[1:]:
        if not tok.lower().startswith("of="):
            continue
        why = _target_denial(tok.split("=", 1)[1], cwd_text, cwd_path, origin)
        if why:
            return _denial_verdict("dd of=", why, segment)
    return None


def _check_find(tokens: Sequence[str], cwd_text: str, cwd_path: Optional[Path],
                segment: str, origin: Optional[Path] = None) -> Optional[Verdict]:
    """``find`` matters only when it deletes or executes something."""
    lowered = [t.lower() for t in tokens]
    if "-delete" not in lowered and not any(
            t in ("-exec", "-execdir", "-ok", "-okdir") for t in lowered):
        return None
    roots = [t for t in tokens[1:]
             if not t.startswith(("-", "(", "!", ")")) and t not in (";", "\\;")]
    for tok in roots or ["."]:
        why = _target_denial(tok, cwd_text, cwd_path, origin)
        if why:
            return _denial_verdict("find", why, segment)
    return None


def _shell_payload(tokens: Sequence[str]) -> str:
    """The command string a shell wrapper will execute (``""`` when unknown).

    On Windows ``CommandLineToArgvW`` does not treat ``'`` as a quote, so
    ``bash -c 'rm -rf ~'`` tokenizes with the quotes still attached to the
    pieces; they are stripped here so the inner screen sees what the shell
    will actually run.
    """
    payload = ""
    for i, tok in enumerate(tokens[1:], start=1):
        if tok in ("-c", "/c", "/C", "-Command", "-command"):
            payload = " ".join(tokens[i + 1:])
            break
        if tok.lower().lstrip("-/") in ("encodedcommand",
                                        "encodedarguments", "enc"):
            # Base64 script body: deliberately not decoded. Returning "" here
            # used to mean "no payload to screen" and silently allowed the
            # whole command; inline_execution_reason() now turns exactly this
            # case into an explicit, structured "cannot prove" reason instead
            # of an empty one.
            return ""
        if not tok.startswith("-"):
            break
    return payload.strip().strip("'\"").strip()


def _is_recursive(flags: Sequence[str],
                  windows_short: Sequence[str] = ()) -> bool:
    for tok in flags:
        lowered = tok.lower()
        if lowered.startswith("--"):
            if "recursive" in lowered:
                return True
            continue
        if tok.startswith("-") and "r" in lowered:
            return True
        if lowered in windows_short:
            return True
    return False


def _segment_verdict(segment: str, cwd_text: str, cwd_path: Optional[Path],
                     depth: int,
                     origin: Optional[Path] = None
                     ) -> Tuple[Optional[Verdict], Optional[str]]:
    """Ruling for one simple command, plus the cwd text it leaves behind."""
    if _DEVICE_REDIRECT_RE.search(segment):
        return _deny("a redirection writes straight into a raw device",
                     "shell.raw-device-redirect", segment), None
    tokens = _strip_prefixes(_tokenize(segment))
    if not tokens:
        return None, None
    head = _head_of(tokens)

    if head in _PRIVILEGE_HEADS:
        return _deny(f"'{head}' escalates privileges; full access does not "
                     f"grant root", "shell.privilege", segment), None

    if head in _SHELL_WRAPPERS or head in _WINDOWS_SHELLS:
        payload = _shell_payload(tokens)
        if payload and depth < 3:
            inner = check(payload, cwd=cwd_path, _depth=depth + 1,
                          _origin=origin)
            if not inner.allowed:
                return inner, None
        return None, None

    if head == "cd":
        ops = _operands(tokens)
        if not ops:
            return None, _home()
        text, _why = _expand_text(ops[0])
        if text is None:
            # A cwd we cannot prove makes every later relative target unknown.
            logger.info("SHELL_GUARD_CWD_UNKNOWN segment=%r", segment[:120])
            return None, ""
        return None, _join(cwd_text, text)

    if head in _DESTRUCTIVE_HEADS:
        if head == "dd":
            return _check_dd(tokens, cwd_text, cwd_path, segment, origin), None
        return _check_targets(head, _operands(tokens), cwd_text, cwd_path,
                              segment, origin), None

    if head in _RECURSIVE_META_HEADS:
        flags = [t for t in tokens[1:] if t.startswith(("-", "/"))]
        if _is_recursive(flags, windows_short=("/s", "/t")):
            ops = [t for t in _operands(tokens) if not t[:1].isdigit()]
            return _check_targets(head, ops, cwd_text, cwd_path, segment,
                                  origin), None
        return None, None

    if head == "find":
        return _check_find(tokens, cwd_text, cwd_path, segment, origin), None

    return None, None


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def check(command: str, *, cwd: Optional[Path] = None, _depth: int = 0,
          _origin: Optional[Path] = None) -> Verdict:
    """Screen ``command`` structurally. Never raises; never executes anything."""
    if not command or not command.strip():
        return _ALLOW
    try:
        cwd_path: Optional[Path] = (
            Path(cwd).resolve() if cwd is not None else Path.cwd().resolve())
        origin = _origin if _origin is not None else cwd_path
        cwd_text = str(cwd_path).replace("\\", "/")
        for segment in _split_segments(command):
            verdict, next_cwd = _segment_verdict(segment, cwd_text, cwd_path,
                                                 _depth, origin)
            if verdict is not None and not verdict.allowed:
                return verdict
            if next_cwd is not None:
                cwd_text = next_cwd
                # Keep the Path view in step, so tree/ancestor checks apply to
                # the directory the command actually moved into.
                cwd_path = Path(cwd_text) if _is_absolute_text(cwd_text) else None
        # No destructive target was refused above. An interpreter running an
        # inline script is opaque to this screen: mark it as "unprovable ->
        # approval required" with an explicit reason rather than returning the
        # bare allow verdict (which carried no reason at all). ``allowed`` stays
        # True so the existing full-access predicate keeps its behaviour; the
        # structured signal is ``requires_approval`` + ``reason`` / ``rule``.
        reason = inline_execution_reason(command)
        if reason:
            return Verdict(allowed=True, requires_approval=True, reason=reason,
                           rule="shell.unprovable-inline-script")
        return _ALLOW
    except Exception:  # noqa: BLE001 - a screen bug must not break the tool
        logger.warning("shell-guard failed on %r; leaving the decision to the "
                       "pattern list", command[:160], exc_info=True)
        return _ALLOW
