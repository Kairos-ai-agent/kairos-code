"""Project-level **read scope**: how far outside its workspace a project may *read*.

The requirement, verbatim from the user: a WeChat / IM chatbot must be able to
read data that lives **outside** its own workspace (``D:\\sg_erp``, ``D:\\U8SOFT``
-- an ERP data directory, an exported spreadsheet), and that permission must not
turn into "the bot may write anywhere", and must not be reachable *only* through
the blunt global ``fullAccess`` switch.

Why this is a separate module from :mod:`kairos.data_guard`
-----------------------------------------------------------
``data_guard`` answers "may this project *change a database*?" (the read-only
data档).  This module answers a different question: "how far may this project's
*readers* look?"  They are deliberately independent knobs:

* ``read_only_data``   -- *tightens* the outside world (no database write);
* ``read scope``       -- *widens* the read path only (writes are untouched).

The two never share a file or a field, so neither can silently change the
other's meaning.  Storage copies ``data_guard``'s shape on purpose (an additive
JSON sidecar, atomic read-modify-write, mtime-cached, never a schema change),
because that pattern is already reviewed and proven in this repository.

What this module can and cannot do -- read this before believing more
--------------------------------------------------------------------
It grants **readers** a wider reach.  It grants **writers nothing**: every write
tool keeps the project workspace as its only root (see
:func:`kairos.tools.base.resolve_within_root`, which takes the caller's intent
and only consults this module for ``intent="read"``).  So the blast radius of a
mistake here is "the bot read a file it could see anyway", never "the bot
changed a file it should not have".

It is also **not** a confidentiality boundary for arbitrary files: a project
that may read ``D:\\sg_erp`` may read every readable data file under it.  What
it *is*: a refusal to hand over the machine's **credential stores**.  A read of
``.ssh/id_rsa``, ``.aws/credentials``, ``.netrc``, ``.kube/config``,
``.docker/config.json``, ``*.kdbx`` and friends is refused even when the scope
says ``roots=["*"]``, because "this bot may read my data directories" was never
"this bot may read my private keys" -- and a stranger talks to the IM bot.  The
deny list reuses ``kairos.sentinel.CREDENTIAL_PATH_MARKERS`` (one list, one
place to review) and is *narrow on purpose*: ``.env.example``, ``config.json``,
``data.csv`` and ``.ssh/known_hosts`` stay readable, because a deny list that
eats the data files the bot exists to read is worse than the hole it closes.
Every refusal is logged with the marker that matched
(``READ_SCOPE_DENY ... reason=credential-path marker=<marker>``), so "why did
the bot refuse my file" has an answer.

Tiers, in evaluation order, for a read of ``target`` from project ``P``:
1. ``target`` inside ``P``'s workspace -- not this module's business (the fence
   passes it before consulting us);
2. the process is in full access (``KAIROS_FULL_ACCESS`` / ``settings.json``) --
   also not this module's business, full access already allows everything;
3. ``P`` has an explicit entry in the sidecar file -- that entry decides,
   including an explicit *off* (an operator's opt-out always wins);
4. otherwise the process default from ``KAIROS_READ_ROOTS`` (``*`` = every
   external path, or an ``os.pathsep``-separated root list) -- "this whole
   machine's Kairos may read these";
5. otherwise: off.  A project predating this module -- i.e. every project that
   is not an IM conversation -- behaves **exactly** as it did before.
"""
from __future__ import annotations

import json
import logging
import os
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from kairos.data_guard import current_project

logger = logging.getLogger("kairos.read_scope")

#: File name of the sidecar store, inside the data directory.
SCOPE_FILE = "project_read_scope.json"

#: Process-wide default for projects with no explicit entry.  ``*`` means
#: "every external path"; otherwise a list of roots separated by
#: :data:`os.pathsep` (``;`` on Windows).  Unset = external reads are off.
ENV_ROOTS = "KAIROS_READ_ROOTS"

#: The value meaning "every path outside the workspace".
ALL_ROOTS = "*"

_TRUTHY = {"1", "true", "yes", "on"}


# ---------------------------------------------------------------------------
# The credential deny list
# ---------------------------------------------------------------------------

#: Path markers that mean "this is a credential store, never offer it to a bot".
#:
#: The list is :data:`kairos.sentinel.CREDENTIAL_PATH_MARKERS` -- the same
#: markers the sentinel already refuses to *read privately* -- imported lazily
#: so this module stays importable in a trimmed install and so the two lists can
#: never drift.  The fallback below is used **only** when that import fails, and
#: it is a copy, not a different policy.
_CREDENTIAL_MARKERS_FALLBACK: Tuple[str, ...] = (
    ".ssh/id_rsa", ".ssh/id_dsa", ".ssh/id_ecdsa", ".ssh/id_ed25519",
    ".ssh/identity", "id_rsa", "id_ed25519", ".aws/credentials", ".aws/config",
    ".netrc", "_netrc", ".git-credentials", ".docker/config.json",
    ".kube/config", ".npmrc", ".pypirc", "keystore.jks", ".kdbx",
    ".gnupg/", "secring.gpg", "service-account.json",
    "credentials.json", "secrets.json",
)

#: Extra markers this module adds on top of the sentinel's list.  Kept separate
#: so it is obvious what the read scope widened the deny list by.
_EXTRA_CREDENTIAL_MARKERS: Tuple[str, ...] = (
    ".p12", ".pfx",          # client-certificate bundles (private key inside)
    ".keystore",             # android signing store
    "id_dsa", "id_ecdsa",
    ".terraform/credentials", ".ansible/vault",
    ".config/gh/hosts.yml",  # gh CLI OAuth token
)

#: ``.env`` is a credential store; its documented *samples* are not.  The
#: suffix check below keeps ``.env.example`` readable, which is the difference
#: between a useful deny list and one that gets switched off in frustration.
_ENV_SAMPLE_SUFFIXES: Tuple[str, ...] = (
    ".example", ".sample", ".template", ".dist", ".defaults",
)

_markers_cache: Optional[Tuple[str, ...]] = None


def credential_markers() -> Tuple[str, ...]:
    """The markers in force: the sentinel's list plus this module's extras."""
    global _markers_cache
    if _markers_cache is None:
        try:
            from kairos.sentinel import CREDENTIAL_PATH_MARKERS as _shared

            base = tuple(_shared)
        except Exception:  # noqa: BLE001 - see the docstring: logged, not hidden
            logger.warning(
                "READ_SCOPE_MARKERS_FALLBACK kairos.sentinel unavailable; "
                "using the read scope's own copy of the credential markers",
                exc_info=True)
            base = _CREDENTIAL_MARKERS_FALLBACK
        _markers_cache = base + _EXTRA_CREDENTIAL_MARKERS
    return _markers_cache


def credential_deny_reason(target: Any) -> Optional[str]:
    """The marker that makes ``target`` a credential store, else ``None``.

    Matching is on the **path string**, lowercased with ``\\`` folded to ``/``,
    so it works on a path that does not exist yet (a read of a missing key file
    is still a read of a key file) and on either separator.  The basename is
    checked for the ``.env`` family separately, because ``.env`` is a credential
    store while ``.env.example`` is documentation.

    A ``None`` answer means "not a credential store" -- never "checked and
    safe to read"; the scope still decides that.
    """
    if target is None:
        return None
    try:
        folded = str(target).replace("\\", "/").lower()
    except Exception:  # noqa: BLE001 - a path-like object that will not stringify
        logger.warning("READ_SCOPE_MARKER_UNCHECKABLE target=%r (treated as "
                       "not a credential store)", target, exc_info=True)
        return None
    name = folded.rsplit("/", 1)[-1]
    if name == ".env" or (name.startswith(".env.")
                          and not name.endswith(_ENV_SAMPLE_SUFFIXES)):
        return ".env"
    for marker in credential_markers():
        if marker.lower() in folded:
            return marker
    return None


def is_credential_path(target: Any) -> bool:
    """``True`` when ``target`` is a credential store (see the deny list)."""
    return credential_deny_reason(target) is not None



# ---------------------------------------------------------------------------
# The store
# ---------------------------------------------------------------------------


def data_dir() -> Path:
    """The data directory -- the *same* one every other sidecar uses.

    Imported from :mod:`kairos.data_guard` rather than re-derived, so the read
    scope can never disagree with the data档 about where "the data directory" is.
    """
    from kairos import data_guard

    return data_guard.data_dir()


def scope_path() -> Path:
    return data_dir() / SCOPE_FILE


class ProjectReadScopeStore:
    """Per-project read scope, persisted as one JSON sidecar file.

    Shape on disk (additive; unknown keys are preserved)::

        {"version": 1,
         "projects": {"<project_id>": {"read_external": true,
                                       "roots": ["D:\\\\sg_erp", "*"],
                                       "source": "weixin",
                                       "updated_at": 1712.0}}}

    Every write is a full read-modify-write followed by an atomic
    ``os.replace``, so a crash can never leave a half-written policy file and
    writing the same scope twice is a no-op.
    """

    def __init__(self, path: Optional[Path] = None) -> None:
        self._path = Path(path) if path is not None else scope_path()
        self._lock = threading.RLock()
        self._cache: Optional[Tuple[float, dict]] = None

    @property
    def path(self) -> Path:
        return self._path

    # -- file I/O -------------------------------------------------------

    def _load(self) -> dict:
        """The parsed file (cached by mtime).

        Never raises: a broken file reads as "no scopes" and is *reported*, not
        swallowed (the safe answer is the narrow one).
        """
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
            logger.warning(
                "READ_SCOPE_UNREADABLE path=%s error=%s "
                "(treating every project as read_external=false)",
                self._path, exc)
            raw = {}
        if not isinstance(raw, dict):
            raw = {}
        if not isinstance(raw.get("projects"), dict):
            raw = {**raw, "projects": {}}
        self._cache = (stat.st_mtime, raw)
        return raw

    def _save(self, data: dict) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(data, indent=2, ensure_ascii=False)
        fd, tmp = tempfile.mkstemp(prefix=".read-scope-", dir=str(self._path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(payload)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, self._path)
        except OSError as exc:
            try:
                os.unlink(tmp)
            except OSError:
                logger.debug("read scope: could not remove %s", tmp, exc_info=True)
            logger.warning("READ_SCOPE_UNWRITABLE path=%s error=%s",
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

    def stored(self, project_id: str) -> Optional[dict]:
        """The persisted entry, or ``None`` when the project has none."""
        entry = self.entry(project_id)
        if "read_external" not in entry:
            return None
        return entry

    def set(self, project_id: str, *, read_external: bool,
            roots: Optional[Any] = None, source: str = "") -> dict:
        """Idempotently write one project's scope."""
        pid = (project_id or "").strip()
        if not pid:
            raise ValueError("project_id must not be empty")
        normalized = normalize_roots(roots if roots is not None else [])
        if not read_external:
            # A disabled scope carries no roots: keeping stale paths around
            # would make re-enabling it silently reuse an old, forgotten list.
            normalized = ()
        with self._lock:
            data = self._load()
            projects = dict(data.get("projects") or {})
            entry = dict(projects.get(pid) or {})
            entry["read_external"] = bool(read_external)
            entry["roots"] = list(normalized)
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


_store: Optional[ProjectReadScopeStore] = None
_store_lock = threading.Lock()


def get_store() -> ProjectReadScopeStore:
    global _store
    if _store is None:
        with _store_lock:
            if _store is None:
                _store = ProjectReadScopeStore()
    return _store


def reset_store() -> None:
    """Forget the cached store (tests after redirecting the data dir)."""
    global _store
    _store = None


# ---------------------------------------------------------------------------
# Roots: parsing and matching
# ---------------------------------------------------------------------------


def normalize_roots(value: Any) -> Tuple[str, ...]:
    """Coerce a roots value into a normalized tuple.

    Accepts ``None`` / ``[]`` (no roots), a single string (``"D:\\\\erp"`` or
    ``"*"``), or an iterable of strings.  ``""`` entries are dropped.  ``*``
    anywhere collapses the whole thing to ``("*",)`` -- "all" is not a list
    entry to mix with paths, it is the answer.
    """
    if value is None:
        return ()
    if isinstance(value, str):
        items: List[Any] = [value]
    elif isinstance(value, (list, tuple, set, frozenset)):
        items = list(value)
    else:
        raise ValueError("roots must be a path, a list of paths, or '*'")
    out: List[str] = []
    for item in items:
        raw = str(item or "").strip()
        if not raw:
            continue
        if raw == ALL_ROOTS:
            return (ALL_ROOTS,)
        try:
            resolved = str(Path(raw).expanduser().resolve())
        except (OSError, RuntimeError, ValueError) as exc:
            logger.warning("READ_SCOPE_BAD_ROOT root=%r error=%s (ignored)",
                           raw, exc)
            continue
        if resolved not in out:
            out.append(resolved)
    return tuple(out)


def env_roots() -> Optional[Tuple[str, ...]]:
    """The ``KAIROS_READ_ROOTS`` process default, or ``None`` when unset."""
    raw = os.environ.get(ENV_ROOTS, "").strip()
    if not raw:
        return None
    if raw.strip() == ALL_ROOTS:
        return (ALL_ROOTS,)
    parts = [p for p in raw.split(os.pathsep) if p.strip()]
    return normalize_roots(parts)


def is_within(target: Path, root: Path) -> bool:
    """Is ``target`` inside ``root`` (or equal to it)?

    ``Path.relative_to`` is case-sensitive, which on Windows would make
    ``C:\\SG_ERP\\x.csv`` "outside" a configured ``c:\\sg_erp`` -- a refusal for
    a path the operator plainly meant to allow.  The fallback therefore compares
    ``os.path.normcase``-ed strings, with the separator required so ``C:\\foo``
    never matches ``C:\\foobar``.
    """
    try:
        target.relative_to(root)
        return True
    except ValueError:
        # Not under the root by ``relative_to`` -- on Windows that can be a
        # pure case difference, so fall through to the normcase comparison
        # rather than refusing a path the operator plainly meant to allow.
        logger.debug("read scope: %s not relative to %s; comparing by "
                     "normcase", target, root)
    try:
        t = os.path.normcase(str(target))
        r = os.path.normcase(str(root)).rstrip("\\/")
        return t == r or t.startswith(r + os.sep) or t.startswith(r + "/")
    except (OSError, ValueError):
        return False


# ---------------------------------------------------------------------------
# The resolved scope
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ReadScope:
    """One project's effective read scope."""

    project_id: str = ""
    enabled: bool = False
    all_paths: bool = False
    roots: Tuple[str, ...] = ()
    source: str = ""
    explicit: bool = False
    forced_by_env: bool = False

    def as_dict(self) -> dict:
        return {
            "project_id": self.project_id,
            "read_external": self.enabled,
            "roots": [ALL_ROOTS] if self.all_paths else list(self.roots),
            "all_paths": self.all_paths,
            "explicit": self.explicit,
            "source": self.source,
            "forced_by_env": self.forced_by_env,
        }


_OFF = ReadScope()


def read_scope_for(project_id: str = "") -> ReadScope:
    """Resolve the effective scope for ``project_id`` (or the bound project).

    Deterministic and total: an unknown project, an empty id, an unreadable
    store and an unset environment all answer "off".
    """
    pid = (project_id or "").strip() or current_project()
    try:
        entry = get_store().stored(pid) if pid else None
    except Exception:  # noqa: BLE001 - a policy read must never break a read
        logger.warning("READ_SCOPE_LOOKUP_FAILED project=%s (treating as off)",
                       pid or "-", exc_info=True)
        return ReadScope(project_id=pid)
    if entry is not None:
        try:
            roots = normalize_roots(entry.get("roots"))
        except (ValueError, TypeError) as exc:
            logger.warning("READ_SCOPE_BAD_ENTRY project=%s error=%s",
                           pid, exc)
            roots = ()
        enabled = bool(entry.get("read_external"))
        all_paths = ALL_ROOTS in roots
        return ReadScope(
            project_id=pid, enabled=enabled, all_paths=all_paths,
            roots=() if all_paths else roots,
            source=str(entry.get("source") or ""), explicit=True,
            forced_by_env=False,
        )
    env = env_roots()
    if env is not None:
        all_paths = ALL_ROOTS in env
        return ReadScope(
            project_id=pid, enabled=True, all_paths=all_paths,
            roots=() if all_paths else env, source=f"env:{ENV_ROOTS}",
            explicit=False, forced_by_env=True,
        )
    return ReadScope(project_id=pid)


def allows_read(target: Any, project_id: str = "") -> bool:
    """May the acting project read ``target`` (an absolute, resolved path)?

    Called **only** for a path that already failed the workspace fence, so every
    decision logged here is a real crossing of the project boundary -- the
    greppable ``READ_SCOPE_ALLOW`` / ``READ_SCOPE_DENY`` lines an operator can
    audit.  In-workspace reads never reach this function and are never logged.
    """
    scope = read_scope_for(project_id)
    path = Path(str(target))
    # The credential deny list is unconditional, and checked *before* the
    # scope: "read any external path" was never "read my private key", and a
    # reason of "no entry and KAIROS_READ_ROOTS is unset" would send an
    # operator looking in the wrong place.  Only the crossing of the project
    # boundary reaches this function, so an in-workspace ``.env`` is untouched.
    marker = credential_deny_reason(path)
    if marker is not None:
        logger.warning(
            "READ_SCOPE_DENY project=%s target=%s reason=credential-path "
            "marker=%s", scope.project_id or "-", path, marker)
        return False
    if not scope.enabled:
        logger.info(
            "READ_SCOPE_DENY project=%s target=%s reason=%s",
            scope.project_id or "-", path,
            ("no entry and %s is unset" % ENV_ROOTS) if not scope.explicit
            else "read_external=false")
        return False
    if scope.all_paths:
        logger.info("READ_SCOPE_ALLOW project=%s target=%s reason=%s",
                    scope.project_id or "-", path,
                    ("all external paths (env)" if scope.forced_by_env
                     else "all external paths"))
        return True
    for root in scope.roots:
        if is_within(path, Path(root)):
            logger.info(
                "READ_SCOPE_ALLOW project=%s target=%s root=%s reason=%s",
                scope.project_id or "-", path, root,
                ("configured root (env)" if scope.forced_by_env
                 else "configured root"))
            return True
    logger.warning(
        "READ_SCOPE_DENY project=%s target=%s reason=not-under-configured-roots "
        "roots=%s", scope.project_id or "-", path, list(scope.roots))
    return False


# ---------------------------------------------------------------------------
# Setting the policy
# ---------------------------------------------------------------------------


def set_read_scope(project_id: str, *, read_external: bool,
                   roots: Optional[Any] = None, source: str = "api") -> dict:
    """Persist a project's read scope; return the API's view of it."""
    get_store().set(project_id, read_external=bool(read_external),
                    roots=roots, source=source)
    scope = read_scope_for(project_id)
    logger.info(
        "READ_SCOPE_SET project=%s read_external=%s roots=%s source=%s",
        project_id, scope.enabled,
        (ALL_ROOTS if scope.all_paths else list(scope.roots)), source or "-")
    return scope_view(project_id)


def scope_view(project_id: str) -> dict:
    """The API's view: effective switch, stored value, its origin.

    A ``dict`` (the wire shape), deliberately *not* the :class:`ReadScope` the
    fence consults -- ``read_scope_for`` is the one for decisions.
    """
    entry = get_store().entry(project_id)
    scope = read_scope_for(project_id)
    return {
        **scope.as_dict(),
        "stored": (None if entry.get("read_external") is None
                   else bool(entry.get("read_external"))),
        "stored_roots": list(normalize_roots(entry.get("roots"))),
    }


def mark_im_project(project_id: str, *, source: str = "im",
                    force: bool = False) -> None:
    """Default a freshly created IM / WeChat project to "may read outside".

    The counterpart of :func:`kairos.data_guard.mark_im_project`: the same
    entrances (WeChat / WeCom / IM) call both, because "this conversation was
    created by an IM channel" is a fact only those entrances know.  The default
    here is ``read_external=True, roots=["*"]`` -- the bot may read any data
    directory on the machine, and may still write only inside its workspace.

    Why ``*`` rather than a guessed list of directories: an IM bot is asked
    about whatever data its owner points it at (``D:\\sg_erp`` today,
    ``D:\\U8SOFT`` tomorrow), and a guessed list would fail exactly the way the
    user reported -- "the bot cannot see my data and nobody can say why".  A
    narrower list is one API call away (``PUT /api/projects/{id}/read_scope``),
    and the write path is unaffected either way.

    It is a **default, not a decision**: an explicit value already on record --
    an operator turning it off for one project -- is left alone.  The entrances
    call this on every inbound message, so a blind overwrite would silently undo
    that operator's choice a second later.  ``force=True`` re-tightens
    deliberately.
    """
    if not (project_id or "").strip():
        return
    try:
        entry = get_store().entry(project_id)
        if not force and entry.get("read_external") is not None:
            logger.debug("READ_SCOPE_MARK_SKIPPED project=%s has an explicit "
                         "read_external=%s", project_id,
                         entry.get("read_external"))
            return
        get_store().set(project_id, read_external=True, roots=[ALL_ROOTS],
                        source=source or "im")
    except Exception:  # noqa: BLE001 - a policy write must not fail creation
        logger.warning("READ_SCOPE_MARK_FAILED project=%s source=%s",
                       project_id, source, exc_info=True)
        return
    logger.info("READ_SCOPE_MARKED_IM project=%s read_external=true roots=[%s] "
                "source=%s", project_id, ALL_ROOTS, source or "im")


__all__ = [
    "ALL_ROOTS",
    "ENV_ROOTS",
    "SCOPE_FILE",
    "ProjectReadScopeStore",
    "ReadScope",
    "allows_read",
    "credential_deny_reason",
    "credential_markers",
    "data_dir",
    "env_roots",
    "get_store",
    "is_credential_path",
    "is_within",
    "mark_im_project",
    "normalize_roots",
    "read_scope_for",
    "reset_store",
    "scope_view",
    "scope_path",
    "set_read_scope",
]
