"""The one place a tool call is allowed to become an action.

Muse calls its version Sentinel: a separate authority that gates actions and
network egress, which the agent can propose to but never override. Kairos had a
permission policy and an approval ladder, and neither was wired to execution --
``PermissionPolicy`` was constructed in exactly one route and no tool call ever
consulted it. A policy nothing reads is not a policy.

This module is the missing enforcement point, and it is deliberately one
function: every built-in tool and every MCP tool reaches the outside world
either through ``Agent._dispatch_tool_with_args`` (the Coder / Reviewer lane)
or through :func:`authorize_tool` (the two skeleton chat lanes), so the ruling
always happens here. There is no third route back to ``tool.execute``.

What it enforces, in order
--------------------------
1. **Hard rules first, and no standing ALLOW can override them.** Credential
   stores, tainted egress and tainted secret reads are refused even when a user
   rule says ``allow``. A "remember" grant is scoped to the resource that was
   approved; it never becomes ``tool(*)`` for a non-shell tool.
2. **The user's standing rules decide everything else.** ``PermissionPolicy``
   DENY still refuses outright; ALLOW grants the actions the hard rules did not
   refuse. This is the documented escape hatch for an advisory-mode ask, not a
   licence to re-open a credential store or an exfiltration route.
3. **Credential stores are never the agent's business.** Private keys, cloud
   credentials, ``.netrc``/``.git-credentials`` and this app's own settings file
   are refused outright, read or write, in every mode.
4. **Tainted egress.** Once a run has read something it cannot vouch for -- a web
   page, a third-party MCP server's output -- actions that send data out (network
   tools, ``git push``, or a shell command invoking curl/wget/ssh/nc) are refused.
   This is the link that turns a prompt injection into an exfiltration, and it is
   the reason the gate exists.
5. **Tainted secrets.** In a tainted run, reading a ``.env``/secrets file is
   refused too. The write side stays allowed: adding a variable to ``.env`` is a
   normal development task and shows up in the diff.

What it deliberately does not do
--------------------------------
The approval ladder (SUGGEST / EDIT / FULL_AUTO) stays advisory, because the app
has no channel that can ask the user and wait for an answer -- there is an
``/approval/decide`` endpoint that computes a verdict and nothing that blocks.
Shipping a gate that turned every ASK into a refusal would lock the user out of
their own agent on the first file write. Set ``KAIROS_SENTINEL_STRICT=1`` to make
ASK mean deny once an approval channel exists, and see ``Ruling.strict``.

Failures inside the gate fail open, loudly
------------------------------------------
A bug in the gate must not brick the agent, so an exception inside
``authorize()`` allows the call, logs a warning, and records an ``error`` entry in
the audit trail. Silent fallbacks are how a gate rots: this one leaves a trace.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import threading
import time
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from kairos.approval import DEFAULT_MODE, ApprovalMode, effective_mode, mode_from_env
from kairos.permissions import Decision, PermissionPolicy, PermissionRule
from kairos.taint import TaintTracker, is_network_tool

logger = logging.getLogger(__name__)

# Shell verbs that move data off the machine (or pull code in). Matched against a
# command string, so keep them specific: "git push" is egress, "git status" is not.
EGRESS_COMMAND_MARKERS: Tuple[str, ...] = (
    "curl", "wget", "nc ", "ncat", "netcat", "telnet", "ssh ", "scp ", "sftp",
    "rsync", "invoke-webrequest", "invoke-restmethod", "iwr ", "irm ",
    "http.client", "urlopen", "requests.get", "requests.post", "httpx",
    "git push", "git remote add", "docker push", "npm publish", "twine upload",
    "pip install", "pip3 install", "npm install", "npm i ", "yarn add",
    "pnpm add", "cargo install", "go install", "apt-get", "choco install",
    "winget install", "certutil -urlcache", "bitsadmin",
)

# Reading a private key or a cloud credential is never part of a coding task.
CREDENTIAL_PATH_MARKERS: Tuple[str, ...] = (
    ".ssh/id_rsa", ".ssh/id_dsa", ".ssh/id_ecdsa", ".ssh/id_ed25519",
    ".ssh/identity", "id_rsa", "id_ed25519", ".aws/credentials", ".aws/config",
    ".netrc", "_netrc", ".git-credentials", ".docker/config.json",
    ".kube/config", ".npmrc", ".pypirc", "keystore.jks", ".kdbx",
)

# Files that hold secrets but are also edited in the course of normal work:
# reading them in a tainted run is refused, writing them is not.
SECRET_FILE_MARKERS: Tuple[str, ...] = (
    ".env", "secrets.json", "credentials.json", "secret.yaml", "secrets.yaml",
    "settings.json",
)

# Tools whose whole job is to write. Used only for reporting and for the strict
# ladder; the taint rules do not depend on this classification.
WRITE_TOOLS = frozenset({"file_write", "file_edit", "apply_patch", "str_replace"})

# Redactions applied to anything this module stores or prints.
_REDACTIONS: Tuple[Tuple[re.Pattern, str], ...] = (
    (re.compile(r"sk-[A-Za-z0-9_\-]{16,}"), "sk-<redacted>"),
    (re.compile(r"sk-ant-[A-Za-z0-9_\-]{16,}"), "sk-ant-<redacted>"),
    (re.compile(r"gh[pousr]_[A-Za-z0-9]{16,}"), "<github-token-redacted>"),
    (re.compile(r"github_pat_[A-Za-z0-9_]{16,}"), "<github-token-redacted>"),
    (re.compile(r"AKIA[0-9A-Z]{16}"), "<aws-key-redacted>"),
    (re.compile(r"(?i)bearer\s+[A-Za-z0-9_\-\.]{20,}"), "Bearer <redacted>"),
    (re.compile(r"(?i)(password|passwd|token|secret|api[_-]?key)(\s*[=:]\s*)\S+"),
     r"\1\2<redacted>"),
)


def redact(text: str) -> str:
    """Strip credential-shaped substrings. Applied before anything is stored."""
    if not text:
        return text
    out = text
    for pattern, replacement in _REDACTIONS:
        out = pattern.sub(replacement, out)
    return out


def digest(args: Any) -> str:
    """A stable fingerprint of the arguments, so the log need not hold them."""
    try:
        blob = json.dumps(args, sort_keys=True, default=str)
    except Exception:  # noqa: BLE001
        blob = repr(args)
    return hashlib.sha256(blob.encode("utf-8", "replace")).hexdigest()[:16]


# Argument names that name a *target* (a path, a command, a URL, a snippet).
# Most specific first. Extended with the file/code/script spellings (P1-8);
# ``content`` is deliberately absent -- it is data, not a target, and pulling
# it in would break the app-key-store check, which matches a whole path.
_RESOURCE_KEYS = (
    "url", "command", "path", "file_path", "file", "code", "script",
    "pattern", "query", "subcommand", "task", "label",
)


def _resource_values(node: Any, _depth: int = 0) -> List[str]:
    """Collect every resource-ish value anywhere inside ``node`` (P1-8).

    ``multi_edit`` passes ``edits=[{path: ...}, ...]``: the old top-level
    lookup saw no ``path`` and returned an empty / meaningless target, so a
    policy rule or a credential marker buried in the edits was invisible.
    Recursing through dicts and lists finds each nested ``path`` / ``code`` /
    ``command`` while skipping plain string payloads (``content``, ``args``).

    Nothing is truncated: the policy decision must see the *whole* argument,
    so a dangerous tail can no longer be pushed past a 400-character cut by
    padding the front of a command or a path.
    """
    if _depth > 8:
        return []
    found: List[str] = []
    if isinstance(node, str):
        return [node.strip()] if node.strip() else []
    if isinstance(node, dict):
        for key, value in node.items():
            if str(key).strip().lower() in _RESOURCE_KEYS:
                if isinstance(value, str):
                    if value.strip():
                        found.append(value.strip())
                else:
                    found.extend(_resource_values(value, _depth + 1))
            elif isinstance(value, (dict, list, tuple)):
                # e.g. ``edits: [...]`` -- the nested structure carries the
                # real targets; recurse into it.
                found.extend(_resource_values(value, _depth + 1))
    elif isinstance(node, (list, tuple)):
        for item in node:
            found.extend(_resource_values(item, _depth + 1))
    return found


def resource_of(tool: str, args: Any) -> str:
    """The most useful single string describing what a call touches.

    P1-8: recursively extracts every path / file / command / code value,
    untruncated, so ``policy.check`` and the credential / secret / egress
    probes all judge the whole argument. ``redact`` is still applied before
    the value is stored or shown: it only strips credential-shaped
    substrings and cannot mask a path or command marker, so the decision is
    unaffected while the audit trail stays safe.
    """
    values = _resource_values(args)
    if not values:
        return ""
    return redact(" ".join(values))


# Actions on the browser / desktop that only *read*. In a tainted run these stay
# allowed: they are how the agent describes what it saw, and neither a screenshot
# nor a console dump can carry data out. Everything else those two tools do can
# (a navigation puts data in a URL, a click or a keystroke submits it somewhere).
_READ_ONLY_SCREEN_ACTIONS = frozenset({
    "screenshot", "capture", "current", "console", "history",
    "screen_size", "content", "text", "close",
})

# Tools whose name says nothing about whether they are egress: `browser` matches
# the network prefix rule and would be refused for *every* action, including the
# screenshot the agent needs to verify its own work.
_ACTION_JUDGED_TOOLS = ("browser", "computer_use")

# Tools added by the P0-5 batch that only read/write *inside* the project
# root (they declare READ_FILE / WRITE_FILE, never an outbound capability).
# They register their capabilities by class declaration, so recognising them
# here keeps the tail independent of import order: a tainted run must still be
# able to use a reader even if its module has not been imported in this
# process yet.
_IN_ROOT_NEW_TOOLS = frozenset({
    "data_analyze", "xlsx_read", "doc_read", "doc_search",
    "output_ref_get", "make_document",
})

# 2026-11-11 policy change ("default allow unless it touches the machine"):
# a python_run snippet is the agent's daily calculator -- arithmetic, parsing,
# a quick data transform -- and asking for a human signature on every one of
# those turned the approval channel into noise. What the ask is *for* is the
# machine itself: system directories, installed software, the registry,
# services, processes, power. These patterns name that line. A hit keeps the
# P0-5 forced ask (and, with no approval channel, the fail-closed refusal);
# a miss lets the ordinary mode ladder decide, so FULL_AUTO runs the snippet
# silently. Deliberately crude (flat regex over the whole snippet, reads and
# writes alike): a false positive costs one confirmation, a false negative
# silently wipes C:\Windows.
_SYSTEM_TOUCH_PATTERNS: Tuple[re.Pattern, ...] = tuple(
    re.compile(pat, re.IGNORECASE) for pat in (
        # -- software install / uninstall -----------------------------------
        r"\bpip3?\s+install\b", r"\bpip3?\s+uninstall\b",
        r"\bpython3?\s+-m\s+pip\b",
        r"\bwinget\b", r"\bmsiexec\b", r"\bchoco\s+(install|uninstall|upgrade)\b",
        r"\bscoop\s+(install|uninstall)\b",
        r"\bnpm\s+(install|i)\s+(-g|--global)\b",
        # -- registry --------------------------------------------------------
        r"\bwinreg\b", r"\bregedit\b",
        r"\breg(\.exe)?\s+(add|delete|import|export|load|save|restore|compare)\b",
        # -- system directories (any touch, read included) -------------------
        r"c:[/\\]+windows\b", r"c:[/\\]+program files", r"c:[/\\]+programdata\b",
        r"%systemroot%", r"%windir%",
        r"\b/etc\b", r"\b/usr/\b", r"\b/boot\b", r"\b/var/log\b",
        # -- processes / services / power / accounts -------------------------
        r"\btaskkill\b", r"\bos\.kill\b", r"\bshutdown\s+(/|-)",
        r"\bschtasks\b", r"\bwmic\b",
        r"\bsc(\.exe)?\s+(config|create|delete|stop|start|failure)\b",
        r"\bnet(\.exe)?\s+(stop|start|user|localgroup)\b",
        r"\bwin32serviceutil\b", r"\bpsutil\.win_service",
        # -- shell escape hatches (arbitrary system reach) -------------------
        r"\bpowershell\b", r"\bpwsh\b", r"\bcmd\.exe\b", r"\bcmd\s*/c\b",
        r"\bsudo\b", r"\bsu\s+(-\w|\s)",
        # -- disk / boot destroyers ------------------------------------------
        r"\bformat\s+[a-z]:", r"\bdiskpart\b", r"\bbcdedit\b",
        r"\bmkfs\b", r"\bdd\s+if=",
    ))


def python_run_touches_system(snippet: str) -> bool:
    """Does this python_run code reach the machine outside the workspace?

    Judges the *whole* snippet (``resource_of`` already concatenates every
    argument value), so a buried ``os.system(...)`` is as visible as the
    first line. Crude by design -- see ``_SYSTEM_TOUCH_PATTERNS``.

    Before matching, ``'x', 'y'`` argv-list separators are folded to spaces,
    so ``subprocess.run(['reg', 'add', ...])`` reads as ``reg add`` -- the
    same two-word sequence the shell form would produce.
    """
    text = re.sub(r"['\"]\s*,\s*['\"]", " ", snippet or "")
    return any(pat.search(text) for pat in _SYSTEM_TOUCH_PATTERNS)


def _default_egress(tool: str) -> Tuple[bool, str]:
    """P1-8: default-deny for any tool with no explicit egress rule above.

    The old tail returned ``(False, "")`` for everything the substring rules
    did not name -- including ``python_run`` (a full-privilege child process)
    and any third-party MCP tool not spelled ``__fetch``. In a tainted run we
    cannot prove such a call will not move data out, so it is egress on the
    safe side:

    * a tool that declares an outbound capability at runtime
      (``EXEC_PROCESS`` / ``NETWORK`` / ``EXTERNAL_WRITE``) -- ``python_run``
      is the shipped case -- has no command-level rule to judge;
    * an unregistered / unknown tool, and an unclassified ``mcp_`` tool,
      cannot be vouched for at all.

    The explicit branches above (terminal / git / browser / computer_use /
    network / named MCP verbs) are unchanged, and known, purely in-root tools
    keep their old allowance. That preserves the existing allow/deny
    calibration (editing the repo, running tests, committing, spawning a
    child after a tainted read) while closing the default-allow hole.
    """
    try:
        from kairos.capabilities import (Capability, force_approval_required,
                                         resolve_capabilities,
                                         runtime_capabilities)
        declared = runtime_capabilities(tool)
        if declared and (declared & {Capability.EXEC_PROCESS,
                                     Capability.NETWORK,
                                     Capability.EXTERNAL_WRITE}):
            return True, (f"{tool} declares an outbound capability with no "
                          f"explicit egress rule (default-deny)")
        caps = resolve_capabilities(tool)
        if (tool or "").startswith("mcp_"):
            return True, (f"{tool} is an unclassified MCP tool; treating it "
                          f"as egress (default-deny)")
        if force_approval_required(tool):
            return True, (f"{tool} requires a forced approval; treating it "
                          f"as egress (default-deny)")
        if caps is None and tool not in _IN_ROOT_NEW_TOOLS:
            return True, (f"{tool} is not a registered tool; treating it as "
                          f"egress (default-deny)")
    except Exception as exc:  # noqa: BLE001 - a broken gate must fail closed
        logger.debug("egress capability lookup failed for %s: %s", tool, exc)
        return True, f"egress check failed for {tool}; refusing (fail-closed)"
    return False, ""


def is_egress(tool: str, args: Any) -> Tuple[bool, str]:
    """Does this call send data out (or pull code in)?"""
    if tool in _ACTION_JUDGED_TOOLS:
        action = ""
        if isinstance(args, dict):
            action = str(args.get("action") or "").strip().lower()
        if action in _READ_ONLY_SCREEN_ACTIONS:
            return False, ""
        return True, f"{tool} {action or 'action'} can carry data out"
    if is_network_tool(tool):
        return True, f"{tool} reaches the network"
    if tool == "git":
        sub = ""
        if isinstance(args, dict):
            sub = str(args.get("subcommand") or "")
            sub += " " + str(args.get("args") or "")
        if "push" in sub.lower() or "remote add" in sub.lower():
            return True, "git push publishes the repository"
        return False, ""
    if tool == "terminal":
        command = ""
        if isinstance(args, dict):
            command = str(args.get("command") or "")
        lowered = command.lower()
        for marker in EGRESS_COMMAND_MARKERS:
            if marker in lowered:
                return True, f"shell command uses {marker.strip()!r}"
        # Interpreter one-liners hide egress behind an inline code flag
        # (`python -c "urllib.request.urlopen('http://...')"`), which the
        # substring markers above miss. When an interpreter head runs inline
        # code that names a network primitive / URL, treat it as egress.
        if _interpreter_one_liner_egress(command):
            return True, "interpreter one-liner may reach the network"
        return False, ""
    if tool.startswith("mcp_") and tool.endswith(("__fetch", "__request", "__post",
                                                  "__send", "__upload", "__publish")):
        return True, f"{tool} looks like an outbound call"
    # P1-8: no explicit rule judged this tool -> default-deny (safe side).
    return _default_egress(tool)


def _app_key_store_paths() -> Tuple[str, ...]:
    """This app's own credential file, in the shapes a path might arrive in.

    ``settings.json`` on its own is too generic a marker -- a repository is full of
    ``settings.json`` files the agent may legitimately edit. The app's key store is
    identified by its actual location, plus the relative form used in this repo.
    """
    paths = ["data/settings.json"]
    try:
        from kairos.config.settings import settings
        base = getattr(settings, "data_dir", None)
        if base:
            paths.append(str(Path(base) / "data" / "settings.json"))
            paths.append(str(Path(base) / "settings.json"))
    except Exception:  # noqa: BLE001
        pass
    return tuple(p.replace("\\", "/").lower() for p in paths)


def _is_app_key_store(resource: str) -> bool:
    target = (resource or "").replace("\\", "/").lower()
    if not target:
        return False
    return any(target == p or target.endswith("/" + p) for p in _app_key_store_paths())


def _matches_any(text: str, markers: Tuple[str, ...]) -> Optional[str]:
    lowered = (text or "").replace("\\", "/").lower()
    for marker in markers:
        if marker in lowered:
            return marker
    return None


# Interpreter heads whose *inline* code (`-c` / `-e` / `-r` / `/c` …) can reach
# the network without containing a literal `curl`/`wget` token. Detecting these
# closes the SSRF gap where `python -c "...urlopen..."` slipped past the
# substring markers above.
_INTERPRETER_ONE_LINER_HEADS = frozenset({
    "python", "python3", "python3.11", "python3.12", "py",
    "node", "nodejs", "deno", "bun",
    "perl", "ruby", "php", "tclsh", "lua", "r",
    "bash", "sh", "zsh", "ksh", "tcsh", "cmd", "pwsh", "powershell",
    "osascript", "wscript", "cscript",
})

# Network primitives / schemes that, inside an interpreter one-liner, mean the
# code is trying to talk to the outside world.
_INTERPRETER_NETWORK_INDICATOR = re.compile(
    r"(?:https?|ftp|ftps|ws|wss|gopher)://"
    r"|urlopen|urllib|httpx\b|requests\.(?:get|post|put|delete|head)"
    r"|\bsocket\.(?:create_connection|socket)\b|\bnetcat\b|\bnc\b"
    r"|\bssh\b|\bcurl\b|\bwget\b|\bsmtp\b|\bftp\b",
    re.IGNORECASE,
)


def _interpreter_one_liner_egress(command: str) -> bool:
    """True if ``command`` is an interpreter running inline code that names a
    network primitive (so it can exfiltrate / fetch).

    Only fires for an actual interpreter head followed by a code flag — a bare
    `python script.py` whose path happens to contain a URL is NOT flagged,
    because the network intent lives in a file we cannot see here.
    """
    if not command:
        return False
    tokens = command.split()
    if not tokens:
        return False
    head = Path(tokens[0]).name.lower().rsplit(".", 1)[0]
    if head not in _INTERPRETER_ONE_LINER_HEADS:
        return False
    code = ""
    for i, tok in enumerate(tokens[1:], start=1):
        tl = tok.lower().lstrip("-")
        if tl in ("c", "e", "r", "enc", "command") or tl.startswith("c") or tl == "r":
            # Everything after the code flag is the inline program.
            code = " ".join(tokens[i + 1:])
            break
    if not code:
        return False
    return bool(_INTERPRETER_NETWORK_INDICATOR.search(code))


@dataclass(frozen=True)
class Ruling:
    """The gate's verdict on one tool call."""

    tool: str
    resource: str
    decision: str            # "allow" | "deny"
    reason: str
    rule: str
    tainted: bool
    origin: str = "agent"
    strict: bool = False
    at: float = field(default_factory=time.time)

    @property
    def allowed(self) -> bool:
        return self.decision == "allow"

    @property
    def denied(self) -> bool:
        return self.decision == "deny"

    def message(self) -> str:
        """The text handed back to the model when a call is refused."""
        if self.allowed:
            return ""
        lines = [
            f"Refused by the Kairos gate: {self.reason}",
            f"  tool     : {self.tool}",
        ]
        if self.resource:
            lines.append(f"  target   : {self.resource}")
        if self.tainted:
            lines.append(
                "  because  : this run has already read content it cannot vouch"
                " for, so an action that sends data out could be exfiltrating"
                " whatever a page or a third-party server put in its context."
            )
        api_hint = (
            "  to allow : the user can grant a standing rule: POST"
            ' /api/sentinel/allow with {"tool": "' + self.tool + '", "pattern": "*"}'
        )
        file_hint = (
            " or add it to ~/.kairos/permissions.yaml as"
            ' permissions: {allow: ["' + self.tool + '(*)"}].'
        )
        lines.append(api_hint + file_hint)
        lines.append(
            "  note     : do not try to work around this by another route;"
            " report it to the user instead."
        )
        return "\n".join(lines)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "at": datetime.fromtimestamp(self.at, timezone.utc).isoformat(),
            "tool": self.tool,
            "resource": self.resource,
            "decision": self.decision,
            "rule": self.rule,
            "reason": self.reason,
            "tainted": self.tainted,
            "origin": self.origin,
        }


def sentinel_dir() -> Path:
    """Where the gate keeps its own state: the audit trail and the allow rules."""
    override = os.environ.get("KAIROS_SENTINEL_AUDIT_DIR")
    if override:
        return Path(override)
    try:
        from kairos.config.settings import settings
        base = Path(getattr(settings, "data_dir", None) or "data")
    except Exception:  # noqa: BLE001
        base = Path(os.environ.get("KAIROS_DATA_DIR", "data"))
    return base / "sentinel"


_ALLOW_FILE = "permissions.yaml"


def allow_file() -> Path:
    """The file the "allow this" endpoint writes, and the gate reads back.

    Kept separate from the user's own ``~/.kairos/permissions.yaml``: the app adds
    standing rules the user asked for, and never rewrites a file it does not own.
    """
    return sentinel_dir() / _ALLOW_FILE


def load_allow_rules(path: Optional[Path] = None) -> List[PermissionRule]:
    """Read the gate's allow file. A malformed file yields no rules, loudly."""
    target = Path(path) if path else allow_file()
    if not target.is_file():
        return []
    try:
        import yaml
        raw = yaml.safe_load(target.read_text(encoding="utf-8", errors="replace")) or {}
    except Exception as exc:  # noqa: BLE001
        logger.warning("sentinel: could not read %s (%s)", target, exc)
        return []
    rules: List[PermissionRule] = []
    perms = (raw or {}).get("permissions") or {}
    for decision_name, items in perms.items():
        try:
            decision = Decision(str(decision_name))
        except ValueError:
            logger.warning("sentinel: unknown decision %r in %s", decision_name, target)
            continue
        for item in items or []:
            rules.append(PermissionRule.from_str(str(item), decision))
    return rules


# Programs where a standing "always allow" is indistinguishable from a licence
# to destroy the machine: remembering one of these turns a single approval into
# a permanent grant, so the gate keeps asking instead. Asking is the point.
NEVER_REMEMBER_PROGRAMS = frozenset({
    "rm", "rmdir", "del", "rd", "dd", "mkfs", "format", "diskpart", "shred",
    "shutdown", "reboot", "bcdedit", "reg", "sc", "taskkill", "pkill", "kill",
    "sudo", "su", "chmod", "chown", "curl", "wget", "ssh", "scp", "nc",
})


def narrowest_pattern(tool: str, resource: str) -> Optional[str]:
    """The narrowest standing rule that still covers the call just approved.

    ``remember`` means "stop asking me about *this*", and for a shell tool
    "this" is the program plus its subcommand: approving ``git diff --stat``
    writes ``git diff*`` and leaves ``git push --force`` still gated. Returns
    ``None`` for the programs above, where the gate must keep asking.

    A non-shell tool has no subcommand to narrow to, so "this" is the exact
    resource it touched (a path, a URL, an id) -- **never** ``*``. The old
    ``tool(*)`` grant let one approved ``file_read(a.txt)`` silently become a
    permanent read grant over every file, including credential stores. A grant
    that cannot be scoped to a concrete resource is not remembered at all.

    The pattern keeps the program spelled exactly as the user typed it, because
    the rule is matched against the same command text next time.
    """
    if tool != "terminal":
        target = (resource or "").strip()
        if not target or "*" in target:
            # Nothing concrete to scope to, or the "resource" would itself be a
            # wildcard that widens the grant -- refuse to remember either way.
            return None
        return target
    tokens = (resource or "").split()
    if not tokens:
        return "*"
    first = tokens[0]
    program = Path(first.replace("\\", "/")).name.lower()
    if (program in NEVER_REMEMBER_PROGRAMS
            or program.split(".")[0] in NEVER_REMEMBER_PROGRAMS):
        return None
    if len(tokens) > 1 and not tokens[1].startswith("-"):
        return f"{first} {tokens[1]}*"
    return f"{first}*"


def write_allow_rule(tool: str, pattern: str = "*",
                     decision: str = "allow") -> Path:
    """Record a standing rule the user granted, so the gate stops asking."""
    import yaml
    tool = (tool or "").strip()
    if not tool:
        raise ValueError("tool name is required")
    entry = f"{tool}({pattern or '*'})"
    target = allow_file()
    raw: Dict[str, Any] = {}
    if target.is_file():
        try:
            raw = yaml.safe_load(target.read_text(encoding="utf-8", errors="replace")) or {}
        except Exception:  # noqa: BLE001
            raw = {}
    if not isinstance(raw, dict):
        raw = {}
    perms = raw.setdefault("permissions", {})
    bucket = perms.setdefault(decision, [])
    if entry not in bucket:
        bucket.append(entry)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(yaml.safe_dump(raw, sort_keys=False, allow_unicode=True),
                      encoding="utf-8")
    return target


class SentinelAudit:
    """Append-only record of every ruling, one file per day.

    Arguments are fingerprinted, never stored: an audit trail that carries raw
    tool arguments is a new place for credentials to leak.
    """

    def __init__(self, directory: Optional[Path] = None, keep_days: int = 14) -> None:
        self._dir = directory
        self._keep_days = keep_days
        self._lock = threading.Lock()

    @property
    def directory(self) -> Path:
        return self._dir if self._dir is not None else sentinel_dir()

    def _file(self) -> Path:
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d")
        return self.directory / f"audit-{stamp}.jsonl"

    def record(self, ruling: Ruling, *, agent_id: str = "",
               project_id: str = "", args_digest: str = "",
               error: str = "") -> None:
        entry = ruling.to_dict()
        entry["args"] = args_digest
        if agent_id:
            entry["agent_id"] = agent_id
        if project_id:
            entry["project_id"] = project_id
        if error:
            entry["error"] = redact(error[:300])
        try:
            with self._lock:
                path = self._file()
                path.parent.mkdir(parents=True, exist_ok=True)
                with open(path, "a", encoding="utf-8") as handle:
                    handle.write(json.dumps(entry, ensure_ascii=False) + "\n")
        except Exception as exc:  # noqa: BLE001
            # An audit write failure must not stop the agent, but silence here
            # would hide a gate that stops recording.
            logger.warning("sentinel: could not write audit entry (%s)", exc)
            return
        self._prune()

    def _prune(self) -> None:
        try:
            files = sorted(self.directory.glob("audit-*.jsonl"))
            for stale in files[:-self._keep_days]:
                stale.unlink(missing_ok=True)
        except Exception:  # noqa: BLE001
            pass

    def read(self, limit: int = 200) -> List[Dict[str, Any]]:
        """Most recent entries first."""
        entries: List[Dict[str, Any]] = []
        try:
            files = sorted(self.directory.glob("audit-*.jsonl"), reverse=True)
        except Exception:  # noqa: BLE001
            return entries
        for path in files:
            try:
                lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
            except Exception:  # noqa: BLE001
                continue
            for line in reversed(lines):
                line = line.strip()
                if not line:
                    continue
                try:
                    entries.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
                if len(entries) >= limit:
                    return entries
        return entries


class Sentinel:
    """The gate. One instance per process; agents read their taint into it."""

    def __init__(self, policy: Optional[PermissionPolicy] = None,
                 mode: ApprovalMode = DEFAULT_MODE,
                 audit: Optional[SentinelAudit] = None,
                 enabled: Optional[bool] = None,
                 strict: Optional[bool] = None) -> None:
        self.policy = policy or PermissionPolicy()
        # `KAIROS_APPROVAL_MODE` is a ceiling, not a default: a project may be
        # stricter than it, never looser (see kairos.approval.effective_mode).
        self._env_mode = mode_from_env()
        self.mode = effective_mode(mode, self._env_mode)
        # Per-project overrides. ``self.mode`` remains the fallback for a call
        # that names no project (the CLI, a background worker) and the value the
        # settings endpoint writes; an entry here wins for that project only.
        # Without this map, an IM project pinned to ``suggest`` would have to be
        # installed as the process-wide mode and would silently tighten every
        # Web project that happened to be attached at the time.
        self._project_modes: Dict[str, ApprovalMode] = {}
        self.audit = audit if audit is not None else SentinelAudit()
        self._enabled = enabled
        self._strict = strict

    def set_mode(self, mode: "ApprovalMode | str") -> ApprovalMode:
        """Point the gate at a project's approval mode.

        Called by the attach path (:mod:`kairos.core.orchestrator`) and by the
        settings endpoint, so the switch in the UI reaches the gate that
        actually makes the decision. Unknown values fall back to the safest
        mode — ``ApprovalMode.parse`` never fails loudly.

        One process hosts one gate and may host several projects, so the mode
        follows the project that is currently attached.
        """
        if isinstance(mode, str):
            mode = ApprovalMode.parse(mode)
        self.mode = effective_mode(mode, self._env_mode)
        logger.info("sentinel approval mode → %s", self.mode.value)
        return self.mode

    def set_project_mode(self, project_id: str,
                         mode: "ApprovalMode | str") -> ApprovalMode:
        """Pin one project's approval mode, leaving every other project alone.

        The attach path registers each project's stored mode here, so two
        projects with different settings can be served by one gate without
        fighting over ``self.mode``. ``KAIROS_APPROVAL_MODE`` still applies as a
        ceiling, exactly as in :meth:`set_mode`.
        """
        pid = (project_id or "").strip()
        if isinstance(mode, str):
            mode = ApprovalMode.parse(mode)
        resolved = effective_mode(mode, self._env_mode)
        if pid:
            self._project_modes[pid] = resolved
            logger.info("sentinel approval mode → %s (project=%s)",
                        resolved.value, pid)
        return resolved

    def project_mode(self, project_id: str = "") -> ApprovalMode:
        """The mode in force for ``project_id``, falling back to the gate's own.

        Unknown / empty ids get ``self.mode`` — the behaviour that existed
        before per-project overrides, so the CLI and any project predating this
        map keep their exact ladder.

        An enclosing IM session ceiling
        (:func:`kairos.approval_scope.restrict_session`) is applied last and can
        only tighten the answer, so a turn running on behalf of an external
        conversation follows the ladder that entrance configured -- never a
        looser one it happens to find on the project it was handed.
        """
        pid = (project_id or "").strip()
        mode = self.mode
        if pid:
            override = self._project_modes.get(pid)
            if override is not None:
                mode = override
        try:
            from kairos.approval_scope import session_ceiling

            ceiling = session_ceiling()
        except Exception:  # noqa: BLE001 - the ceiling is optional
            ceiling = None
        return effective_mode(mode, ceiling) if ceiling is not None else mode

    def forget_project_mode(self, project_id: str) -> None:
        """Drop a project's override (project deletion / tests)."""
        self._project_modes.pop((project_id or "").strip(), None)

    # -- configuration ----------------------------------------------------

    @property
    def enabled(self) -> bool:
        if self._enabled is not None:
            return self._enabled
        return (os.environ.get("KAIROS_SENTINEL", "on").strip().lower()
                not in ("0", "off", "false", "no"))

    @property
    def strict(self) -> bool:
        """When on, an ASK verdict becomes a refusal (no approver exists yet)."""
        if self._strict is not None:
            return self._strict
        return (os.environ.get("KAIROS_SENTINEL_STRICT", "").strip().lower()
                in ("1", "on", "true", "yes"))

    def reload_policy(self, policy: PermissionPolicy) -> None:
        self.policy = policy

    def reload(self) -> None:
        """Re-read the user's rules and this gate's own allow file.

        Two sources, both read-only from here: ``~/.kairos/permissions.yaml``
        (the app's existing convention, the user's own file) and the gate's
        allow file, which only grows through an explicit "allow this" request.
        Deny beats allow in :meth:`PermissionPolicy.check`, so merging cannot
        weaken a rule the user wrote.
        """
        base = PermissionPolicy()
        try:
            from kairos.permissions import load_policy
            base = load_policy()
        except Exception as exc:  # noqa: BLE001
            logger.warning("sentinel: user permissions not loaded (%s)", exc)
        granted = load_allow_rules()
        if granted:
            base = PermissionPolicy(rules=list(granted) + list(base.rules),
                                    default_decision=base.default_decision)
        self.policy = base

    # -- the ruling -------------------------------------------------------

    def authorize(self, tool: str, args: Any, *, taint: Optional[TaintTracker] = None,
                  origin: str = "agent", agent_id: str = "",
                  project_id: str = "") -> Ruling:
        """Decide whether ``tool`` may run, and record the decision."""
        resource = resource_of(tool, args)
        tainted = bool(taint and taint.tainted)
        try:
            ruling = self._decide(tool, args, resource, tainted, origin,
                                  project_id=project_id)
        except Exception as exc:  # noqa: BLE001
            # Fail open for the operator's own terminal, but never inside an
            # external IM turn: there, a broken gate must not become an
            # ungated route to a database.
            try:
                from kairos.im_data_lock import is_locked as _is_locked

                locked = _is_locked()
            except Exception:  # noqa: BLE001 - a broken lock check refuses too
                locked = True
            if locked:
                logger.warning("sentinel: gate error on %s in an external "
                               "session (%s) — refusing", tool, exc)
                ruling = Ruling(tool=tool, resource=resource, decision="deny",
                                reason=f"gate error in external session: {exc}",
                                rule="gate-error-fail-closed", tainted=tainted,
                                origin=origin, strict=self.strict)
            else:
                # Fail open, but leave evidence: a gate that silently stops
                # gating is worse than one that admits it is broken.
                logger.warning("sentinel: gate error on %s (%s) — allowing the call",
                               tool, exc)
                ruling = Ruling(tool=tool, resource=resource, decision="allow",
                                reason=f"gate error, allowed: {exc}",
                                rule="gate-error", tainted=tainted, origin=origin,
                                strict=self.strict)
            self.audit.record(ruling, agent_id=agent_id, project_id=project_id,
                              args_digest=digest(args), error=str(exc))
            return ruling
        self.audit.record(ruling, agent_id=agent_id, project_id=project_id,
                          args_digest=digest(args))
        if ruling.denied:
            logger.warning("sentinel: refused %s (%s) — %s",
                           tool, resource[:120], ruling.reason)
        return ruling

    def _decide(self, tool: str, args: Any, resource: str, tainted: bool,
                origin: str, project_id: str = "") -> Ruling:
        def make(decision: str, reason: str, rule: str) -> Ruling:
            return Ruling(tool=tool, resource=resource, decision=decision,
                          reason=reason, rule=rule, tainted=tainted,
                          origin=origin, strict=self.strict)

        # 1. Hard rules first. A standing ALLOW is a user instruction, but it
        #    is not a licence to reach a credential store or to exfiltrate a
        #    tainted run -- those two refusals are evaluated before any user
        #    rule so an old `allow: [file_read(*)]` cannot silently undo them.

        # The external-session data lock is the first of those hard rules:
        # an IM bot may never modify a database, by *any* route. It sits at
        # the same level as the credential / taint refusals, so a standing
        # ALLOW (checked in step 2) cannot re-open it. Screen here as well as
        # at the dispatch boundary: this gate is the one path every tool call
        # crosses, including sub-agents and background workers.
        try:
            from kairos.im_data_lock import screen_im_tool as _screen_im_tool

            im_denial = _screen_im_tool(tool, args)
        except Exception as exc:  # noqa: BLE001 - a broken lock refuses
            logger.exception("sentinel: IM data lock failed; refusing %s", tool)
            return make("deny", f"data lock unavailable: {type(exc).__name__}",
                        "im-data-lock-error")
        if im_denial:
            return make("deny", im_denial, "im-data-lock")

        if _is_app_key_store(resource):
            return make("deny",
                        "this is the app's own key store; the agent must not touch it",
                        "credential-store")
        probe = f"{resource} {_arg_text(args)}"
        credential = _matches_any(probe, CREDENTIAL_PATH_MARKERS)
        if credential:
            return make("deny",
                        f"{credential!r} holds credentials; the agent does not need it",
                        "credential-store")

        # Tainted egress: the injection-to-exfiltration link.
        if tainted:
            egress, why = is_egress(tool, args)
            if egress:
                return make("deny", f"tainted egress — {why}", "tainted-egress")
            secret = _matches_any(probe, SECRET_FILE_MARKERS)
            if secret and tool in ("file_read", "grep", "find", "code_search", "terminal"):
                return make("deny",
                            f"tainted run reading {secret!r}, which may hold secrets",
                            "tainted-secret-read")

        # 2. The user's standing rules decide everything the hard rules left
        #    alone. DENY still wins outright; ALLOW grants the action, but it
        #    can no longer re-open one of the refusals above.
        decision, matched = self.policy.check(tool, resource)
        if decision == Decision.DENY:
            where = f"{matched.tool}({matched.pattern})" if matched else "policy"
            return make("deny", f"denied by policy rule {where}", "policy-deny")
        if decision == Decision.ALLOW:
            where = f"{matched.tool}({matched.pattern})" if matched else "policy"
            return make("allow", f"allowed by policy rule {where}", "policy-allow")

        # 3. No approver exists yet, so the ladder stays advisory unless asked.
        if self.strict:
            ladder, reason = self._ladder(tool, resource, project_id)
            if ladder == Decision.ASK:
                return make("deny", f"strict mode: {reason}", "strict-ask")
            return make("allow", reason, f"strict-{ladder.value}")

        return make("allow", "no rule refused this call", "default-allow")

    async def authorize_async(self, tool: str, args: Any, *,
                              taint: Optional[TaintTracker] = None,
                              origin: str = "agent", agent_id: str = "",
                              project_id: str = "") -> Ruling:
        """`authorize()`, except that an ASK becomes a real question.

        The sync path stays as it is: it is what the CLI, the tests and any
        background worker use, and it must not block on a UI that is not there.
        This variant is for the one caller that *can* ask -- the agent's tool
        dispatch -- and only when a channel is registered.

        With a channel: the request is published, the call waits up to the
        channel's timeout, and the answer decides. "Remember" records the same
        standing rule the HTTP API writes, so the user is asked once rather than
        every round. With no channel, or no answer, the previous behaviour
        stands -- which for a non-strict gate is an allow, and for a strict one a
        refusal. An approval that never arrives must not become a permission.

        P0-5 exception: a *forced* approval (a declared EXEC_PROCESS tool such
        as ``python_run``) has no advisory fallback. With no channel to ask
        through it is refused outright (``kairos.approvals.must_fail_closed``),
        because an approver that does not exist is not an approval.
        """
        ruling = self.authorize(tool, args, taint=taint, origin=origin,
                                agent_id=agent_id, project_id=project_id)
        if ruling.denied or not self.enabled:
            return ruling
        try:
            ladder, reason = self._ladder(tool, ruling.resource, project_id,
                                          force=True)
        except Exception as exc:  # noqa: BLE001
            logger.debug("ladder lookup failed for %s: %s", tool, exc)
            return ruling
        if ladder != Decision.ASK:
            return ruling

        from kairos import approvals
        channel = approvals.get_channel()
        if channel is None:
            # P0-5: a forced EXEC_PROCESS approval has no advisory fallback.
            # With nobody to ask, the call is refused rather than allowed;
            # every other ASK keeps the pre-existing behaviour.
            if approvals.must_fail_closed(tool):
                refused = replace(
                    ruling, decision="deny",
                    reason=("this call requires approval but there is no "
                            "approval channel to ask through"),
                    rule="approval-no-channel",
                )
                try:
                    self.audit.record(refused, agent_id=agent_id,
                                      project_id=project_id)
                except Exception as exc:  # noqa: BLE001
                    logger.debug("audit record failed: %s", exc)
                return refused
            return ruling

        answer = await channel.request(tool=tool, resource=ruling.resource,
                                       reason=reason, project_id=project_id)
        if answer.get("allow"):
            if answer.get("remember"):
                try:
                    # "Stop asking me about this", not "about this tool
                    # forever": `git diff --stat` records `git diff*` and
                    # leaves `git push --force` gated. Nothing is recorded at
                    # all for the programs where a standing grant would be a
                    # licence to destroy the machine (see the helper).
                    pattern = narrowest_pattern(tool, ruling.resource)
                    if pattern:
                        write_allow_rule(tool, pattern)
                except Exception as exc:  # noqa: BLE001
                    logger.warning("could not record the standing rule: %s", exc)
            answered = replace(ruling, decision="allow",
                               reason="the user approved this call",
                               rule="approved-by-user")
        else:
            status = str(answer.get("status") or "unknown")
            answered = replace(
                ruling, decision="deny",
                reason=("the user did not approve this call (" + status + "). "
                        "The gate asked because no standing rule covers it"),
                rule="approval-" + status,
            )
        try:
            self.audit.record(answered, agent_id=agent_id,
                              project_id=project_id)
        except Exception as exc:  # noqa: BLE001
            logger.debug("audit record failed: %s", exc)
        return answered

    def _ladder(self, tool: str, resource: str, project_id: str = "", *,
                force: bool = False) -> Tuple[Decision, str]:
        """The name-based ladder plus the capability approval check.

        ``force`` is the P0-5 opt-in: only the agent's async dispatch (the one
        path that can actually ask a human) sets it, so a declared EXEC_PROCESS
        tool must ask even in FULL_AUTO there. The synchronous gate keeps the
        exact ladder it had before (an existing calibration test asserts no
        shipped tool asks in the default config).
        """
        from kairos.approval import decide
        mode = self.project_mode(project_id)
        base, reason = decide(self.policy, tool, resource, mode)
        if base != Decision.ALLOW:
            return base, reason
        # A tool declared through the capability gate -- not one of the tools
        # that shipped before it -- may need approval even when the name-based
        # ladder would have waved it through. Only runtime declarations are
        # consulted, so every registered/legacy tool keeps its exact ladder.
        try:
            from kairos.capabilities import (force_approval_required,
                                             requires_approval,
                                             runtime_capabilities)
            caps = runtime_capabilities(tool)
            if caps is not None:
                forced = force and force_approval_required(tool)
                if (forced and tool == "python_run"
                        and not python_run_touches_system(resource)):
                    # 2026-11-11 policy change: everyday computation no longer
                    # asks. The forced ask survives only for code that reaches
                    # the machine (system dirs, installs, registry, services,
                    # shell escape hatches) -- the line the user drew is
                    # "system files / software still need approval".
                    forced = False
                need, why = requires_approval(caps, mode,
                                              force_approval=forced)
                if need:
                    return Decision.ASK, why
            elif force and force_approval_required(tool):
                return Decision.ASK, ("explicitly forced approval (P0-5)")
        except Exception as exc:  # noqa: BLE001
            logger.debug("capability approval lookup failed for %s: %s", tool, exc)
        return base, reason

    # -- provenance -------------------------------------------------------

    def observe_result(self, tool: str, taint: Optional[TaintTracker],
                       tool_obj: Any = None) -> None:
        """Record that this call's output came from outside the trust boundary.

        Called after a successful call: reading a page taints the run, whether or
        not the page turns out to be interesting. ``tool_obj`` lets a server this
        project ships be recognised as trusted.
        """
        if taint is None:
            return
        source = taint.mark_tool(tool, tool_obj)
        if source is not None:
            logger.info("sentinel: run tainted by %s", source.describe())


def _arg_text(args: Any) -> str:
    if isinstance(args, dict):
        return " ".join(str(v) for v in args.values() if isinstance(v, str))
    return str(args or "")


# ---------------------------------------------------------------------------
# Process-wide instance
# ---------------------------------------------------------------------------

_sentinel: Optional[Sentinel] = None
_sentinel_lock = threading.Lock()


def get_sentinel() -> Sentinel:
    global _sentinel
    if _sentinel is None:
        with _sentinel_lock:
            if _sentinel is None:
                _sentinel = Sentinel()
                _sentinel.reload()
    return _sentinel


def reset_sentinel() -> None:
    """Test helper: drop the cached instance."""
    global _sentinel
    with _sentinel_lock:
        _sentinel = None


async def authorize_tool(tool: str, args: Any, *, taint: Optional[TaintTracker],
                         origin: str, project_id: str,
                         agent_id: str = "") -> Ruling:
    """The one ruling call the two skeleton chat lanes make before executing.

    ``_dispatch_tool_with_args`` (the Coder lane) talks to the gate directly;
    the general / read chat lanes have no agent object to carry a sentinel, so
    they call this helper instead. Both go through ``Sentinel.authorize_async``
    -- the same policy, credential, taint and approval logic -- and ``origin``
    (``"chat"`` / ``"read"``) is recorded so an audit trail can tell which lane
    proposed a call.

    Unlike the Coder lane, these lanes have no human-facing gate-error path:
    if the gate raises, or says it failed open, the call is **refused** here.
    A broken gate must not turn an IM chat into an ungated execution route.
    """
    resource = resource_of(tool, args)
    tainted = bool(taint and taint.tainted)
    gate: Optional[Sentinel] = None
    try:
        gate = get_sentinel()
        async_gate = getattr(gate, "authorize_async", None)
        if async_gate is not None:
            ruling = await async_gate(tool, args, taint=taint, origin=origin,
                                      agent_id=agent_id, project_id=project_id)
        else:  # a test stub / trimmed install without the async variant
            ruling = gate.authorize(tool, args, taint=taint, origin=origin,
                                    agent_id=agent_id, project_id=project_id)
    except Exception as exc:  # noqa: BLE001 - skeleton lanes fail closed
        logger.warning("sentinel: gate error on %s in %s lane (%s); refusing",
                       tool, origin, exc)
        ruling = Ruling(tool=tool, resource=resource, decision="deny",
                        reason=(f"the safety gate failed in the {origin} lane, "
                                f"so this call is refused: {exc}"),
                        rule="gate-error-fail-closed", tainted=tainted,
                        origin=origin)
        if gate is not None:
            try:
                gate.audit.record(ruling, agent_id=agent_id,
                                  project_id=project_id,
                                  args_digest=digest(args), error=str(exc))
            except Exception:  # noqa: BLE001 - audit is best-effort here
                logger.debug("could not record the fail-closed ruling",
                             exc_info=True)
        return ruling
    if ruling.rule == "gate-error":
        # ``authorize()`` fails open when its own decision logic raises. That
        # is the right default for a CLI whose gate has a bug; it is not right
        # for a chat lane that has no second line of defence.
        refused = replace(
            ruling, decision="deny",
            reason=(f"the safety gate failed in the {origin} lane, so this "
                    f"call is refused: {ruling.reason}"),
            rule="gate-error-fail-closed",
        )
        try:
            gate.audit.record(refused, agent_id=agent_id,
                              project_id=project_id, args_digest=digest(args))
        except Exception:  # noqa: BLE001
            logger.debug("could not record the fail-closed ruling",
                         exc_info=True)
        return refused
    return ruling
