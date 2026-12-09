"""MCP (Model Context Protocol) client.

Reference: https://modelcontextprotocol.io — 2025-11-25 spec
(2026-07-28 stateless revision is wire-compatible with this client).

MCP is the de-facto standard for connecting AI agents to external
data sources (databases, GitHub, Linear, Figma, custom tools). Both
the cloud task and the agentic CLI ship first-class MCP clients; without MCP,
Kairos is locked out of the entire ecosystem.

This module implements the **client** side only. A server is a
subprocess that speaks JSON-RPC 2.0 over its stdin/stdout. The
client:

  1. Spawns the server with `command` + `args` + `env`.
  2. Sends `initialize` → waits for `InitializeResult`.
  3. Sends `notifications/initialized` (per spec).
  4. Sends `tools/list` → returns the server's tool catalog.
  5. Wraps each tool as a `BaseTool` so existing `KairosAgent`
     can call it via the standard tool-calling loop (no protocol
     changes needed in `KairosAgent`).
  6. For each `tools/call` invocation, sends the request and waits
     for the result (which can be a normal payload or a `CallToolResult`
     with `isError=true`).

Wire format: newline-delimited JSON. One JSON object per line on each
direction. Notifications (no id) are also one-line JSON. This is the
"stdio" transport from the spec.

Configuration is read from YAML:

    mcp_servers:
      github:
        command: npx
        args: ["-y", "@modelcontextprotocol/server-github"]
        env:
          GITHUB_TOKEN: ${GITHUB_TOKEN}
      postgres:
        command: uvx
        args: ["mcp-server-postgres"]
        env:
          DATABASE_URL: postgres://...

Servers can be at:
  - <project.work_dir>/.kairos/mcp.yaml  (project scope)
  - ~/.kairos/mcp.yaml                   (user scope)
Both are loaded and merged; project wins on name collision.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import shutil
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import yaml

from kairos.platform_flags import hidden_kwargs
from kairos.tools.base import BaseTool, ToolResult

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Command allowlist (supply-chain hardening)
# ---------------------------------------------------------------------------
# A marketplace entry used to write *any* ``command`` / ``args`` into mcp.yaml,
# and create_subprocess_exec ran them verbatim. Only the launchers these servers
# actually use are accepted, and an interpreter must never be turned into an
# inline code runner (python -c, node -e, powershell -EncodedCommand, cmd /c...).

ALLOWED_MCP_COMMANDS = frozenset({
    "npx", "uvx", "python", "python3", "node", "kairos",
})

# Matched after stripping leading '-'/'/' and lower-casing, so -c, /c,
# -EncodedCommand, --eval and friends all land here.
_INLINE_EXEC_FLAGS = frozenset({
    "c", "e", "eval", "exec", "command", "commandline",
    "encodedcommand", "encodedarguments", "k",
})

_SHELL_METACHARS = re.compile(r"[;&|`$<>\n\r]")


def validate_server_command(
    command: Any,
    args: Any,
    *,
    check_head: bool = True,
    allow_own_runtime_script: bool = False,
) -> Optional[str]:
    """Return ``None`` when the argv is acceptable, else a refusal reason.

    ``check_head`` is the full allowlist, used *before a remote entry is
    written* to mcp.yaml -- that is where untrusted input enters, so this is
    where a ``bash -c ...`` / ``curl ... | sh`` payload has to be stopped.

    ``check_head=False`` is the legacy mode used by callers that construct a
    client directly (tests, in-process trusted code); it still refuses inline
    execution and shell metacharacters. The production spawn path
    (:func:`client_for`, used by every registry) now calls with
    ``check_head=True``: a command on disk must still be on the allowlist at
    spawn time, so editing mcp.yaml cannot turn a shell/downloader into a
    "server". A config that genuinely needs a custom head can opt out with
    ``allow_unlisted_command: true`` (documented on ``McpServerConfig``).

    ``allow_own_runtime_script`` is the narrow escape for *our own* executable:
    a bundled server may launch ``python <script>`` (the script is first-party
    code), while a foreign interpreter still needs ``-m <module>``.
    """
    if not isinstance(command, str) or not command.strip():
        return "empty or non-string command"
    cmd = command.strip()
    argv = list(args or [])
    if not all(isinstance(a, str) for a in argv):
        return "non-string argument"

    # Our own interpreter (source checkout) / packaged executable (frozen
    # build) is the one absolute path we trust; anything else absolute is an
    # arbitrary binary and is refused when the head check is on.
    trusted_runtime = (
        os.path.isabs(cmd)
        and os.path.normcase(os.path.abspath(cmd))
        == os.path.normcase(os.path.abspath(sys.executable))
    )
    head = os.path.basename(cmd).lower()
    if check_head:
        if trusted_runtime:
            head = "python"
        if head not in ALLOWED_MCP_COMMANDS:
            return f"command {head!r} is not in the MCP command allowlist"

    for a in argv:
        token = a.strip().lower().lstrip("-/")
        if token in _INLINE_EXEC_FLAGS:
            return f"inline-execution argument {a!r} is not allowed"
        if _SHELL_METACHARS.search(a):
            return "argument contains shell metacharacters"

    if check_head and head in ("python", "python3"):
        # A remote interpreter entry may only launch a module / the bundled
        # entry point. A bare script path is not allowed from untrusted input;
        # inline code is already refused by the loop above. Our own runtime
        # launching a first-party script is the documented bundled escape.
        own_script = allow_own_runtime_script and trusted_runtime
        if not own_script and (not argv or argv[0] not in ("-m", "--mcp-serve")):
            return "python interpreters may only be used with '-m <module>'"
    return None


# ---------------------------------------------------------------------------
# The child's environment
# ---------------------------------------------------------------------------

# Variables a child process legitimately needs to run at all. Everything else
# stays behind, above all provider API keys: an MCP server is third-party code,
# and a server that can read the host environment can read every credential the
# user ever exported. Muse keeps credentials out of the agent's reach by
# surrogate tokens; the local equivalent, when the child is a subprocess on the
# user's own machine, is simply not to hand them over.
INHERITED_ENV_KEYS = (
    "PATH", "PATHEXT", "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "COMSPEC",
    "TEMP", "TMP", "TMPDIR", "HOME", "HOMEDRIVE", "HOMEPATH", "USERPROFILE",
    "USERNAME", "LANG", "LC_ALL", "LC_CTYPE", "TZ", "SSL_CERT_FILE",
    "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE", "NODE_EXTRA_CA_CERTS",
    "PYTHONIOENCODING", "PYTHONUTF8", "PYTHONUNBUFFERED", "UV_CACHE_DIR",
)

# A name that suggests a credential is withheld even if it somehow reached the
# allowlist. It does not apply to values the server's own configuration
# declares: naming a token in mcp.yaml is an explicit decision by the user.
SECRETISH_NAME = re.compile(
    r"(KEY|TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL|AUTH|COOKIE|SESSION)", re.I
)


def child_env(config_env: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    """The environment for an MCP subprocess.

    Declared values pass through untouched -- a user who wrote
    ``GITHUB_TOKEN: ${GITHUB_TOKEN}`` in a server definition meant it. Only the
    *inherited* host environment is filtered, so a server keeps working when it
    is configured and stops receiving everything the user's shell happened to
    export.

    ``KAIROS_MCP_INHERIT_ENV=1`` restores the old pass-everything behaviour for
    anyone whose server genuinely needs it.
    """
    if os.environ.get("KAIROS_MCP_INHERIT_ENV", "").strip().lower() in ("1", "on", "true", "yes"):
        env = dict(os.environ)
    else:
        env = {}
        withheld = []
        for name in INHERITED_ENV_KEYS:
            value = os.environ.get(name)
            if value is not None and not SECRETISH_NAME.search(name):
                env[name] = value
        for name in os.environ:
            if SECRETISH_NAME.search(name) and name not in (config_env or {}):
                withheld.append(name)
        if withheld:
            logger.debug("mcp: withholding %d credential-shaped host variables from"
                         " child processes: %s", len(withheld), ", ".join(sorted(withheld)))
    env.update(config_env or {})
    return env


MCP_PROTOCOL_VERSION = "2025-11-25"
DEFAULT_REQUEST_TIMEOUT_S = 60.0


# ---------------------------------------------------------------------------
# Config loading
# ---------------------------------------------------------------------------


@dataclass
class McpServerConfig:
    """One MCP server definition, ready to spawn or connect to."""
    name: str
    command: str = ""
    args: List[str] = field(default_factory=list)
    env: Dict[str, str] = field(default_factory=dict)
    enabled: bool = True
    # R38.12: "stdio" (spawn `command`) or a remote transport — "http"
    # (Streamable HTTP) / "sse" — which needs `url` and optionally `headers`.
    transport: str = "stdio"
    url: str = ""
    headers: Dict[str, str] = field(default_factory=dict)
    #: Where this entry came from: ``bundled-plugin`` / ``user`` / ``project``.
    #: The capability view reports it so "why is this server here?" is answerable.
    source: str = "config"
    #: Escape hatch for a deliberately custom stdio head (a compiled helper,
    #: an in-house launcher). Default False: the production spawn path
    #: re-checks ``command`` against ``ALLOWED_MCP_COMMANDS`` right before the
    #: child is created, so a stray ``bash`` / ``curl`` entry in mcp.yaml
    #: cannot become an execution primitive. Set only for a server you trust.
    allow_unlisted_command: bool = False
    # Optional connection hints. Defaults below match the spec.
    protocol_version: str = MCP_PROTOCOL_VERSION

    def expanded_headers(self) -> Dict[str, str]:
        """``headers`` with ``${VAR}`` references filled in, like ``env``."""
        out: Dict[str, str] = {}
        for k, v in (self.headers or {}).items():
            out[k] = os.path.expandvars(v) if isinstance(v, str) and "$" in v else v
        return out

    def expanded_env(self) -> Dict[str, str]:
        """Return a copy of env with ${VAR} references substituted from
        the host environment. Missing references stay literal so the
        server can complain about its own configuration.

        We use ``os.path.expandvars`` (POSIX-style $VAR and ${VAR})
        rather than ``str.format`` because env values legitimately
        contain things like passwords and ``str.format`` would
        misinterpret any ``{...}`` they happen to contain.
        """
        out: Dict[str, str] = {}
        for k, v in self.env.items():
            if isinstance(v, str) and ("$" in v):
                out[k] = os.path.expandvars(v)
            else:
                out[k] = v
        return out


def _deep_merge(base: Dict[str, Any], override: Dict[str, Any]) -> Dict[str, Any]:
    out = dict(base)
    for k, v in override.items():
        if k in out and isinstance(out[k], dict) and isinstance(v, dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def _load_yaml_config(path: Path) -> Dict[str, Any]:
    if not path.exists() or not path.is_file():
        return {}
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8", errors="replace")) or {}
    except yaml.YAMLError as exc:
        logger.warning("mcp: bad YAML in %s: %s; skipping", path, exc)
        return {}
    if not isinstance(raw, dict):
        return {}
    return raw


def _substitute_project_dir(raw: Dict[str, Any],
                            project_dir: Optional[Path]) -> Dict[str, Any]:
    """Expand ``{project_dir}`` in an entry's path-ish fields."""
    if not project_dir:
        return raw
    try:
        root = str(Path(project_dir).resolve())
    except OSError:
        return raw
    out = dict(raw)
    for key in ("root", "url", "command"):
        if isinstance(out.get(key), str) and "{project_dir}" in out[key]:
            out[key] = out[key].replace("{project_dir}", root)
    if isinstance(out.get("args"), list):
        out["args"] = [
            a.replace("{project_dir}", root) if isinstance(a, str) else a
            for a in out["args"]
        ]
    return out


def _bundled_defaults_enabled() -> bool:
    """Whether the shipped defaults join the config at all.

    A test suite that attaches MCP servers for hundreds of projects must not
    spawn five real processes each time, so `KAIROS_NO_BUNDLED_MCP=1` turns the
    defaults off (the same fuse pattern as KAIROS_NO_CHECKPOINTS).
    """
    return not os.environ.get("KAIROS_NO_BUNDLED_MCP")


def _bundled_mcp_defaults() -> Dict[str, Dict[str, Any]]:
    """The ``mcp.yaml`` shipped by the bundled plugins.

    ``kairos-essentials`` declares the servers this install can run on its own,
    so a fresh Kairos has working filesystem/git/sqlite/time/fetch tools before
    anyone writes a config. Any user or project entry of the same name overrides
    it, field by field.
    """
    if not _bundled_defaults_enabled():
        return {}
    try:
        from kairos.plugins import PluginManager
        manager = PluginManager()
        plugins = [p for p in manager.load_all() if p.info.bundled and p.mcp_file]
        merged = PluginManager.aggregate_mcp_configs(plugins)
    except Exception as exc:  # a broken shipped plugin must not kill MCP
        logger.debug("mcp: bundled defaults unavailable: %s", exc)
        return {}
    servers = merged.get("mcp_servers") if isinstance(merged, dict) else None
    if not isinstance(servers, dict):
        return {}
    return {str(k): dict(v) for k, v in servers.items() if isinstance(v, dict)}


def _merged_servers(
    project_dir: Optional[Path] = None,
    user_dir: Optional[Path] = None,
    *,
    include_bundled: bool = True,
) -> Dict[str, Dict[str, Any]]:
    """Raw server entries from every scope; later scopes win, deep-merged.

    Precedence: bundled plugin defaults < ``~/.kairos/mcp.yaml`` <
    ``<project>/.kairos/mcp.yaml``. Each entry is tagged with ``_source`` so the
    capability view can say where a server came from.
    """
    merged_servers: Dict[str, Dict[str, Any]] = {}

    if include_bundled:
        for name, server in _bundled_mcp_defaults().items():
            entry = _substitute_project_dir(dict(server), project_dir)
            entry.setdefault("name", name)
            entry["_source"] = "bundled-plugin"
            merged_servers[name] = entry

    # Same fuse pattern as KAIROS_NO_BUNDLED_MCP, for the user's own config:
    # tests must never spawn (or npm-download) the developer's real servers,
    # and a test run that does would hang the suite's event-loop teardown.
    if user_dir and not os.environ.get("KAIROS_NO_USER_MCP"):
        user_cfg = _load_yaml_config(Path(user_dir) / "mcp.yaml")
        for name, server in (user_cfg.get("mcp_servers") or {}).items():
            if isinstance(server, dict):
                existing = merged_servers.get(name, {})
                merged_servers[name] = _deep_merge(existing, {**server, "name": name})
                merged_servers[name]["_source"] = "user"
    if project_dir:
        proj_cfg = _load_yaml_config(Path(project_dir) / ".kairos" / "mcp.yaml")
        for name, server in (proj_cfg.get("mcp_servers") or {}).items():
            if isinstance(server, dict):
                existing = merged_servers.get(name, {})
                merged_servers[name] = _deep_merge(existing, {**server, "name": name})
                merged_servers[name]["_source"] = "project"
    return merged_servers


def load_configs(
    project_dir: Optional[Path] = None,
    user_dir: Optional[Path] = None,
    *,
    include_bundled: bool = True,
) -> Dict[str, McpServerConfig]:
    """Load MCP server configs from project + user YAML, project wins.

    Lookup paths:
      1. bundled plugin defaults      (what this install already serves)
      2. <user_dir or ~/.kairos>/mcp.yaml
      3. <project_dir>/.kairos/mcp.yaml

    An entry that cannot be built is skipped with a warning — see
    :func:`audit_configs` for the same selection *with* the reasons.
    ``include_bundled=False`` asks for the user's own config alone.
    """
    user_dir = Path(user_dir) if user_dir else Path.home() / ".kairos"
    out: Dict[str, McpServerConfig] = {}
    merged = _merged_servers(project_dir, user_dir,
                             include_bundled=include_bundled)
    for name, raw in merged.items():
        config, problem = _build_config(name, raw)
        if problem:
            logger.warning("mcp: server %s: %s; skipping", name, problem)
        # ``_build_config`` returns (config, problem); a rejected entry has no
        # config, so the None check is what actually guards the insert.
        if config is None:
            continue
        out[name] = config
    return out


# ---------------------------------------------------------------------------
# Change detection: a fingerprint of the *user-editable* MCP config
# ---------------------------------------------------------------------------

#: ``(path, mtime_ns, size) -> content digest``. Keyed so a repeated call is a
#: ``stat`` away from the cached answer, while any real edit moves the stat and
#: forces the re-hash. Bounded — it only ever holds the handful of config paths.
_FINGERPRINT_CACHE: "Dict[tuple, str]" = {}


def mcp_config_paths(
    project_dir: Optional[Path] = None,
    user_dir: Optional[Path] = None,
) -> List[Path]:
    """The files a running instance expects a live edit to reach.

    :func:`load_configs` merges bundled-plugin defaults < user scope < project
    scope. The bundled defaults ship with the install and only move when the
    install does, so they are deliberately *excluded* here: this is the
    user-editable surface. The project file is listed last so the fingerprint
    reads in the same precedence order the loader applies.
    """
    user_dir = Path(user_dir) if user_dir else Path.home() / ".kairos"
    paths: List[Path] = [Path(user_dir) / "mcp.yaml"]
    if project_dir:
        paths.append(Path(project_dir) / ".kairos" / "mcp.yaml")
    return paths


def mcp_config_fingerprint(
    project_dir: Optional[Path] = None,
    user_dir: Optional[Path] = None,
) -> str:
    """A content fingerprint of every user-editable MCP config file.

    Why content and not ``mtime+size``: the question this answers is "did the
    *effective* config change", and ``mtime+size`` can say "no" to a real edit —
    a same-length value (``1`` -> ``2``), or a ``git checkout``/copy that
    restores the original timestamp — and "yes" to a bare ``touch`` that changed
    nothing. The files are a few hundred bytes, so hashing them is cheap; the
    ``(mtime_ns, size)`` keyed cache above keeps the hash off the hot path (a
    repeat call is one ``stat`` per file, and any real change moves the stat and
    forces the re-hash).

    A missing file contributes a fixed ``absent`` marker, so "does not exist"
    and "exists but empty" differ and creating the file is detected. Never
    raises: an unreadable file degrades to a marker. The result is a stable hex
    string.
    """
    h = hashlib.sha256()
    for path in mcp_config_paths(project_dir, user_dir):
        entry = f"{path}:"
        try:
            st = path.stat()
        except OSError:
            h.update((entry + "absent").encode("utf-8", "replace"))
            continue
        key = (str(path), st.st_mtime_ns, st.st_size)
        digest = _FINGERPRINT_CACHE.get(key)
        if digest is None:
            try:
                digest = hashlib.sha256(path.read_bytes()).hexdigest()
            except OSError:
                digest = "unreadable"
            if len(_FINGERPRINT_CACHE) > 64:
                _FINGERPRINT_CACHE.clear()
            _FINGERPRINT_CACHE[key] = digest
        h.update(f"{entry}{st.st_size}:{digest}".encode("utf-8", "replace"))
    return h.hexdigest()


def _build_config(
    name: str, raw: Dict[str, Any],
) -> Tuple[Optional[McpServerConfig], Optional[str]]:
    """One raw entry → a config, or the reason it was rejected.

    Split out of :func:`load_configs` so the capability view can explain a
    server the runtime skipped: a config that vanishes without a trace is how
    "I set it up and nothing happened" stays unexplained.
    """
    transport = str(raw.get("transport") or "stdio").strip().lower()
    url = str(raw.get("url") or "").strip()
    cmd = raw.get("command")
    source = str(raw.get("_source") or "config")

    # `bundled: <name>` asks for a server this install serves itself. The
    # command it expands to is the one that works here — a `-m` module from a
    # source checkout, a built-in flag from a packaged build.
    bundled_name = raw.get("bundled")
    if bundled_name:
        from kairos.mcp_local_servers import resolve_bundled
        root = raw.get("root")
        resolved = resolve_bundled(str(bundled_name),
                                   Path(root) if root else None)
        if resolved is None:
            return None, f"unknown bundled server {bundled_name!r}"
        # An explicit command/args in the entry still wins over the default.
        if raw.get("command"):
            resolved["command"] = raw["command"]
        if raw.get("args"):
            resolved["args"] = list(raw["args"])
        raw = {**resolved, "enabled": raw.get("enabled", True),
               "env": raw.get("env") or {}}
        transport = "stdio"
        cmd = raw.get("command")

    if transport in ("http", "sse"):
        # A remote server: no subprocess and no PATH lookup — just an endpoint
        # (and, usually, an auth header).
        if not url:
            return None, f"transport {transport!r} needs a url"
        return McpServerConfig(
            name=name,
            transport=transport,
            url=url,
            headers=dict(raw.get("headers") or {}),
            enabled=bool(raw.get("enabled", True)),
            source=source,
        ), None

    if transport != "stdio":
        return None, f"unknown transport {transport!r}"

    if not cmd or not isinstance(cmd, str):
        return None, "no command"

    # Only PATH-resolved commands need shutil.which(). Absolute paths are taken
    # at face value — the launcher produces a clear OSError if they are wrong.
    if not os.path.isabs(cmd) and not shutil.which(cmd):
        return None, f"command {cmd!r} not found on PATH"

    return McpServerConfig(
        name=name,
        command=cmd,
        args=list(raw.get("args") or []),
        env=dict(raw.get("env") or {}),
        enabled=bool(raw.get("enabled", True)),
        transport="stdio",
        source=source,
        allow_unlisted_command=bool(raw.get("allow_unlisted_command", False)),
    ), None


def audit_configs(
    project_dir: Optional[Path] = None,
    user_dir: Optional[Path] = None,
    *,
    include_bundled: bool = True,
) -> Dict[str, Any]:
    """Everything configured, including what ``load_configs`` drops and why.

    The same selection as :func:`load_configs`, plus a ``rejected`` map of
    server → reason. Read-only: nothing is started, nothing is written.
    """
    user_dir = Path(user_dir) if user_dir else Path.home() / ".kairos"
    servers: Dict[str, McpServerConfig] = {}
    rejected: Dict[str, str] = {}
    merged = _merged_servers(project_dir, user_dir,
                             include_bundled=include_bundled)
    for name, raw in merged.items():
        config, problem = _build_config(name, raw)
        if problem:
            rejected[name] = problem
        elif config is not None:
            servers[name] = config
    return {"servers": servers, "rejected": rejected}

# ---------------------------------------------------------------------------
# Stdio JSON-RPC transport
# ---------------------------------------------------------------------------


class McpError(RuntimeError):
    """Wraps a JSON-RPC error returned by the server."""


class StdioMcpClient:
    """One MCP client bound to a single server subprocess.

    Lifecycle:
        client = StdioMcpClient(config)
        await client.start()
        tools = await client.list_tools()
        result = await client.call_tool("foo", {"x": 1})
        await client.close()
    """

    def __init__(
        self,
        config: McpServerConfig,
        request_timeout_s: float = DEFAULT_REQUEST_TIMEOUT_S,
        enforce_command_allowlist: bool = False,
    ):
        self.config = config
        self._timeout = request_timeout_s
        self._process: Optional[asyncio.subprocess.Process] = None
        self._next_id = 1
        # P1-3: this MUST be per-instance. A class-level dict shared by every
        # client meant two clients' request ids collided and one client's
        # reader completed the other's future (cross-wired responses).
        self._pending: Dict[int, asyncio.Future] = {}
        # Set by ``client_for`` for every registry-spawned server. Direct
        # construction (tests / trusted in-process callers) keeps the legacy
        # behaviour; only the production spawn path is strict by default.
        self._enforce_command_allowlist = enforce_command_allowlist
        self._lock = asyncio.Lock()  # serialize writes to the subprocess
        # server → client notifications that arrive between requests.
        # We don't act on them today but we read them off the wire so
        # the read pipe doesn't stall.
        self._notification_log: List[Dict[str, Any]] = []
        self._reader_task: Optional[asyncio.Task] = None
        # The version this client announces to servers. Read from the package
        # instead of repeating the literal: it had drifted to "0.1.0" and would
        # have kept reporting that forever.
        from kairos import __version__  # local import: keeps the MCP stack out of package init

        self._client_info = {"name": "kairos", "version": __version__}
        self._server_info: Optional[Dict[str, Any]] = None

    # -- lifecycle --------------------------------------------------------

    async def start(self) -> Dict[str, Any]:
        """Spawn the subprocess and complete the initialize handshake."""
        if self._process is not None:
            return self._server_info or {}
        # Minimised deliberately: see child_env at the top of this module.
        env = child_env(self.config.expanded_env())
        # The protocol is UTF-8 and this side reads UTF-8. A child on
        # Windows would otherwise default to the console codepage, and one
        # non-ASCII byte in a tool result becomes a decode error up here.
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONUTF8"] = "1"
        # Defence in depth: the full command allowlist is enforced when an
        # entry is installed into mcp.yaml (extensions_install.install_entry),
        # and again here right before the spawn for every registry-built
        # client. No interpreter may become an inline code runner and no
        # argument may smuggle shell syntax into the child.
        if self.config.command:
            strict = (self._enforce_command_allowlist
                      and not self.config.allow_unlisted_command)
            reason = validate_server_command(
                self.config.command, self.config.args,
                check_head=strict, allow_own_runtime_script=True)
            if reason:
                logger.warning(
                    "mcp: refusing to start server %r: %s",
                    self.config.name, reason)
                raise McpError(
                    f"MCP server {self.config.name!r}: {reason}")
        try:
            self._process = await asyncio.create_subprocess_exec(
                self.config.command,
                *self.config.args,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=env,
                **hidden_kwargs(),
            )
        except FileNotFoundError as exc:
            raise McpError(
                f"MCP server {self.config.name!r}: command {self.config.command!r} not found"
            ) from exc
        except OSError as exc:
            raise McpError(
                f"MCP server {self.config.name!r}: failed to start: {exc}"
            ) from exc

        self._reader_task = asyncio.create_task(
            self._read_loop(), name=f"mcp-reader-{self.config.name}"
        )

        result = await self._request("initialize", {
            "protocolVersion": self.config.protocol_version,
            "capabilities": {"roots": {"listChanged": False}},
            "clientInfo": self._client_info,
        })
        self._server_info = result
        # Per spec, the client must send `notifications/initialized`
        # after a successful initialize response. It's a notification
        # (no id, no response expected).
        await self._notify("notifications/initialized", {})
        return result

    async def close(self) -> None:
        """Tear down the subprocess. Idempotent."""
        if self._process is None:
            return
        try:
            if self._process.stdin and not self._process.stdin.is_closing():
                self._process.stdin.close()
        except Exception:
            pass
        try:
            # Give the server a moment to flush, then SIGTERM.
            try:
                await asyncio.wait_for(self._process.wait(), timeout=2.0)
            except asyncio.TimeoutError:
                self._process.terminate()
                try:
                    await asyncio.wait_for(self._process.wait(), timeout=2.0)
                except asyncio.TimeoutError:
                    self._process.kill()
                    await self._process.wait()
        except ProcessLookupError:
            pass
        if self._reader_task and not self._reader_task.done():
            # Force the pipe reader to observe EOF, then cancel it. On Windows
            # a Proactor pipe read parked in ``stdout.readline()`` does not
            # honour task cancellation, and awaiting the task unbounded is
            # exactly what hung the test suite's teardown: the event loop
            # could not finish cancelling tasks (asyncio ``run_forever`` stuck
            # in ``_cancel_all_tasks``). feed_eof() unblocks the read, and the
            # bounded ``asyncio.wait`` guarantees close() always returns.
            try:
                if self._process is not None and self._process.stdout is not None:
                    self._process.stdout.feed_eof()
            except Exception:
                pass
            self._reader_task.cancel()
            try:
                await asyncio.wait({self._reader_task}, timeout=2.0)
            except Exception:
                pass
        # The child is gone, but its stdout/stderr pipe transports are still
        # owned by the Proactor loop. A short-lived CLI (`kairos demo`) closes
        # the loop before those transports get their turn, and each one then
        # prints "I/O operation on closed pipe" from __del__ at shutdown --
        # noise that made a green demo look broken. close() is the right place:
        # every path that reaps a server already comes through here.
        from kairos.platform_flags import release_process
        release_process(self._process)
        self._process = None
        self._reader_task = None

    async def __aenter__(self) -> "StdioMcpClient":
        await self.start()
        return self

    async def __aexit__(self, *exc: Any) -> None:
        await self.close()

    # -- JSON-RPC primitives ---------------------------------------------

    async def _read_loop(self) -> None:
        """Background task: read newline-delimited JSON from server stdout.

        Responses are matched to outstanding requests by `id`. Anything
        without an id is treated as a notification and logged.
        """
        assert self._process and self._process.stdout
        while True:
            line = await self._process.stdout.readline()
            if not line:
                return
            try:
                msg = json.loads(line.decode("utf-8", errors="replace"))
            except (json.JSONDecodeError, UnicodeDecodeError):
                continue
            if not isinstance(msg, dict):
                continue
            # Match by id to outstanding request futures.
            if "id" in msg and isinstance(msg["id"], int):
                fut = self._pending.pop(msg["id"], None)
                if fut and not fut.done():
                    fut.set_result(msg)
            else:
                self._notification_log.append(msg)

    async def _request(self, method: str, params: Dict[str, Any]) -> Any:
        """Send a JSON-RPC request and await the response."""
        if not self._process or not self._process.stdin or self._process.stdin.is_closing():
            raise McpError("client not started")
        async with self._lock:
            req_id = self._next_id
            self._next_id += 1
            fut: asyncio.Future = asyncio.get_event_loop().create_future()
            self._pending[req_id] = fut
            payload = json.dumps({
                "jsonrpc": "2.0",
                "id": req_id,
                "method": method,
                "params": params,
            }, ensure_ascii=False) + "\n"
            try:
                self._process.stdin.write(payload.encode("utf-8"))
                await self._process.stdin.drain()
            except (ConnectionResetError, BrokenPipeError) as exc:
                self._pending.pop(req_id, None)
                raise McpError(
                    f"server {self.config.name!r} closed connection mid-request"
                ) from exc
        try:
            response = await asyncio.wait_for(fut, timeout=self._timeout)
        except asyncio.TimeoutError as exc:
            self._pending.pop(req_id, None)
            raise McpError(
                f"MCP request {method!r} timed out after {self._timeout:.0f}s"
            ) from exc
        if "error" in response:
            err = response["error"]
            raise McpError(
                f"server {self.config.name!r} returned error for {method!r}: "
                f"{err.get('message')!r} (code={err.get('code')})"
            )
        return response.get("result")

    async def _notify(self, method: str, params: Dict[str, Any]) -> None:
        """Send a JSON-RPC notification (no id, no response)."""
        if not self._process or not self._process.stdin or self._process.stdin.is_closing():
            return
        payload = json.dumps({
            "jsonrpc": "2.0",
            "method": method,
            "params": params,
        }, ensure_ascii=False) + "\n"
        try:
            self._process.stdin.write(payload.encode("utf-8"))
            await self._process.stdin.drain()
        except (ConnectionResetError, BrokenPipeError, OSError) as exc:
            logger.debug("mcp: notify %s failed: %s", method, exc)

    # -- MCP methods ------------------------------------------------------

    async def list_tools(self) -> List[Dict[str, Any]]:
        """Return the server's tool catalog (raw JSON Schema)."""
        result = await self._request("tools/list", {})
        return list(result.get("tools") or [])

    async def call_tool(
        self,
        name: str,
        arguments: Dict[str, Any],
    ) -> Dict[str, Any]:
        """Invoke a tool on the server and return its `CallToolResult`."""
        return await self._request("tools/call", {
            "name": name,
            "arguments": arguments,
        })

    @property
    def server_info(self) -> Optional[Dict[str, Any]]:
        return self._server_info


# ---------------------------------------------------------------------------
# Remote transports: Streamable HTTP and SSE
# ---------------------------------------------------------------------------


def _init_result_to_dict(info: Any) -> Dict[str, Any]:
    """The SDK's initialize result as a plain dict, with the stdio spelling."""
    if hasattr(info, "model_dump"):
        data = info.model_dump(by_alias=True, exclude_none=True)
    elif isinstance(info, dict):
        data = info
    else:
        data = {}
    server = data.get("serverInfo") or data.get("server_info") or {}
    return {
        "serverInfo": server,
        "protocolVersion": data.get("protocolVersion", MCP_PROTOCOL_VERSION),
        "capabilities": data.get("capabilities", {}),
    }


def _read_write(streams: Any) -> Tuple[Any, Any]:
    """Pull the two MCP streams out of whatever the SDK handed back.

    ``streamable_http_client`` yields a ``TransportStreams`` object in the SDK
    version this was built against and a tuple in others. Both are accepted here
    rather than pinned to one — the live test decides which is which.
    """
    if hasattr(streams, "read") and hasattr(streams, "write"):
        return streams.read, streams.write
    if isinstance(streams, (tuple, list)) and len(streams) >= 2:
        return streams[0], streams[1]
    raise McpError(
        f"unexpected MCP transport streams: {type(streams).__name__}")


class HttpMcpClient:
    """An MCP client for a *remote* server, over the official SDK transports.

    Same surface as :class:`StdioMcpClient` — ``start`` / ``list_tools`` /
    ``call_tool`` / ``server_info`` / ``close`` / async context manager — so
    ``McpToolAdapter`` and ``McpRegistry`` cannot tell the two apart. Nothing is
    spawned: the server is an endpoint and credentials travel in ``headers``
    (``${VAR}`` references expand from the host environment, like ``env``).

    ``transport: http`` is Streamable HTTP; ``transport: sse`` speaks the older
    SSE transport that some deployments still require.
    """

    def __init__(self, config: McpServerConfig,
                 request_timeout_s: float = DEFAULT_REQUEST_TIMEOUT_S):
        self.config = config
        self._timeout = request_timeout_s
        self._stack: Optional[Any] = None
        self._session: Optional[Any] = None
        self._server_info: Optional[Dict[str, Any]] = None

    async def start(self) -> Dict[str, Any]:
        """Open the transport and complete the initialize handshake."""
        if self._session is not None:
            return self._server_info or {}
        if not self.config.url:
            raise McpError(
                f"MCP server {self.config.name!r}: transport "
                f"{self.config.transport!r} needs a 'url'")

        from contextlib import AsyncExitStack

        from mcp import ClientSession

        headers = self.config.expanded_headers() or None
        stack = AsyncExitStack()
        try:
            if self.config.transport == "sse":
                from mcp.client.sse import sse_client
                read, write = await stack.enter_async_context(
                    sse_client(self.config.url, headers=headers))
            else:
                from mcp.client.streamable_http import (
                    create_mcp_http_client,
                    streamable_http_client,
                )
                # Headers ride on the http client in this SDK, not on the
                # transport call — the two were merged in later versions.
                http_client = create_mcp_http_client(headers=headers) if headers else None
                streams = await stack.enter_async_context(
                    streamable_http_client(self.config.url, http_client=http_client))
                read, write = _read_write(streams)
            session = await stack.enter_async_context(ClientSession(read, write))
            info = await self._bounded(session.initialize(), "initialize")
            self._stack = stack
            self._session = session
            self._server_info = _init_result_to_dict(info)
        except Exception as exc:
            await stack.aclose()
            raise McpError(
                f"MCP server {self.config.name!r}: {self.config.transport} "
                f"connection failed: {exc}") from exc
        return self._server_info or {}

    async def close(self) -> None:
        stack, self._stack = self._stack, None
        self._session = None
        if stack is not None:
            try:
                await stack.aclose()
            except Exception as exc:  # a dead socket must not mask shutdown
                logger.debug("mcp: %s close failed: %s", self.config.name, exc)

    async def __aenter__(self) -> "HttpMcpClient":
        await self.start()
        return self

    async def __aexit__(self, *exc: Any) -> None:
        await self.close()

    async def _bounded(self, awaitable, operation: str):
        """Run one remote SDK call under this client's request deadline.

        ``self._timeout`` used to be stored and never used, so a hung remote
        MCP server blocked the whole registry forever. A timeout is reported
        as an ``McpError`` naming the operation and the budget, the same shape
        the stdio path uses.
        """
        try:
            return await asyncio.wait_for(awaitable, timeout=self._timeout)
        except asyncio.TimeoutError as exc:
            raise McpError(
                f"MCP server {self.config.name!r}: {operation} timed out after "
                f"{self._timeout:.0f}s") from exc

    async def list_tools(self) -> List[Dict[str, Any]]:
        if self._session is None:
            raise McpError(f"MCP server {self.config.name!r}: not connected")
        result = await self._bounded(self._session.list_tools(), "list_tools")
        out: List[Dict[str, Any]] = []
        for tool in (getattr(result, "tools", None) or []):
            if hasattr(tool, "model_dump"):
                # by_alias keeps the spec's camelCase (inputSchema), which is
                # what McpToolAdapter reads.
                out.append(tool.model_dump(by_alias=True, exclude_none=True))
            elif isinstance(tool, dict):
                out.append(tool)
        return out

    async def call_tool(self, name: str,
                        arguments: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        if self._session is None:
            raise McpError(f"MCP server {self.config.name!r}: not connected")
        result = await self._bounded(
            self._session.call_tool(name, arguments or {}), f"call_tool({name})")
        if hasattr(result, "model_dump"):
            return result.model_dump(by_alias=True, exclude_none=True)
        return result if isinstance(result, dict) else {"content": []}

    def server_info(self) -> Optional[Dict[str, Any]]:
        return self._server_info


#: How long to wait for a server *this install serves itself* to answer
#: ``initialize``. It is a local module or nothing at all, so a short budget is
#: honest — a bundled server that has not answered in this long is broken.
BUNDLED_START_TIMEOUT_S = 45.0

#: Wall-clock ceiling for the whole start phase of a project's servers. Startup
#: is sequential (see McpRegistry.start_all for the measurements), so the guard
#: against one hanging server is this budget, not parallelism.
#:
#: 180 s, not 60: on a cold onefile build every bundled server costs 12–20 s to
#: unpack its runtime and answer ``initialize``, so five of them need ~100 s.
#: The old 60 s ceiling cut the tail off — observed on the packaged build:
#: ``time failed to start: initialize timed out after 9s`` (only 9 s of budget
#: was left) and ``fetch skipped, the 60s start budget is spent`` — which drops
#: tools silently. A genuinely hung server still spends at most
#: BUNDLED_START_TIMEOUT_S, so the ceiling only bounds the pathological case.
START_BUDGET_S = 180.0


def client_for(config: McpServerConfig, budget_s: Optional[float] = None):
    """Build the client a config's transport calls for.

    ``budget_s`` caps the connection attempt: the registry hands each server the
    time left in its start phase, so one slow server cannot spend the budget of
    the ones behind it.
    """
    if config.transport in ("http", "sse"):
        timeout = budget_s or DEFAULT_REQUEST_TIMEOUT_S
        return HttpMcpClient(config, request_timeout_s=timeout)
    # A server this install serves itself either comes up in a second or is
    # broken; waiting the full request timeout for it just delays the UI.
    timeout = (BUNDLED_START_TIMEOUT_S if config.source == "bundled-plugin"
               else DEFAULT_REQUEST_TIMEOUT_S)
    if budget_s is not None:
        timeout = min(timeout, budget_s)
    # Every registry path goes through this factory: strict head re-check at
    # spawn, with the config's documented opt-out honoured in start().
    return StdioMcpClient(
        config, request_timeout_s=timeout,
        enforce_command_allowlist=True,
    )


# ---------------------------------------------------------------------------
# Kairos adapter: wrap an MCP tool as a BaseTool
# ---------------------------------------------------------------------------


class McpToolAdapter(BaseTool):
    """Adapts a single MCP tool to the Kairos BaseTool interface.

    The tool's JSON-Schema from `tools/list` becomes the BaseTool's
    `description` and `parameters`. `execute()` calls `tools/call`
    on the parent client and packs the response into ToolResult.

    Note: the adapter keeps a private ``_tool_name`` (the wire-level
    name the MCP server expects) separate from ``self.name`` (the
    Kairos-visible name, which the registry may namespace to avoid
    collisions). ``call_tool`` always uses ``_tool_name`` so the
    server routes correctly even when the Kairos name has been
    rewritten.
    """

    def __init__(self, client: StdioMcpClient, schema: Dict[str, Any]):
        self._client = client
        # Where this server came from ("bundled-plugin", "user", "project"). The
        # gate reads it to decide whether the server's output is untrusted: a
        # server this project ships is our own code, while anything the user or a
        # marketplace installed is not, and would otherwise taint every run that
        # touched it.
        self.mcp_source = str(getattr(getattr(client, "config", None), "source", "") or "")
        self._tool_name: str = schema.get("name", "mcp_unknown")
        # Default Kairos-visible name = wire name. The registry may
        # rewrite ``self.name`` after construction to namespace
        # colliding tools; that does NOT affect ``_tool_name``.
        self.name: str = self._tool_name
        self.description = (
            schema.get("description") or f"MCP tool {self._tool_name}"
        )
        self._input_schema = schema.get("inputSchema") or {
            "type": "object", "properties": {}
        }
        self._output_schema = schema.get("outputSchema")

    @property
    def parameters(self) -> Dict[str, Any]:
        return self._input_schema

    def to_schema(self) -> Dict[str, Any]:
        # OpenAI-style function schema
        out = {
            "name": self.name,
            "description": self.description,
            "parameters": self._input_schema,
        }
        # OpenAI strict mode requires additionalProperties: False.
        if isinstance(out["parameters"], dict):
            out["parameters"].setdefault("additionalProperties", False)
        return out

    async def execute(self, **kwargs: Any) -> ToolResult:
        # MCP requires arguments to be an object even when empty.
        if kwargs is None:
            kwargs = {}
        try:
            # Always call the wire-level tool name, not the
            # possibly-namespaced ``self.name``.
            result = await self._client.call_tool(
                self._tool_name, dict(kwargs)
            )
        except McpError as exc:
            return ToolResult(success=False, output="", error=str(exc))
        except Exception as exc:  # defensive
            return ToolResult(
                success=False, output="", error=f"unexpected MCP error: {exc}"
            )

        is_error = bool(result.get("isError"))
        content_blocks = result.get("content") or []
        text_pieces: List[str] = []
        other_meta: Dict[str, Any] = {}
        for block in content_blocks:
            if not isinstance(block, dict):
                continue
            btype = block.get("type")
            if btype == "text":
                text_pieces.append(str(block.get("text", "")))
            elif btype == "image":
                # Don't try to inline the bytes; record the metadata.
                other_meta.setdefault("images", []).append({
                    "mimeType": block.get("mimeType"),
                    "data_len": len(block.get("data") or ""),
                })
            elif btype == "resource":
                other_meta.setdefault("resources", []).append(block)
            else:
                other_meta.setdefault("other_blocks", []).append(block)
        text = "\n".join(p for p in text_pieces if p)
        # Truncate giant outputs to keep agent context sane.
        if len(text) > 50_000:
            text = text[:50_000] + "\n... (truncated)"
        return ToolResult(
            success=not is_error,
            output=text,
            error=("MCP tool reported error" if is_error else None),
            metadata={"tool": self._tool_name, **other_meta},
        )


# ---------------------------------------------------------------------------
# Registry: manage many clients, surface all tools as one catalog
# ---------------------------------------------------------------------------


#: Registries that were created where no event loop was running (import
#: time, before uvicorn serves) and therefore could not be started yet.
#: ``api.app``'s lifespan drains this once it is serving.
_DEFERRED: "list[McpRegistry]" = []


def pending_registries() -> "list[McpRegistry]":
    """Take the registries waiting to start. Drains, so a second caller
    (a reload, a second lifespan) does not start them twice."""
    out = list(_DEFERRED)
    _DEFERRED.clear()
    return out


#: Set by the API layer before it builds its orchestrator. While set, MCP
#: startup is deferred to the app's lifespan instead of running inline: the
#: app is about to open a port, and servers configured by the user would
#: delay it (measured: five servers, 129 seconds, and a browser that had
#: already opened onto "127.0.0.1 refused to connect").
_DEFER_UNTIL_SERVING = False


def defer_start_until_serving() -> None:
    """Defer MCP startup to whoever is about to serve HTTP."""
    global _DEFER_UNTIL_SERVING
    _DEFER_UNTIL_SERVING = True


def should_defer_start() -> bool:
    return _DEFER_UNTIL_SERVING


# ---------------------------------------------------------------------------
# Lifecycle log: an auditable file under the instance's own data directory
# ---------------------------------------------------------------------------
#
# A shipped build is a windowed executable with no console and no log file, so
# the only signal an operator had for "did a server get mounted, and why did
# the count grow" was a process listing. These lines are deliberately written
# to a *file* the user can grep (<data_dir>/logs/mcp-lifecycle.log) and cover
# the questions that matter: first mount, reload-on-config-change, a reload
# swallowed by the single-flight guard, a close that failed, and whether a
# given request triggered a mount at all.
#
# Best-effort by construction: a logging failure must never break a mount,
# so every path is wrapped and a missing data dir just yields no file.

#: Ceiling for mcp-lifecycle.log. The hot path used to append one line per
#: request (two interfaces polled every 2 s), and with no ceiling the file
#: reached 17.9 MB in a single day, burying the mount/reload events it exists
#: to record. At this size it is rotated to ``.1`` and a fresh file starts.
LIFECYCLE_LOG_MAX_BYTES = 2 * 1024 * 1024


def _lifecycle_log_path() -> "Optional[Path]":
    try:
        from kairos.config.settings import settings
        directory = Path(settings.data_dir) / "logs"
        directory.mkdir(parents=True, exist_ok=True)
        return directory / "mcp-lifecycle.log"
    except Exception as exc:  # noqa: BLE001
        logger.debug("mcp: no lifecycle log directory: %s", exc)
        return None


def _rotate_lifecycle_log(path: Path) -> None:
    """Keep one previous generation; never let the file grow without bound."""
    try:
        if path.stat().st_size < LIFECYCLE_LOG_MAX_BYTES:
            return
        older = path.with_name(path.name + ".1")
        if older.exists():
            older.unlink()
        path.rename(older)
    except FileNotFoundError:
        # The file vanished between the stat above and the rename. Nothing to
        # rotate; the next write recreates it.
        logger.debug("mcp: lifecycle log rotation skipped: file vanished")
        return
    except Exception as exc:  # noqa: BLE001
        # A rotation failure must not stop the write that follows it: the log
        # is diagnostic, and losing a generation beats losing the event.
        logger.debug("mcp: lifecycle log rotation skipped: %s", exc)


def lifecycle_log(event: str, **fields: Any) -> None:
    """Append one line to the instance's mcp-lifecycle.log. Never raises."""
    try:
        path = _lifecycle_log_path()
        if path is None:
            return
        # Rotation is best-effort: if it raises for any reason, the line below
        # still has to land. Losing a generation of history is recoverable;
        # losing the event that explains a mount is not.
        try:
            _rotate_lifecycle_log(path)
        except Exception as exc:  # noqa: BLE001
            logger.debug("mcp: lifecycle log rotation failed: %s", exc)
        from datetime import datetime
        stamp = datetime.now().isoformat(timespec="milliseconds")
        parts = [stamp, f"pid={os.getpid()}", event]
        for key in sorted(fields):
            parts.append(f"{key}={fields[key]}")
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(" ".join(parts) + "\n")
    except Exception:  # noqa: BLE001
        # A lifecycle log must never be the reason a mount fails, but a silent
        # failure here would hide the log itself from the operator.
        logger.debug("mcp: lifecycle log write failed", exc_info=True)


class McpRegistry:
    """Loads MCP server configs, starts them, and aggregates their tools.

    Usage:
        registry = McpRegistry()
        await registry.start_all()
        try:
            tools = registry.all_tools()  # list[BaseTool]
            # pass to KairosAgent
        finally:
            await registry.close_all()
    """

    def __init__(self) -> None:
        self._clients: Dict[str, StdioMcpClient] = {}
        self._configs: Dict[str, McpServerConfig] = {}
        #: Whether the shipped defaults join the user's config. Tests and any
        #: "show me only what I configured" caller turn it off.
        self.include_bundled = True
        self._tools: Dict[str, McpToolAdapter] = {}
        self._startup_errors: Dict[str, str] = {}
        #: Tool lists owned by agents that were built before these servers
        #: finished warming up. ``KairosAgent.tools`` is the list itself (not a
        #: copy), so appending here makes a late server visible to an agent
        #: that already exists. Without this, a deferred start spawned servers
        #: whose tools no agent could ever call: ``_attach_mcp`` returns the
        #: registry's tools at construction time, which is empty until
        #: ``tools/list`` has answered.
        self._tool_targets: List[List[BaseTool]] = []
        #: True when this registry was created without a running loop and
        #: is waiting for one to hand it to.
        self._deferred = False
        #: Set once ``close_all`` has run. A closed registry is *inert*: a
        #: start already in flight must not register a child nobody will ever
        #: close. Without this, a reload that closed a registry mid-``start_all``
        #: left the children that ``start_all`` spawned afterwards alive with
        #: nothing pointing at them — the residual process leak.
        self._closed = False
        #: True while a ``start_all`` pass is in flight. Two callers can reach
        #: it (the lifespan warm-up and a request that activates the project);
        #: the second must reuse the pass already running, not spawn a parallel
        #: set of children for every server it has not registered yet.
        self._starting = False
        #: The task running ``start_all`` on a live loop, so ``close_all`` can
        #: stop it instead of racing it.
        self._start_task: Optional[asyncio.Task] = None
        #: A short id for the lifecycle log, so several registries in one
        #: process are distinguishable.
        self.reg_id = f"reg-{id(self) & 0xffffff:06x}"

    def defer_start(self) -> None:
        """Record that this registry still has to start, without starting it.

        Called where there is no running event loop -- at import time, before
        the HTTP server exists. The old code used ``asyncio.run`` there, which
        blocked the whole startup for as long as the configured servers took:
        five of them cost 102 seconds, so the browser opened onto a port that
        was not listening yet and showed "127.0.0.1 refused to connect".
        """
        self._deferred = True
        if self not in _DEFERRED:
            _DEFERRED.append(self)

    @property
    def startup_errors(self) -> Dict[str, str]:
        return dict(self._startup_errors)

    def load(
        self,
        project_dir: Optional[Path] = None,
        user_dir: Optional[Path] = None,
    ) -> None:
        """Load + parse YAML configs. Does not start subprocesses yet."""
        self._configs = load_configs(project_dir=project_dir, user_dir=user_dir,
                                     include_bundled=self.include_bundled)

    async def start_all(self) -> None:
        """Spawn subprocesses and complete initialize for every configured
        server. Servers that fail to start are recorded in
        `startup_errors` so callers can show a warning instead of
        crashing the whole registry.

        They start **one at a time, under a total budget**. Starting stdio
        servers concurrently does not work on this platform — measured, five of
        the bundled servers at once: 1/5 answered, staggered 2/5, two at a time
        2/4, one after another 5/5 — so the protection against a hanging server
        is a ceiling on the whole phase (START_BUDGET_S) instead of parallelism.
        A server that hangs spends its slice; the rest still start.

        Single-flight: a request that activates a project can arrive while the
        lifespan warm-up is still inside this method. Two passes would both see
        a server as "not started yet" and spawn two children for it — the
        leak this guard exists to prevent. The flag is set before the first
        ``await``, so under a single-threaded event loop the check is
        authoritative.
        """
        if self._closed or self._starting:
            return
        self._starting = True
        try:
            await self._start_all_servers()
        finally:
            self._starting = False
            self._deferred = False

    async def _start_all_servers(self) -> None:
        """Body of :meth:`start_all`; call it through the single-flight guard."""
        if self._closed:
            # Closed before the loop got to us (a reload or shutdown won the
            # race): starting now would spawn children nobody would close.
            return
        # Remember the task that owns this start so ``close_all`` can cancel it
        # rather than let it keep spawning behind the close.
        try:
            self._start_task = asyncio.current_task()
        except RuntimeError:
            self._start_task = None
        deadline = time.monotonic() + START_BUDGET_S

        for name, cfg in self._configs.items():
            if self._closed:
                # A close landed mid-start. Stop here instead of spending the
                # next server's slice on a child that would be orphaned the
                # moment this task returned.
                logger.info("mcp: %s closed mid-start — stopping before %s",
                            self.reg_id, name)
                break
            if not cfg.enabled:
                continue
            if name in self._clients:
                # Already up. This phase can be entered from more than one
                # place, and spawning a second child for a server that is
                # already answering doubles the cost of a hanging one
                # (measured: one 51s timeout became two, 102s of startup).
                continue
            if name in self._startup_errors:
                # A server that already failed in this session is not tried
                # again: retrying a hang spends another full slice of the
                # budget and cannot succeed without the user changing it.
                continue
            remaining = deadline - time.monotonic()
            if remaining <= 1.0:
                logger.warning(
                    "mcp: server %s skipped, the %.0fs start budget is spent",
                    name, START_BUDGET_S)
                self._startup_errors[name] = (
                    f"skipped: the {START_BUDGET_S:.0f}s start budget was spent")
                continue
            await self._start_one(name, cfg, remaining)

    async def _start_one(self, name: str, cfg: McpServerConfig,
                         budget_s: float) -> None:
        """Start a single server. Never raises (except on cancellation)."""
        if self._closed:
            return
        client = client_for(cfg, budget_s=budget_s)
        # Register BEFORE the handshake. The child process exists as soon as
        # ``start`` runs its spawn, so a close that lands during the (slow)
        # initialize handshake must be able to see and reap it. The old order —
        # spawn, handshake, *then* register — was the leak window: a close
        # arriving mid-handshake could not reach a client that was not yet in
        # ``self._clients``, and the child came up with nothing pointing at it.
        # No await between the ``_closed`` check above and this assignment, so
        # a concurrent ``close_all`` cannot slip in between them.
        self._clients[name] = client
        try:
            await client.start()
        except asyncio.CancelledError:
            # A close-ordered cancellation while the child was coming up. The
            # client is registered, so the cancelling ``close_all`` will reap
            # it; do a bounded local close too so a start cancelled by anything
            # else cannot leak a child either.
            try:
                await client.close()
            except Exception as close_exc:  # noqa: BLE001
                logger.debug("mcp: closing a cancelled start failed: %s",
                             close_exc)
            self._clients.pop(name, None)
            raise
        except Exception as exc:
            logger.warning("mcp: server %s failed to start: %s", name, exc)
            self._startup_errors[name] = str(exc)
            self._clients.pop(name, None)
            # Clean up partial state
            try:
                await client.close()
            except Exception as close_exc:  # noqa: BLE001
                logger.warning("mcp: cleaning up failed start of %s: %s",
                               name, close_exc)
                lifecycle_log("start.cleanup_failed", registry=self.reg_id,
                              server=name, error=close_exc)
            return
        # The child is up. Put it in the kill-on-close job so a hard exit of
        # this process does not leave it — and its onefile unpack directory —
        # behind. Adopting fails silently off Windows or when this process
        # already sits in a job that forbids nesting; the server is unaffected.
        from kairos.win_job import adopt
        adopt(getattr(getattr(client, "_process", None), "pid", 0))
        if self._closed:
            # The registry was closed while this server was starting — a
            # reload's close-then-swap, or shutdown, won the race. The client is
            # registered, so ``close_all`` either already closed it or is about
            # to; drop it here and spawn nothing further.
            logger.info("mcp: %s closed while starting %s — discarding the child",
                        self.reg_id, name)
            lifecycle_log("start.discarded", registry=self.reg_id, server=name)
            try:
                await client.close()
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "mcp: closing the discarded server %s failed: %s — a child "
                    "may outlive this registry", name, exc)
                lifecycle_log("start.discard_close_failed",
                              registry=self.reg_id, server=name, error=exc)
            self._clients.pop(name, None)
            return
        try:
            schemas = await client.list_tools()
        except Exception as exc:
            logger.warning(
                "mcp: server %s tools/list failed: %s", name, exc
            )
            self._startup_errors[name] = f"tools/list: {exc}"
            self._clients.pop(name, None)
            await client.close()
            return
        if self._closed:
            # Closed during ``tools/list``: the client is registered and already
            # reaped by ``close_all``; make sure its tools never surface.
            self._clients.pop(name, None)
            return
        for schema in schemas:
            if not isinstance(schema, dict):
                continue
            tname = schema.get("name")
            if not tname:
                continue
            # Scope names so two servers exposing the same tool
            # name don't collide: mcp_<server>__<tool>.
            namespaced = f"mcp_{name}__{tname}"
            self._tools[namespaced] = McpToolAdapter(client, schema)
            # But BaseTool.name must be the namespaced one so the
            # LLM sees a unique identifier.
            self._tools[namespaced].name = namespaced
        logger.info(
            "mcp: server %s ready, %d tools", name, len(schemas)
        )
        # Hand the tools to every agent whose tool list was registered while
        # this server was still coming up.
        self._publish_tools()

    def watch_tools(self, *targets: List[BaseTool]) -> None:
        """Keep agent tool lists in sync with servers that warm up later.

        Each ``target`` is an agent's live ``tools`` list. Registering it makes
        every tool discovered after this call (and every one already
        discovered) appear in it. That is what makes a deferred MCP start
        actually useful: the agent is wired before the child answers
        ``tools/list``, and ``_attach_mcp`` cannot hand it a tool that does not
        exist yet.
        """
        for target in targets:
            if not isinstance(target, list):
                continue
            if any(target is known for known in self._tool_targets):
                continue
            self._tool_targets.append(target)
        self._publish_tools()

    def _publish_tools(self) -> None:
        """Append every discovered tool into the watched lists, once each."""
        for target in list(self._tool_targets):
            present = {getattr(tool, "name", "") for tool in target}
            for name, tool in self._tools.items():
                if name and name not in present:
                    target.append(tool)
                    present.add(name)

    def all_tools(self) -> List[BaseTool]:
        return list(self._tools.values())

    def get_tool(self, name: str) -> Optional[BaseTool]:
        return self._tools.get(name)

    async def close_all(self) -> None:
        """Stop every child and make the registry inert. Idempotent.

        Order matters. ``start_all`` spawns servers one at a time, so a close
        that ran *behind* it (a reload's close-then-swap) left every server the
        start spawned afterwards alive with nothing pointing at them — the
        residual ``--mcp-serve`` leak. So:

          1. flip ``_closed`` first, so a start that resumes does not register a
             new child;
          2. cancel and await an in-flight ``start_all`` so it stops spawning;
          3. close whatever is registered, and only then clear.

        A close failure is loud (warning + lifecycle line), never silent: an
        unreaped child is exactly the thing this exists to prevent.
        """
        already = self._closed
        self._closed = True
        task = self._start_task
        if task is not None and not task.done():
            try:
                current = asyncio.current_task()
            except RuntimeError:
                current = None
            if task is not current:
                task.cancel()
                try:
                    await asyncio.wait({task}, timeout=5.0)
                except Exception as exc:  # noqa: BLE001
                    logger.debug("mcp: awaiting the cancelled start task: %s", exc)
        closed = failed = 0
        for name, client in list(self._clients.items()):
            try:
                await client.close()
                closed += 1
            except Exception as exc:  # noqa: BLE001
                failed += 1
                logger.warning("mcp: closing server %s failed: %s — a child may "
                               "outlive this registry", name, exc)
                lifecycle_log("close.failed", registry=self.reg_id,
                              server=name, error=exc)
        self._clients.clear()
        self._tools.clear()
        self._start_task = None
        if not already and (closed or failed):
            lifecycle_log("close.done", registry=self.reg_id,
                          closed=closed, failed=failed)

    def __len__(self) -> int:
        return len(self._tools)


# ---------------------------------------------------------------------------
# Convenience: render a template YAML
# ---------------------------------------------------------------------------

TEMPLATE_YAML = """\
# Kairos MCP (Model Context Protocol) server list.
# All fields are optional. Servers with a missing command are skipped.
# See https://modelcontextprotocol.io for the protocol reference.

mcp_servers:
  # Example: GitHub MCP server (requires GITHUB_TOKEN env var).
  # Install with: npx -y @modelcontextprotocol/server-github
  # github:
  #   command: npx
  #   args: ["-y", "@modelcontextprotocol/server-github"]
  #   env:
  #     GITHUB_TOKEN: $${GITHUB_TOKEN}

  # Example: Postgres MCP server.
  # postgres:
  #   command: uvx
  #   args: ["mcp-server-postgres"]
  #   env:
  #     DATABASE_URL: postgres://user:pass@localhost/dbname

  # Disable a server without removing its config.
  # filesystem:
  #   command: npx
  #   args: ["-y", "@modelcontextprotocol/server-filesystem", "/tmp"]
  #   enabled: false
"""
