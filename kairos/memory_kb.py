"""Cognee-style 4-op memory layer for Kairos — the single memory store.

Exposes the four atomic memory operations from
``topoteretes/cognee`` (Apache 2.0, 27K stars):

    remember(key, value, scope="project", tags=())
    recall(query, scope="project", limit=10)
    forget(key, scope="project")
    improve(key, feedback, scope="project")

Storage is local-first. The canonical store is **per project**:
``<project_dir>/.kairos/memory_kb.json`` — the location the agent reads,
so a memory written for a project is one the agent can recall. When no
project directory is available (e.g. a project-less API call) the resolver
falls back to the documented default ``<data_dir>/memory/kb.json`` and the
caller logs why. Stores written before the paths were unified
(``<data_dir>/memory_kb.json`` and ``<data_dir>/memory/kb.json``) are read
read-only when the canonical store does not exist yet — never migrated,
moved or deleted.
The four operations are atomic per call, and the file is rewritten
on every mutation with a `.tmp` + `os.replace` rename so a crash
mid-write doesn't corrupt prior state.

This is the one memory store the live path uses. Earlier prototypes
(``kairos.memory_hierarchy`` and the ``kairos.memory_4op`` dispatcher)
were removed so there is a single implementation to reason about. The
``MemoryKB`` class is the seam a future round can swap for graphiti /
cognee without changing the public API.
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

logger = logging.getLogger(__name__)

VALID_SCOPES = ("user", "project", "session")


# --- storage-path resolution (the single source of truth) -----------------

def _data_dir() -> Path:
    """The dev/prod data directory (``KAIROS_DATA_DIR`` or repo default)."""
    return Path(os.environ.get(
        "KAIROS_DATA_DIR",
        Path(__file__).resolve().parent.parent / "data",
    ))


def project_storage_path(project_dir) -> Path:
    """Canonical per-project store: ``<project_dir>/.kairos/memory_kb.json``.

    ``.kairos/`` is the repo's existing per-project convention (skills,
    checkpoints, harness) and the exact path ``kairos/agents/base.py``
    reads, so every write path must resolve here for the agent to see it.
    """
    return Path(project_dir) / ".kairos" / "memory_kb.json"


def default_storage_path() -> Path:
    """The documented default store: ``<data_dir>/memory/kb.json``.

    Used only when no project directory is available; the caller must log
    the fallback so it is never silent."""
    return _data_dir() / "memory" / "kb.json"


def legacy_storage_paths() -> List[Path]:
    """Pre-fix store locations, READ-ONLY compatibility fallback.

    Returned in preference order. These files are only ever read (when the
    canonical store does not exist yet); they are never written, migrated,
    moved or deleted."""
    data = _data_dir()
    return [data / "memory_kb.json", data / "memory" / "kb.json"]


def resolve_storage_path(*, project_dir=None) -> Path:
    """The one place a MemoryKB storage path is decided.

    Prefer the per-project location; fall back to the documented default
    only when no project directory is available."""
    if project_dir:
        return project_storage_path(project_dir)
    return default_storage_path()


@dataclass
class MemoryEntry:
    """One remembered fact. ``key`` is the lookup handle within scope."""
    key: str
    value: Any
    scope: str = "project"
    tags: List[str] = field(default_factory=list)
    created_at: float = 0.0
    updated_at: float = 0.0
    feedback: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> "MemoryEntry":
        # Explicit per-field handling so we don't trip over the
        # dataclass-required positional args (key, value).
        return cls(
            # ``key`` is the lookup handle and must be a str (a record with
            # no key is unusable); ``value`` is deliberately untyped.
            key=str(d.get("key") or ""),
            value=d.get("value"),
            scope=d.get("scope", "project"),
            tags=list(d.get("tags") or []),
            created_at=float(d.get("created_at") or 0.0),
            updated_at=float(d.get("updated_at") or 0.0),
            feedback=list(d.get("feedback") or []),
        )


def _now() -> float:
    return time.time()


# One process-wide lock per storage file. A fresh MemoryKB is built per API
# request (api/routes/borrowed.py::_kb), so two concurrent handlers hold two
# instances of the SAME file; the old per-instance lock let each one rewrite
# its own stale mirror, and the second save silently dropped every key the
# first one added. All instances of a path now share one lock AND re-read the
# file under it before mutating, so the newest on-disk state always wins.
_PATH_LOCKS_GUARD = threading.Lock()
_PATH_LOCKS: Dict[str, threading.Lock] = {}


def _path_lock(path: Path) -> threading.Lock:
    key = str(Path(path).resolve())
    with _PATH_LOCKS_GUARD:
        lock = _PATH_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _PATH_LOCKS[key] = lock
        return lock


class MemoryKB:
    """Cognee-style 4-op memory layer with local JSON storage.

    Thread-safe via one process-wide lock per storage path (the in-memory
    mirror, the reload and the file rewrite are all serialized, and every
    mutation re-reads the file first so a concurrently-written key survives).
    For multi-process access, mount a single process as the writer.
    """

    def __init__(self, storage_path: Optional[Path] = None, *,
                 project_dir=None):
        if storage_path is None:
            storage_path = resolve_storage_path(project_dir=project_dir)
        self.path = Path(storage_path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = _path_lock(self.path)
        # In-memory mirror: scope -> key -> entry
        self._store: Dict[str, Dict[str, MemoryEntry]] = {
            s: {} for s in VALID_SCOPES
        }
        with self._lock:
            self._load()

    # --- persistence -----------------------------------------------------

    def _load(self) -> None:
        self._store = {s: {} for s in VALID_SCOPES}
        if self.path.exists():
            self._load_from(self.path)
            return
        # The canonical store does not exist yet: a memory written before the
        # paths were unified may still live in an old location. Read it so it
        # is not lost to the agent — READ-ONLY. The legacy file is never
        # written, moved or deleted; a later remember() writes the canonical
        # path (a copy of the merged view, never a move of the old file).
        for legacy in legacy_storage_paths():
            if legacy == self.path or not legacy.exists():
                continue
            self._load_from(legacy)
            logger.info(
                "memory_kb: canonical %s absent; loaded legacy store %s "
                "(read-only — not migrated)",
                self.path, legacy,
            )
            return

    def _load_from(self, path: Path) -> None:
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            logger.warning("memory_kb: failed to load %s: %s", path, exc)
            return
        for scope in VALID_SCOPES:
            for key, entry in (raw.get(scope) or {}).items():
                self._store[scope][key] = MemoryEntry.from_dict(entry)

    def _reload(self) -> None:
        """Refresh the mirror from disk. Callers hold ``self._lock``."""
        self._load()

    def _save(self) -> None:
        # Unique temp name per writer: the old shared ``.tmp`` file made two
        # concurrent saves clobber each other on Windows (PermissionError /
        # WinError 32), and the failure was swallowed as a warning.
        tmp = self.path.with_name(
            f"{self.path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        try:
            tmp.write_text(
                json.dumps(
                    {s: {k: e.to_dict() for k, e in d.items()}
                     for s, d in self._store.items()},
                    ensure_ascii=False, indent=2,
                ),
                encoding="utf-8",
            )
            os.replace(tmp, self.path)
        except OSError as exc:
            logger.warning("memory_kb: save failed: %s", exc)
            if tmp.exists():
                try:
                    tmp.unlink()
                except OSError:
                    pass
            # A swallowed save failure meant remember() reported success
            # while nothing was persisted — surface it instead.
            raise

    # --- the 4 atomic ops ------------------------------------------------

    @staticmethod
    def _guard_memory_value(value: Any) -> None:
        """Capacity + injection guards applied before any memory write.

        Layout-normalised duplicate keys are folded in ``remember`` instead of
        creating two entries that differ only in whitespace or full-width
        punctuation. ``.tmp`` + ``os.replace`` in ``_save`` is the crash-safe
        backup guard already present in this module.
        """
        from kairos.memory.context_fence import (
            MEMORY_CHAR_LIMIT, enforce_memory_budget, scan_for_injection,
        )
        text = _stringify(value)
        enforce_memory_budget(text, MEMORY_CHAR_LIMIT)
        reason = scan_for_injection(text)
        if reason:
            raise ValueError(f"memory entry refused: {reason}")

    def remember(
        self, key: str, value: Any,
        scope: str = "project", tags: Iterable[str] = (),
    ) -> MemoryEntry:
        """Insert or update a fact under ``scope:key``."""
        if scope not in VALID_SCOPES:
            raise ValueError(f"invalid scope {scope!r} (must be one of {VALID_SCOPES})")
        self._guard_memory_value(value)
        now = _now()
        with self._lock:
            # Another instance may have written to the same file since this
            # mirror was built: re-read before the read-modify-write so the
            # concurrent write is not overwritten with our stale view.
            self._reload()
            existing = self._store[scope].get(key)
            if existing is None:
                # Layout-only differences ("Foo" vs " foo／") are the same
                # lesson. Fold into the existing entry instead of duplicating.
                from kairos.memory.context_fence import normalize_for_match
                norm_key = normalize_for_match(key)
                for cand_key, cand in self._store[scope].items():
                    if normalize_for_match(cand_key) == norm_key:
                        existing = cand
                        break
            if existing is None:
                entry = MemoryEntry(
                    key=key, value=value, scope=scope,
                    tags=list(tags), created_at=now, updated_at=now,
                )
                self._store[scope][key] = entry
            else:
                existing.value = value
                existing.updated_at = now
                # Tags are merged (set union)
                merged = list(dict.fromkeys([*existing.tags, *tags]))
                existing.tags = merged
                entry = existing
            self._save()
        return entry

    def recall(
        self, query: str, scope: str = "project", limit: int = 10,
    ) -> List[MemoryEntry]:
        """Token-overlap recall within a scope, with a semantic fallback.

        Phase 1 (exact): lowercase substring / token match on key +
        stringified value — kept as-is for backward compatibility.
        Phase 2 (semantic): when exact matches are thinner than
        ``limit``, entries that missed phase 1 are re-ranked against
        the query with a lightweight TF-IDF cosine (see
        ``kairos.memory.semantic``) and appended by descending
        similarity. This rescues "same meaning, different wording"
        queries without any external dependency.

        Ordering: exact hits first (newest first), then semantic
        hits by similarity. Newest-first within the exact set
        preserves the pre-semantic behavior for existing callers.
        """
        if scope not in VALID_SCOPES:
            raise ValueError(f"invalid scope {scope!r}")
        q = query.lower().strip()
        tokens = [t for t in q.split() if t]
        exact: List[MemoryEntry] = []
        missed: List[MemoryEntry] = []
        with self._lock:
            self._reload()
            for entry in self._store[scope].values():
                haystack = (entry.key + " " + _stringify(entry.value)).lower()
                if (q and q in haystack) or (tokens and any(t in haystack for t in tokens)):
                    exact.append(entry)
                else:
                    missed.append(entry)
        exact.sort(key=lambda e: (e.updated_at, e.key), reverse=True)
        out = exact[:max(0, limit)]
        # Semantic phase: only when exact recall left headroom.
        if q and len(out) < limit and missed:
            try:
                from kairos.memory.semantic import rank_by_similarity
                docs = [e.key + " " + _stringify(e.value) for e in missed]
                ranked = rank_by_similarity(query, docs)
                for idx, _score in ranked:
                    out.append(missed[idx])
                    if len(out) >= limit:
                        break
            except Exception:
                logger.debug("memory_kb: semantic recall failed", exc_info=True)
        return out[:max(0, limit)]

    def forget(self, key: str, scope: str = "project") -> bool:
        """Delete one fact. Returns True if it was present."""
        if scope not in VALID_SCOPES:
            raise ValueError(f"invalid scope {scope!r}")
        with self._lock:
            self._reload()
            if key in self._store[scope]:
                del self._store[scope][key]
                self._save()
                return True
        return False

    def improve(
        self, key: str, feedback: str, scope: str = "project",
    ) -> Optional[MemoryEntry]:
        """Append a feedback string to an entry's ``feedback`` list
        and bump ``updated_at``. The entry itself is unchanged —
        human feedback is recorded for later review or for an
        LLM-driven consolidation pass."""
        if scope not in VALID_SCOPES:
            raise ValueError(f"invalid scope {scope!r}")
        self._guard_memory_value(feedback)
        with self._lock:
            self._reload()
            entry = self._store[scope].get(key)
            if entry is None:
                return None
            entry.feedback.append(feedback)
            entry.updated_at = _now()
            self._save()
        return entry

    # --- queries ---------------------------------------------------------

    def get(self, key: str, scope: str = "project") -> Optional[MemoryEntry]:
        with self._lock:
            self._reload()
            return self._store[scope].get(key)

    def list_keys(self, scope: str = "project") -> List[str]:
        with self._lock:
            self._reload()
            return sorted(self._store[scope].keys())

    def all_entries(self, scope: str = "project") -> List[MemoryEntry]:
        with self._lock:
            self._reload()
            return list(self._store[scope].values())

    # --- cross-scope (used for "global memory" queries) ----------------

    def recall_all_scopes(
        self, query: str, limit: int = 10,
    ) -> Dict[str, List[MemoryEntry]]:
        return {s: self.recall(query, scope=s, limit=limit) for s in VALID_SCOPES}


def _stringify(v: Any) -> str:
    if v is None:
        return ""
    if isinstance(v, str):
        return v
    try:
        return json.dumps(v, ensure_ascii=False)
    except (TypeError, ValueError):
        return str(v)
