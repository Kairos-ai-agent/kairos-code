"""Project-level **data read-only** policy (the IM / WeChat bot's data档).

A WeChat conversation is a bot talking to whoever holds the phone. The user
asked for one guarantee: such a bot may **read** an external database but may
never **change** one, and it must still be able to turn what it read into a
markdown / Excel / PDF document.

Three things live here, and nothing else consults a second copy of them:

1. :class:`ProjectDataPolicyStore` -- where the per-project switch
   (``read_only_data``) is persisted. It is an **additive sidecar file**
   (``<data_dir>/project_data_policy.json``), never a schema change to the
   user's ``kairos.db``: nothing here can corrupt a real database, the write
   is an atomic read-modify-write of a JSON file, and re-applying it is
   idempotent by construction. A project with no entry is *off*, so behaviour
   for every project that existed before this module is byte-for-byte
   unchanged.

2. :func:`use_project` / :func:`is_data_read_only` -- how a lane tells the
   tools which project is acting. A :class:`contextvars.ContextVar` (not a
   module global) so two bots answering at once on one process never see each
   other's policy. Both lanes set it at the single point where a tool call is
   executed (the general/IM lane and the Coder lane), so switching lanes
   cannot dodge the policy.

3. :func:`classify_db_command` -- the whitelist judgement for a command line
   that talks to a database client. Only statements that *begin with a read
   verb* pass; everything else -- including anything undecidable -- is
   refused. See the module-level rules below for why each verb is where it is.

HONEST BOUNDARY -- read this before believing anything else here.
---------------------------------------------------------------
This is a **command-line screen**, not a security boundary. It can be walked
around by writing the write in another language (``python -c``), by renaming
the client, by pointing a new client at the same server, or by asking any
process that is not a known client to do it. The screen's job is to stop the
*ordinary* accident -- the model reaching for ``sqlcmd -Q "UPDATE ..."``
because that is the shortest path to what it was asked for -- and to say no
out loud when it sees one. The **hard insurance is a read-only account (or a
read-only replica / ``mode=ro`` connection string) on the database side**.
Configure that; treat this module as the seatbelt, not the brake.
"""
from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import tempfile
import threading
import time
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple

logger = logging.getLogger("kairos.data_guard")

#: File name of the sidecar policy store, inside the data directory.
DATA_POLICY_FILE = "project_data_policy.json"

#: Tighten-only process switch. ``KAIROS_DATA_READ_ONLY=1`` forces the policy
#: on for *every* project (like ``KAIROS_APPROVAL_MODE``, it can only tighten:
#: nothing can be turned *off* through it). Kept for operators who run one
#: process for one bot, and for tests that exercise the screen without
#: building a whole project.
POLICY_ENV = "KAIROS_DATA_READ_ONLY"

_TRUTHY = {"1", "true", "yes", "on"}

#: The project id the tools are acting for. ContextVar, so concurrent turns on
#: one process cannot leak one project's policy into another's.
_current_project: ContextVar[str] = ContextVar("kairos_data_guard_project",
                                               default="")


# ---------------------------------------------------------------------------
# The store
# ---------------------------------------------------------------------------


def data_dir() -> Path:
    """The data directory, resolved lazily so a test can redirect it.

    ``KAIROS_DATA_DIR`` first (that is what ``tests/conftest.py`` sets and
    what a relaunch with a different env sees immediately), then the app's own
    ``settings.data_dir``, then ``./data``.
    """
    raw = os.environ.get("KAIROS_DATA_DIR", "").strip()
    if raw:
        return Path(raw)
    try:
        from kairos.config.settings import settings

        return Path(settings.data_dir)
    except Exception:  # noqa: BLE001 - a config read must not break the guard
        return Path("data")


def policy_path() -> Path:
    return data_dir() / DATA_POLICY_FILE


class ProjectDataPolicyStore:
    """Per-project data policy, persisted as one JSON sidecar file.

    Shape on disk (additive; unknown keys are preserved)::

        {"version": 1,
         "projects": {"<project_id>": {"read_only_data": true,
                                       "source": "weixin",
                                       "updated_at": 1712.0}}}

    Every write is a full read-modify-write followed by an atomic
    ``os.replace``, so a crash can never leave a half-written policy file, and
    applying the same policy twice is a no-op.
    """

    def __init__(self, path: Optional[Path] = None) -> None:
        self._path = Path(path) if path is not None else policy_path()
        self._lock = threading.RLock()
        self._cache: Optional[Tuple[float, dict]] = None

    # -- file I/O -------------------------------------------------------

    @property
    def path(self) -> Path:
        return self._path

    def _load(self) -> dict:
        """The parsed file (cached by mtime). Never raises; a broken file
        reads as empty and is reported, not swallowed silently."""
        try:
            stat = self._path.stat()
        except OSError:
            self._cache = None
            return {}
        if self._cache is not None and self._cache[0] == stat.st_mtime:
            return self._cache[1]
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError, UnicodeDecodeError) as exc:
            # A corrupt policy file must not take the agent down -- but it
            # must not pass unnoticed either: an unreadable policy is treated
            # as "no policies" and logged.
            logger.warning(
                "DATA_GUARD_POLICY_UNREADABLE path=%s error=%s "
                "(treating every project as read_write_data=false)",
                self._path, exc)
            raw = {}
        if not isinstance(raw, dict):
            raw = {}
        projects = raw.get("projects")
        if not isinstance(projects, dict):
            raw = {**raw, "projects": {}}
        self._cache = (stat.st_mtime, raw)
        return raw

    def _save(self, data: dict) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(data, indent=2, ensure_ascii=False)
        fd, tmp = tempfile.mkstemp(prefix=".policy-", dir=str(self._path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(payload)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, self._path)
        except OSError as exc:
            with contextlib.suppress(OSError):
                os.unlink(tmp)
            logger.warning("DATA_GUARD_POLICY_UNWRITABLE path=%s error=%s",
                           self._path, exc)
            raise
        self._cache = None

    # -- public ---------------------------------------------------------

    def entry(self, project_id: str) -> dict:
        pid = (project_id or "").strip()
        if not pid:
            return {}
        with self._lock:
            entry = (self._load().get("projects") or {}).get(pid) or {}
        return dict(entry) if isinstance(entry, dict) else {}

    def stored(self, project_id: str) -> Optional[bool]:
        """The persisted value, or ``None`` when the project has no entry."""
        entry = self.entry(project_id)
        if "read_only_data" not in entry:
            return None
        return bool(entry["read_only_data"])

    def set(self, project_id: str, value: bool, *,
            source: str = "") -> dict:
        """Idempotently set ``read_only_data`` for ``project_id``."""
        pid = (project_id or "").strip()
        if not pid:
            raise ValueError("project_id must not be empty")
        with self._lock:
            data = self._load()
            projects = dict(data.get("projects") or {})
            entry = dict(projects.get(pid) or {})
            entry["read_only_data"] = bool(value)
            if source:
                entry["source"] = source
            entry["updated_at"] = time.time()
            projects[pid] = entry
            self._save({**data, "version": int(data.get("version") or 1),
                        "projects": projects})
        return entry

    def clear(self, project_id: str) -> None:
        """Drop a project's entry (tests / project deletion)."""
        pid = (project_id or "").strip()
        with self._lock:
            data = self._load()
            projects = dict(data.get("projects") or {})
            if pid in projects:
                projects.pop(pid)
                self._save({**data, "projects": projects})

    def snapshot(self) -> Dict[str, dict]:
        with self._lock:
            return {k: dict(v) for k, v in
                    dict(self._load().get("projects") or {}).items()
                    if isinstance(v, dict)}


_store: Optional[ProjectDataPolicyStore] = None
_store_lock = threading.Lock()


def get_store() -> ProjectDataPolicyStore:
    global _store
    if _store is None:
        with _store_lock:
            if _store is None:
                _store = ProjectDataPolicyStore()
    return _store


def reset_store() -> None:
    """Forget the cached store (used by tests after redirecting the data dir)."""
    global _store
    _store = None


# ---------------------------------------------------------------------------
# Resolution: which project, and is it read-only?
# ---------------------------------------------------------------------------


def use_project(project_id: str) -> "contextlib.AbstractContextManager[str]":
    """Bind ``project_id`` for the duration of a tool call.

    Set at the single point each lane executes a tool, so it is in scope for
    the tools themselves and nothing else. Empty / missing ids are a no-op
    binding (the tools then see no project at all, which is *off*).
    """
    return _use_project((project_id or "").strip())


@contextlib.contextmanager
def _use_project(project_id: str) -> Iterator[str]:
    token = _current_project.set(project_id)
    try:
        yield project_id
    finally:
        _current_project.reset(token)


def current_project() -> str:
    return _current_project.get() or ""


def env_forced_read_only() -> bool:
    return (os.environ.get(POLICY_ENV, "") or "").strip().lower() in _TRUTHY


def is_data_read_only(project_id: str = "") -> bool:
    """Is the acting project (or the explicit ``project_id``) a data read-only one?

    Order: the process-wide tighten-only switch first (it can only say *yes*),
    then the explicit argument, then the project bound by :func:`use_project`.
    An unknown project -- the state of every project that predates this module
    -- is ``False``.
    """
    if env_forced_read_only():
        return True
    pid = (project_id or "").strip() or current_project()
    if not pid:
        return False
    return bool(get_store().stored(pid))


def policy_for(project_id: str) -> dict:
    """The API's view: the effective switch, the stored value, its origin."""
    entry = get_store().entry(project_id)
    stored = entry.get("read_only_data")
    return {
        "project_id": project_id,
        "read_only_data": is_data_read_only(project_id),
        "stored": None if stored is None else bool(stored),
        "explicit": stored is not None,
        "source": str(entry.get("source") or ""),
        "forced_by_env": env_forced_read_only(),
    }


def set_read_only_data(project_id: str, value: bool, *,
                       source: str = "api") -> dict:
    get_store().set(project_id, value, source=source)
    logger.info("DATA_GUARD_POLICY_SET project=%s read_only_data=%s source=%s",
                project_id, bool(value), source or "-")
    return policy_for(project_id)


def mark_im_project(project_id: str, *, source: str = "im",
                    force: bool = False) -> None:
    """Default a freshly created IM / WeChat project into the read-only档.

    Called by the WeChat / WeCom / IM entrances -- "created by an IM channel" is
    a fact knowable only there, so it is recorded there rather than guessed
    later from a project's name. Idempotent, and silent-safe: a policy file
    that cannot be written is logged and the project simply keeps the
    (unchanged) default.

    It is a **default, not a decision**: an explicit value already on record --
    an operator turning the档 off for one project through the API -- is left
    alone. These entrances call this on every inbound message, so a blind
    overwrite would silently undo that operator's choice a second later.
    ``force=True`` is for the deliberate re-tightening case.
    """
    if not (project_id or "").strip():
        return
    try:
        entry = get_store().entry(project_id)
        if not force and entry.get("read_only_data") is not None:
            logger.debug("DATA_GUARD_MARK_SKIPPED project=%s has an explicit "
                         "read_only_data=%s", project_id, entry.get("read_only_data"))
            return
        get_store().set(project_id, True, source=source or "im")
    except Exception:  # noqa: BLE001 - a policy write must not fail creation
        logger.warning("DATA_GUARD_MARK_FAILED project=%s source=%s",
                       project_id, source, exc_info=True)
        return
    logger.info("DATA_GUARD_MARKED_IM project=%s read_only_data=true source=%s",
                project_id, source or "im")


# ---------------------------------------------------------------------------
# The command screen
# ---------------------------------------------------------------------------

#: Database client executables we recognise. The stem (before ``.exe`` /
#: ``.cmd``) and the bare name both match, so ``/usr/bin/sqlite3`` and
#: ``C:\...\sqlcmd.exe`` are the same thing here.
DB_CLIENT_HEADS = frozenset({
    "sqlcmd", "osql", "isql", "bcp", "sqlite3", "sqlite", "sqldiff",
    "mysql", "mysqlsh", "mariadb", "mycli", "psql", "pgcli", "pg_dump",
    "psqlrc", "cockroach", "cqlsh", "sqlplus", "sqlplus64", "snowsql",
    "usql", "duckdb", "tsql", "mongo", "mongosh", "clickhouse-client",
    "clickhouse", "clickhouse-local", "redis-cli", "influx", "curl-sql",
    "invoke-sqlcmd", "invoke-sqlquery",
})

#: Markers that reveal a database client even when it is not the first token:
#: a PowerShell/cmd wrapper (``powershell -Command "Invoke-Sqlcmd ..."``), a
#: pipeline, or a fully-qualified path.
_DB_MARKER_RE = re.compile(
    r"(?<![A-Za-z0-9_-])(" + "|".join(
        re.escape(n) for n in sorted(DB_CLIENT_HEADS, key=len, reverse=True)
    ) + r")(?![A-Za-z0-9_-])", re.IGNORECASE)

#: Flags whose *value* is the statement to run, per client. A flag belongs to
#: a client (``sqlcmd -Q``, ``psql -c``, ``mysql -e``, ``mongosh --eval``), so
#: the map is per client rather than one union -- a union would read
#: ``mysql -f`` (``--force``) as psql's ``-f`` (a script file) and refuse a
#: perfectly good read. ``_DEFAULT_STATEMENT_FLAGS`` is the union, used only
#: for a client we do not have a row for (fail-closed: an unknown client still
#: gets its statements inspected).
_STATEMENT_FLAGS_BY_CLIENT: Dict[str, frozenset] = {
    "sqlcmd": frozenset({"-q", "-Q", "-query", "--query"}),
    "osql": frozenset({"-q", "-Q", "-query", "--query"}),
    "isql": frozenset({"-q", "-Q", "--query"}),
    "tsql": frozenset({"-Q", "-q", "--query"}),
    "mysql": frozenset({"-e", "--execute", "-execute"}),
    "mariadb": frozenset({"-e", "--execute", "-execute"}),
    "mycli": frozenset({"-e", "--execute"}),
    "cockroach": frozenset({"-e", "--execute"}),
    "psql": frozenset({"-c", "--command", "-command"}),
    "pgcli": frozenset({"-c", "--command"}),
    "usql": frozenset({"-c", "--command"}),
    "duckdb": frozenset({"-c", "--command"}),
    "clickhouse-client": frozenset({"-q", "--query", "-query"}),
    "clickhouse": frozenset({"-q", "--query", "-query"}),
    "cqlsh": frozenset({"-e", "--execute", "-execute"}),
    "snowsql": frozenset({"-q", "--query", "-query"}),
    "sqlplus": frozenset(), "sqlplus64": frozenset(),
    "sqlite": frozenset(), "sqlite3": frozenset(),
    "redis-cli": frozenset(),
    "mongo": frozenset({"--eval", "-eval"}),
    "mongosh": frozenset({"--eval", "-eval"}),
    "influx": frozenset({"-execute", "--execute", "-e"}),
    "invoke-sqlcmd": frozenset({"-query", "--query", "-q"}),
    "invoke-sqlquery": frozenset({"-query", "--query", "-q"}),
}

#: Flags whose *value* is a file of statements. A script is not something this
#: screen can read, so a read-only project refuses it outright (requirement:
#: unverifiable input is refused, not guessed at). Only the clients that really
#: have such a flag are listed: a client with a row that is empty has no script
#: flag at all, and the union is only the fallback for a client we have never
#: heard of.
_FILE_FLAGS_BY_CLIENT: Dict[str, frozenset] = {
    "sqlcmd": frozenset({"-i", "-input", "--input"}),
    "osql": frozenset({"-i", "-input", "--input"}),
    "isql": frozenset({"-i", "-input", "--input"}),
    "psql": frozenset({"-f", "--file", "-file"}),
    "cqlsh": frozenset({"-f", "--file"}),
    "invoke-sqlcmd": frozenset({"-inputfile", "-input", "--inputfile"}),
    # Known clients with no script flag: `-f` means `--force` to mysql, so a
    # union lookup here would refuse `mysql -f -e "SELECT 1"`. An empty row is
    # the honest answer.
    "mysql": frozenset(), "mariadb": frozenset(), "mycli": frozenset(),
    "clickhouse-client": frozenset(), "clickhouse": frozenset(),
    "clickhouse-local": frozenset(), "sqlite": frozenset(),
    "sqlite3": frozenset(), "tsql": frozenset(), "pgcli": frozenset(),
    "usql": frozenset(), "duckdb": frozenset(), "snowsql": frozenset(),
    "sqlplus": frozenset(), "sqlplus64": frozenset(), "cockroach": frozenset(),
    "redis-cli": frozenset(), "mongo": frozenset(), "mongosh": frozenset(),
    "influx": frozenset(), "sqldiff": frozenset(), "invoke-sqlquery": frozenset(),
}

#: PowerShell clients: their parameters are case-insensitive by definition
#: (``-Query`` == ``-query``), unlike the native CLIs where ``-Q`` and ``-q``
#: are two different switches.
_CASE_INSENSITIVE_FLAG_CLIENTS: frozenset = frozenset({
    "invoke-sqlcmd", "invoke-sqlquery",
})

#: Detection-only union for a client with no row above.
_DEFAULT_STATEMENT_FLAGS: frozenset = frozenset().union(
    *_STATEMENT_FLAGS_BY_CLIENT.values())
_DEFAULT_FILE_FLAGS: frozenset = frozenset().union(
    *_FILE_FLAGS_BY_CLIENT.values())

#: A positional argument that names a script we would have to read to judge.
_SCRIPT_SUFFIXES = (".sql", ".psql", ".cql", ".sqlplus", ".js", ".mongodb",
                    ".r", ".py")

#: Verbs a statement may *begin* with and still be considered read-only.
#:
#: * ``select``  -- the canonical read.
#: * ``with``    -- a CTE. Guarded separately: in PostgreSQL ``WITH t AS (...)
#:   DELETE ...`` is a *write*, so a ``WITH`` statement is only allowed when
#:   the statement's main verb (the first top-level verb after the CTE list)
#:   is itself a read verb.
#: * ``show`` / ``desc`` / ``describe`` -- catalog reads.
#: * ``explain`` -- a plan, not an execution. Guarded: ``EXPLAIN ANALYZE``
#:   *runs* the statement, and ``EXPLAIN UPDATE ...`` (MySQL 8 can execute)
#:   must therefore be judged on its inner statement, not on ``explain``.
#: * ``pragma``  -- SQLite. Only without ``=``: a read pragma is
#:   ``pragma table_info(t)``, while ``pragma journal_mode=WAL`` rewrites the
#:   database header. ``=`` is the write shape, so ``=`` refuses.
#: * ``use``     -- selects the default database. Session state, not data.
#: * ``values`` / ``table`` -- read shorthands (PostgreSQL).
#: * ``help``    -- client help text.
#: * ``\d...``   -- the psql describe family (``\\d`` / ``\\dt`` / ``\\l`` ...).
#:   Every other backslash meta-command -- ``\\copy``, ``\\i``, ``\\o`` -- is
#:   refused, because they read or write files.
SQL_READ_VERBS = frozenset({
    "select", "with", "show", "desc", "describe", "explain", "pragma",
    "use", "values", "table", "help", "print", "\\d", "\\dt", "\\di",
    "\\ds", "\\dv", "\\dm", "\\df", "\\dn", "\\du", "\\db", "\\dp", "\\dx",
    "\\l", "\\z", "\\conninfo",
})

#: Verbs that change data, schema or privileges. Named so the refusal can say
#: *what* it saw. ``analyze`` / ``vacuum`` / ``reindex`` / ``optimize`` /
#: ``repair`` rewrite statistics or the file itself, so they are here too.
SQL_WRITE_VERBS = frozenset({
    "insert", "update", "delete", "upsert", "merge", "replace", "truncate",
    "drop", "alter", "create", "rename", "grant", "revoke", "exec",
    "execute", "call", "do", "copy", "bulk", "load", "import", "attach",
    "detach", "vacuum", "reindex", "analyze", "optimize", "repair", "flush",
    "kill", "lock", "unlock", "set", "reset", "commit", "rollback", "begin",
    "start", "savepoint", "release", "install", "uninstall", "refresh",
    "backup", "restore", "declare", "delimiter", "source", "sp_", "xp_",
})

#: Redis subcommands that only read. Everything else (SET / DEL / FLUSHALL /
#: HMSET / CONFIG SET ...) is refused -- for Redis "data" and "session state"
#: are the same thing, so the whitelist is short on purpose.
REDIS_READ_SUBCOMMANDS = frozenset({
    "get", "mget", "strlen", "exists", "type", "ttl", "pttl", "keys",
    "scan", "hget", "hmget", "hgetall", "hlen", "hkeys", "hvals",
    "hexists", "llen", "lrange", "lindex", "smembers", "sismember",
    "scard", "srandmember", "zrange", "zscore", "zcard", "zrangebyscore",
    "dbsize", "info", "ping", "echo", "command", "memory", "client",
    "config", "object", "lolwut", "time", "randomkey", "dump", "georadius",
})

#: Mongo read methods (a write method anywhere in the payload refuses it).
_MONGO_READ_METHODS = frozenset({
    "find", "findone", "aggregate", "countdocuments", "count", "distinct",
    "getcollectionnames", "getcollectioninfos", "listdatabases",
    "listcollections", "stats", "explain", "getindexes", "estimateddocumentcount",
    "show", "dbstats", "collstats", "version", "getname", "commandstatus",
    "serverstatus", "buildinfo", "isdbgrid", "hellodb", "db",
})
#: Mongo methods that write. Checked first, so ``find().forEach`` style smuggling
#: and ``runCommand`` (which can do anything) are refused.
_MONGO_WRITE_METHODS = frozenset({
    "insert", "insertone", "insertmany", "update", "updateone", "updatemany",
    "replaceone", "delete", "deleteone", "deletemany", "remove", "drop",
    "dropdatabase", "dropcollection", "createindex", "dropindex",
    "createindexes", "createcollection", "create", "rename",
    "renamecollection", "save", "bulkwrite", "findandmodify", "findoneandupdate",
    "findoneanddelete", "findoneandreplace", "mapreduce", "runcommand",
    "eval", "set", "unset", "addtoset", "pull", "push", "inc", "pop",
    "renamecollection", "copydatabase", "clonecollection", "shutdown",
    "compact", "validate", "setdefaultreadpreference", "grantrolestouser",
    "createrole", "droprole", "createuser", "dropuser", "updateuser",
})


@dataclass(frozen=True)
class DbVerdict:
    """The screen's ruling for one command line.

    ``kind`` is ``"none"`` (not a database invocation -- the screen has no
    opinion), ``"read"`` (allowed), ``"write"`` (refused: a write verb) or
    ``"undecidable"`` (refused: the screen cannot prove it is a read).
    """

    kind: str
    reason: str = ""
    client: str = ""
    statement: str = ""

    @property
    def refused(self) -> bool:
        return self.kind in ("write", "undecidable")


def _tokens(command: str) -> List[str]:
    """Best-effort argv for ``command`` (never raises, never executes)."""
    try:
        from kairos.tools.terminal import _split_command

        tokens = list(_split_command(command))
        if tokens:
            return tokens
    except Exception:  # noqa: BLE001 - fall back to a local splitter
        logger.debug("data-guard: %r not splittable by the terminal helper; "
                     "using a local splitter", command[:80], exc_info=True)
    try:
        import shlex

        return shlex.split(command, posix=True)
    except (ValueError, TypeError):
        return command.split()


def _basename(token: str) -> str:
    name = token.replace("\\", "/").rsplit("/", 1)[-1]
    return name.lower()


def _client_of(command: str, tokens: List[str]) -> str:
    """Which database client (if any) this command line drives.

    Only two shapes count, deliberately:

    * the head *is* a client (``sqlcmd``, ``C:\\...\\sqlite3.exe``,
      ``/usr/bin/psql``) -- the stem is matched, so a suffix does not hide it;
    * the head is a shell/scripting **wrapper** (``powershell`` / ``pwsh`` /
      ``cmd`` / ``bash`` / ``sh``) and a client name appears in its arguments
      -- this is what catches
      ``powershell -Command "Invoke-Sqlcmd -Query '...'"``.

    A client name that merely appears *inside* a non-wrapper command is not
    treated as driving it: ``python -c "...'mysql'..."`` is a script, and this
    screen does not read scripts (see the module docstring -- that is a
    documented bypass, and guessing at it would refuse legitimate work). A
    wrapper's arguments, by contrast, really are the command line.
    """
    if tokens:
        head = _basename(tokens[0])
        # A wrapper's argument can arrive as one quoted blob
        # (``"Invoke-Sqlcmd -Query 'x'"``): the first word is then the real
        # head.
        if " " in head:
            head = head.split()[0]
        stem = head.split(".")[0]
        if head in DB_CLIENT_HEADS:
            return head
        if stem in DB_CLIENT_HEADS:
            return stem
        if stem in ("powershell", "pwsh", "cmd", "bash", "sh", "zsh"):
            match = _DB_MARKER_RE.search(command)
            if match:
                return match.group(1).lower()
    return ""


def _sql_verdict(statement: str) -> Tuple[str, str]:
    """``(kind, reason)`` for one SQL statement. Fail-closed on anything odd."""
    text = (statement or "").strip()
    if not text:
        return "undecidable", "an empty statement proves nothing"
    # Leading comments are noise, not the verb. A stray quote can survive
    # tokenisation (Windows argv does not treat `'` as a quote, so
    # ``-Query 'SELECT 1'`` can arrive as ``'SELECT``); the verb is still the
    # verb, so one quote is peeled rather than read as "not a statement".
    text = re.sub(r"^(?:--[^\n]*\n|/\*.*?\*/|\s)+", "", text,
                  flags=re.DOTALL).strip()
    text = text.lstrip("'\"` \t")
    if not text:
        return "undecidable", "the statement is only comments"
    first = re.match(r"([\\A-Za-z_][\w\\]*)", text)
    if not first:
        return "undecidable", (f"statement does not begin with a verb: "
                               f"{text[:40]!r}")
    verb = first.group(1).lower()

    if verb in ("sp_", "xp_") or verb.startswith("sp_") or verb.startswith("xp_"):
        return "write", (f"{verb} is a stored-procedure / extended-procedure "
                         f"call, which can write")
    if verb in SQL_WRITE_VERBS:
        return "write", f"{verb.upper()} is a write statement"
    if verb == "with":
        inner = _main_verb_after_cte(text)
        if inner in SQL_WRITE_VERBS or inner in ("insert", "update", "delete",
                                                 "merge"):
            return "write", (f"a WITH (...) {inner.upper()} statement writes "
                             f"(the CTE is the read part, the {inner.upper()} "
                             f"is not)")
        if inner not in ("select", "values", "table"):
            return "undecidable", (
                f"WITH statement whose main verb is {inner or 'unknown'!r} "
                f"-- cannot prove it only reads")
        return "read", ""
    if verb == "explain":
        rest = text[first.end():].strip()
        rest = re.sub(r"^(analyze|analyse|verbose|format\s*=\s*\w+|"
                      r"\([^)]*\))\s*", "", rest, flags=re.IGNORECASE).strip()
        if re.match(r"^(analyze|analyse)\b", text[first.end():].strip(),
                    flags=re.IGNORECASE):
            return "write", ("EXPLAIN ANALYZE executes the statement it "
                             "explains")
        inner_kind, inner_reason = _sql_verdict(rest) if rest else (
            "undecidable", "EXPLAIN without a statement")
        if inner_kind != "read":
            return "write" if inner_kind == "write" else "undecidable", (
                f"EXPLAIN {inner_reason}")
        return "read", ""
    if verb == "pragma":
        if "=" in text:
            return "write", ("PRAGMA with '=' changes a setting (e.g. "
                             "journal_mode=WAL rewrites the database header)")
        return "read", ""
    if verb in SQL_READ_VERBS:
        return "read", ""
    return "undecidable", (f"verb {verb.upper()!r} is not on the read-only "
                           f"whitelist")


def _main_verb_after_cte(text: str) -> str:
    """The first top-level verb after a ``WITH`` CTE list (paren-aware)."""
    depth = 0
    i = 4  # past "WITH"
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth = max(0, depth - 1)
        elif depth == 0 and (ch.isalpha() or ch == "_"):
            word = re.match(r"[A-Za-z_]\w*", text[i:])
            token = word.group(0).lower() if word else ""
            i += len(token)
            if token in ("select", "insert", "update", "delete", "merge",
                         "values", "table", "create", "replace", "call",
                         "do", "copy", "truncate", "drop", "alter"):
                return token
            continue
        i += 1
    return ""


def _strip_quotes(text: str) -> str:
    """Drop one layer of matching surrounding quotes."""
    t = (text or "").strip()
    if len(t) >= 2 and t[0] == t[-1] and t[0] in ("'", '"', "`"):
        return t[1:-1].strip()
    return t


def _looks_like_a_statement(fragment: str) -> bool:
    """Could this quoted fragment be a statement at all?

    A quoted argument may be a file path, a server name, a database name --
    judging those as statements refuses perfectly good reads with a nonsense
    reason ("verb 'C' ..."). A fragment that begins with a letter, ``_`` or a
    backslash meta-command and is not path-shaped is worth judging; anything
    else contributes nothing and is skipped (which, when nothing is left, means
    the command is undecidable and therefore refused).
    """
    text = (fragment or "").strip()
    if not text or not re.match(r"[A-Za-z_\\]", text):
        return False
    if re.search(r"[\\/]", text) and re.search(
            r"\.(db|sqlite3?|sql|js|json|csv|txt|psql|cql)\b", text, re.I):
        return False        # a path to a file, not a statement
    return True


def _split_statements(payload: str) -> List[str]:
    """Split a payload on ``;`` that is not inside a string or a comment."""
    out: List[str] = []
    buf: List[str] = []
    quote = ""
    i = 0
    n = len(payload)
    while i < n:
        ch = payload[i]
        if quote:
            buf.append(ch)
            if ch == quote:
                if i + 1 < n and payload[i + 1] == quote:  # doubled quote
                    buf.append(payload[i + 1])
                    i += 2
                    continue
                quote = ""
            i += 1
            continue
        if ch in ("'", '"', "`"):
            quote = ch
            buf.append(ch)
        elif ch == "-" and payload[i:i + 2] == "--":
            j = payload.find("\n", i)
            if j == -1:
                break
            i = j
            continue
        elif ch == ";":
            out.append("".join(buf))
            buf = []
        else:
            buf.append(ch)
        i += 1
    out.append("".join(buf))
    return [s for s in (x.strip() for x in out) if s]


def _mongo_verdict(payload: str) -> Tuple[str, str]:
    """``(kind, reason)`` for a mongosh / mongo payload (JS)."""
    text = (payload or "").strip()
    if not text:
        return "undecidable", "no mongosh expression to judge"
    low = text.lower()
    for bad in _MONGO_WRITE_METHODS:
        if re.search(r"(?<![\w$])" + re.escape(bad) + r"\s*\(", low):
            return "write", (f"mongosh method {bad}() writes "
                             f"(runCommand/eval can do anything, so they are "
                             f"refused too)")
    for ok in _MONGO_READ_METHODS:
        if re.search(r"(?<![\w$])" + re.escape(ok) + r"\s*[.(]", low):
            return "read", ""
    return "undecidable", ("no recognised read method (find / aggregate / "
                           "countDocuments / distinct ...) in the payload")


def _redis_verdict(payload: str) -> Tuple[str, str]:
    text = (payload or "").strip()
    if not text:
        return "undecidable", "no Redis subcommand to judge"
    # A subcommand may be spelled bare (``GET k``) or as a flag (``--scan``).
    verb = re.search(r"[A-Za-z][A-Za-z-]*", text)
    sub = verb.group(0).lower() if verb else ""
    if sub in REDIS_READ_SUBCOMMANDS:
        return "read", ""
    if not sub:
        return "undecidable", "no Redis subcommand to judge"
    return "write", f"Redis {sub.upper()} is not on the read-only whitelist"


def classify_sql_statement(payload: str) -> DbVerdict:
    """Judge a bare SQL payload (no client command line around it).

    ``classify_db_command`` judges a *command line*; this is the same whitelist
    applied to statements that arrive on their own -- what a tool like
    ``make_document`` is handed, or what a script has already extracted. Every
    statement in ``payload`` must be a read, so ``SELECT 1; DROP TABLE t`` is
    refused on its second statement.
    """
    statements = _split_statements(_strip_quotes(payload or ""))
    if not statements:
        return DbVerdict("undecidable", "no statement to judge")
    for statement in statements:
        kind, reason = _sql_verdict(statement)
        if kind != "read":
            return DbVerdict(kind, reason or "cannot prove this only reads",
                             statement=statement[:200])
    return DbVerdict("read", "", statement=statements[0][:200])


def classify_db_command(command: str, _depth: int = 0) -> DbVerdict:
    """Judge one command line that may drive a database client.

    Returns ``DbVerdict(kind="none")`` for anything that is not a database
    invocation, so a caller can use this as a pure predicate. Pure and
    side-effect free -- the logging lives in :func:`deny_reason_for_command`.

    A **wrapper** (``powershell -Command ...`` / ``cmd /c ...`` / ``bash -lc
    ...``) is unwrapped: each of its arguments that is itself a database
    invocation is judged, and the strictest ruling wins, so
    ``bash -lc 'psql -c "SELECT 1"'`` is a read while
    ``bash -lc 'psql -c "DROP TABLE t"'`` is refused. One level of unwrapping
    is enough because a nested wrapper still names the client somewhere, and a
    nested wrapper whose client cannot be found comes back ``undecidable``.
    """
    command = command or ""
    if not command.strip():
        return DbVerdict("none")
    tokens = _tokens(command)
    client = _client_of(command, tokens)
    if not client:
        return DbVerdict("none")

    # 0. A shell/scripting wrapper: unwrap and judge what it really runs.
    if _depth == 0 and tokens:
        stem = _basename(tokens[0]).split(".")[0]
        if stem in ("powershell", "pwsh", "cmd", "bash", "sh", "zsh"):
            inner: List[DbVerdict] = []
            candidates = list(tokens[1:])
            candidates += [m[1] for m in re.findall(
                r"""(['"])((?:\\.|(?!\1).)*)\1""", command)]
            candidates += [p.strip() for p in re.split(r"[|;&]+", command)]
            for cand in candidates:
                cand = (cand or "").strip()
                if not cand or len(cand) < 3:
                    continue
                # The wrapper's own line (and any nested wrapper) is not a
                # candidate: judging it again would re-enter this same branch
                # and come back "undecidable", out-voting the real answer.
                first_word = _basename(cand.split()[0]).split(".")[0] if cand else ""
                if first_word in ("powershell", "pwsh", "cmd", "bash", "sh",
                                  "zsh"):
                    continue
                sub = classify_db_command(cand, _depth + 1)
                if sub.kind != "none":
                    inner.append(sub)
            if inner:
                for pref in ("write", "undecidable", "read"):
                    for sub in inner:
                        if sub.kind == pref:
                            return sub
            return DbVerdict("undecidable",
                             ("a shell wrapper runs the database client but "
                              "its statement could not be read off the "
                              "command line"), client=client)

    # 1. bcp is a bulk *copy* in either direction; there is no read-only shape
    #    of it to verify, so a read-only project refuses it.
    if client == "bcp":
        return DbVerdict("write",
                         "bcp moves data in or out in bulk; it has no "
                         "read-only form this screen can prove",
                         client=client)

    # 2. A file of statements cannot be judged from the command line.
    stmt_flags = _STATEMENT_FLAGS_BY_CLIENT.get(client, _DEFAULT_STATEMENT_FLAGS)
    file_flags = _FILE_FLAGS_BY_CLIENT.get(client, _DEFAULT_FILE_FLAGS)
    loose = client in _CASE_INSENSITIVE_FLAG_CLIENTS

    def _is_flag(tok: str, flags: frozenset) -> bool:
        """Membership test for a flag token.

        Case matters for the native CLIs (sqlcmd's ``-Q`` and ``-q`` are two
        different switches, and ``-I`` is not ``-i``), so the raw token is used
        -- except for PowerShell clients, whose parameters are case-insensitive
        by definition, and for ``--long`` options, which are conventional.
        """
        if tok in flags:
            return True
        if loose and tok.lower() in flags:
            return True
        return tok.startswith("--") and tok.lower() in flags

    for tok in tokens[1:]:
        low = tok.lower()
        if _is_flag(tok, file_flags):
            return DbVerdict("undecidable",
                             f"{tok} feeds a script file whose contents are "
                             f"not visible on the command line",
                             client=client)
        if tok.startswith("@") and len(tok) > 1:
            return DbVerdict("undecidable",
                             f"{tok} is a script-file argument", client=client)
        if any(low.endswith(s) for s in _SCRIPT_SUFFIXES) and not low.startswith("-"):
            return DbVerdict("undecidable",
                             f"{tok} names a script file", client=client)
    if re.search(r"(?<![<>])<(?![<=])", command) or re.search(r"<<", command):
        return DbVerdict("undecidable",
                         "the command redirects a file into the client, so "
                         "the real statements are not on the command line",
                         client=client)

    # 3. The statement value(s): a statement flag wins, otherwise every quoted
    #    fragment on the line. If neither yields anything, we cannot prove the
    #    command is a read -- refuse (fail-closed).
    payloads: List[str] = []
    idx = 0
    while idx < len(tokens):
        tok = tokens[idx]
        if _is_flag(tok, stmt_flags):
            if idx + 1 < len(tokens):
                payloads.append(_strip_quotes(tokens[idx + 1]))
                idx += 2
                continue
            return DbVerdict("undecidable",
                             f"{tok} has no statement value", client=client)
        if "=" in tok and _is_flag(tok.split("=", 1)[0], stmt_flags):
            payloads.append(_strip_quotes(tok.split("=", 1)[1]))
        idx += 1
    if not payloads:
        # No statement flag: the statement is positional. For the SQLite CLI
        # that is `sqlite3 FILE [SQL]`, so the *first* positional is the
        # database file and everything after it is the statement -- taking the
        # first quoted fragment instead would read the FILE PATH as the
        # statement ("verb 'C' is not on the read-only whitelist").
        if client in ("sqlite", "sqlite3"):
            positionals = [t for t in tokens[1:] if not t.startswith("-")]
            if len(positionals) > 1:
                payloads = positionals[1:]
            else:
                return DbVerdict(
                    "undecidable",
                    "sqlite3 with no statement argument: pass an explicit "
                    "read-only statement (e.g. sqlite3 file.db \"SELECT ...\")",
                    client=client)
        else:
            payloads = [m[1] for m in re.findall(
                r"""(['"])((?:\\.|(?!\1).)*)\1""", command)]
            # A quoted fragment that is really a path (`"C:\x\a.db"`) is not a
            # statement: judge the fragments that could be one.
            payloads = [p for p in payloads if _looks_like_a_statement(p)]
    payloads = [p for p in payloads if p and p.strip()]

    # 3b. mongosh / mongo: judge the JS payload.
    if client in ("mongo", "mongosh"):
        if not payloads:
            return DbVerdict("undecidable",
                             "mongosh with no --eval payload", client=client)
        kinds = [_mongo_verdict(p) for p in payloads]
    elif client == "redis-cli":
        joined = " ".join(payloads) if payloads else " ".join(tokens[1:])
        kinds = [_redis_verdict(joined)]
    else:
        statements: List[str] = []
        for payload in payloads:
            statements.extend(_split_statements(payload))
        if not statements:
            return DbVerdict("undecidable",
                             "no statement found on the command line",
                             client=client)
        kinds = [_sql_verdict(s) for s in statements]

    for kind, reason in kinds:
        if kind != "read":
            return DbVerdict(kind, reason or "cannot prove this only reads",
                             client=client,
                             statement=(payloads[0][:200] if payloads else ""))
    return DbVerdict("read", "", client=client,
                     statement=(payloads[0][:200] if payloads else ""))


_CRED_FLAG_RE = re.compile(
    r"(?<![\w-])((?:-p|--password|-P|--passwd|-w|--pass)\b\s*)(\S+)",
    re.IGNORECASE)


def redact_command(command: str) -> str:
    """Mask a password-looking flag value before anything is logged."""
    return _CRED_FLAG_RE.sub(lambda m: m.group(1) + "«redacted»",
                             command or "")


def redact_for_reporting(text: Any) -> str:
    """General credential redaction for anything persisted or published.

    ``redact_command`` only masks ``-p VALUE`` / ``--password VALUE`` flags.
    A tool call or a terminal result can also carry ``token=…``,
    ``api_key=…``, bearer tokens and provider keys; those must not reach the
    message bus (which persists to the chat DB) or a ``ToolResult.metadata``
    dict that is stored in a checkpoint. The canonical pattern list lives in
    :mod:`kairos.sentinel`, so there is exactly one place to extend it. The
    import is lazy and guarded: a trimmed install without the sentinel still
    gets the flag-form masking instead of leaking everything.

    Fail-closed in spirit: on *any* import/redaction failure we fall back to
    ``redact_command`` rather than returning the original text unredacted.
    """
    value = "" if text is None else str(text)
    if not value:
        return ""
    try:
        from kairos.sentinel import redact as _sentinel_redact

        return _sentinel_redact(value)
    except Exception:  # noqa: BLE001 - a guard failure must not leak the text
        logger.debug("sentinel redactor unavailable; using flag-only masking",
                     exc_info=True)
        return redact_command(value)


def deny_reason_for_command(command: str, project_id: str = "") -> Optional[str]:
    """``None`` to allow, or the refusal reason a tool should surface.

    Silent (and cheap) for every project that is not a data read-only one, and
    for every command that is not a database invocation -- so an ordinary
    ``ls`` costs one dictionary lookup and no log line. Every *decision about a
    database command* is logged with a stable marker (``DATA_GUARD_ALLOW`` /
    ``DATA_GUARD_DENY``) that can be grepped.
    """
    pid = (project_id or "").strip() or current_project()
    if not is_data_read_only(pid):
        return None
    verdict = classify_db_command(command)
    if verdict.kind == "none":
        return None
    safe = redact_command(command)[:300]
    if verdict.kind == "read":
        logger.info(
            "DATA_GUARD_ALLOW project=%s client=%s statement=%r command=%r",
            pid or "-", verdict.client, verdict.statement, safe)
        return None
    logger.warning(
        "DATA_GUARD_DENY project=%s client=%s kind=%s reason=%s command=%r",
        pid or "-", verdict.client, verdict.kind, verdict.reason, safe)
    return (
        f"refused by the project's read-only data policy "
        f"(read_only_data=true): {verdict.reason}. "
        f"Only statements that begin with a read verb (SELECT / WITH…SELECT / "
        f"SHOW / DESC / EXPLAIN / PRAGMA without '=' / USE) may be sent to a "
        f"database from this project. Query the data instead, or ask the "
        f"operator for a project without the read-only data policy "
        f"[gate=data-read-only client={verdict.client or 'unknown'} "
        f"kind={verdict.kind}]"
    )


# ---------------------------------------------------------------------------
# P0-5: a standalone argument screen for every tool (not wired here)
# ---------------------------------------------------------------------------

#: Argument keys whose value is executable / pasteable text worth screening.
#: ``content`` is included so ``multi_edit``'s ``edits=[{content: ...}]`` is
#: reached; ``code`` / ``command`` / ``script`` cover the interpreter and
#: shell tools. Other keys (a path, a flag, a boolean) carry no executable
#: text and are left alone.
_SCREEN_KEYS = frozenset({
    "code", "command", "script", "content", "text", "payload",
})


def _screen_values(node: Any, out: List[str], _depth: int = 0) -> None:
    """Collect executable-text values anywhere inside ``node``.

    Recurses through dicts and lists so a nested ``edits[].content`` is not
    lost. No truncation: the caller must judge the whole value.
    """
    if _depth > 8:
        return
    if isinstance(node, str):
        out.append(node)
    elif isinstance(node, dict):
        for key, value in node.items():
            if str(key).strip().lower() in _SCREEN_KEYS:
                _screen_values(value, out, _depth + 1)
            elif isinstance(value, (dict, list, tuple)):
                _screen_values(value, out, _depth + 1)
    elif isinstance(node, (list, tuple)):
        for item in node:
            _screen_values(item, out, _depth + 1)


def screen_tool_arguments(tool_name: str, args: dict) -> Optional[str]:
    """Return a refusal reason for ``args``, or ``None`` when they may proceed.

    P0-5: a directly-callable screen over the fields that carry executable
    text (``code`` / ``command`` / ``script`` / ``edits[].content``). Each
    value is passed through the existing :func:`deny_reason_for_command`
    logic (the project's read-only-data command screen); the first refusal is
    returned, prefixed with the tool name. When no data read-only policy is
    in force the screen is a cheap no-op, exactly like the command screen it
    reuses.

    Deliberately NOT wired into the orchestrator here: that call site is owned
    by the main task. This function is the ready-to-use hook it will call.
    """
    if not isinstance(args, dict):
        return None
    values: List[str] = []
    _screen_values(args, values)
    for value in values:
        if not isinstance(value, str) or not value.strip():
            continue
        reason = deny_reason_for_command(value)
        if reason is not None:
            return f"{tool_name}: {reason}"
    return None


__all__ = [
    "DATA_POLICY_FILE",
    "POLICY_ENV",
    "DB_CLIENT_HEADS",
    "SQL_READ_VERBS",
    "SQL_WRITE_VERBS",
    "DbVerdict",
    "ProjectDataPolicyStore",
    "classify_db_command",
    "classify_sql_statement",
    "current_project",
    "data_dir",
    "deny_reason_for_command",
    "env_forced_read_only",
    "get_store",
    "is_data_read_only",
    "mark_im_project",
    "policy_for",
    "policy_path",
    "redact_command",
    "redact_for_reporting",
    "reset_store",
    "screen_tool_arguments",
    "set_read_only_data",
    "use_project",
]
