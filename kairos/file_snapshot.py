"""A project tree snapshot and its diff — "what did this round really touch?".

This is the neutral home of the snapshot/diff machinery the WeChat channel
(``kairos/weixin_ilink.py``) already used to decide which files a turn actually
produced: take a ``{path -> (mtime, size)}`` snapshot before the agent runs,
take another after, and the files that are new or whose ``(mtime, size)``
changed are exactly what the round wrote. It moved here so the WeChat lane and
the general chat lane (``kairos/skeleton``) share **one** implementation
instead of two that can drift; ``kairos/weixin_ilink`` now re-exports these
names, so nothing that imported them from there changed.

Design notes carried over unchanged:

* The scan is **best-effort and bounded**: an entry cap and a wall-clock cap
  mean a huge directory can never slow a reply down, and any error simply
  yields "fewer files seen", never an exception. ``strict=True`` upgrades a
  *limit hit* from "fewer files seen" to ``None`` ("no usable baseline"), which
  is the only safe input for a before/after diff.
* Snapshot keys are ``os.path.realpath`` so the same file seen through two
  roots or a symlink collapses to one entry.
* The ignore list (dirs / prefixes / suffixes) is the single source of truth
  shared by every consumer.
"""
from __future__ import annotations

import os
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

#: Directory names skipped entirely while snapshotting (a hit at any depth
#: prunes that whole subtree). Kept in one place on purpose:
#: * ``.git`` / ``node_modules`` / ``.venv`` / ``venv`` / ``site-packages`` /
#:   ``__pycache__``: version control and dependency / bytecode caches -- their
#:   churn is not a deliverable the user asked for;
#: * ``attachments``: the **inbound** attachment staging dir (what the user sent
#:   in); echoing it back as "this round's output" would bounce the user's own
#:   upload at them -- pure noise;
#: * ``.kairos-worktrees`` / ``runs`` / the ``.kairos-`` prefix: runtime dirs
#:   (sandbox work trees, task-run records, locks and logs) -- a work tree is
#:   scanned as its own **separate root**, never re-entered here;
#: * ``dist`` / ``build`` / ``.mypy_cache`` / ``.pytest_cache`` / ``.tox`` /
#:   ``.eggs``: build outputs and tool caches;
#: * ``_trash`` / ``autocheckpoints`` / ``checkpoints`` / ``.kairos`` /
#:   ``.workbuddy`` / ``.codebuddy``: the app's **internal bookkeeping and
#:   archive trees**. A deleted-project trash or an auto-checkpoint can have an
#:   mtime that changes for reasons that have nothing to do with this round;
#:   without pruning them a filesystem diff hands the user a pile of stale
#:   ``.json`` / ``.svg`` debris as "the files this turn produced".
SNAPSHOT_IGNORE_DIRS = frozenset({
    ".git", "node_modules", ".venv", "venv", "site-packages", "__pycache__",
    "attachments", "runs", "dist", "build", ".eggs",
    ".mypy_cache", ".pytest_cache", ".tox", ".ruff_cache",
    "_trash", "autocheckpoints", "checkpoints", ".kairos",
    ".workbuddy", ".codebuddy",
})

#: Names (dir or file) starting with one of these prefixes are skipped --
#: runtime dirs/files (``.kairos-worktrees`` and the like, plus ``.kairos_*``).
SNAPSHOT_IGNORE_PREFIXES = (".kairos-", ".kairos_")

#: File suffixes skipped (temp / intermediate files).
SNAPSHOT_IGNORE_SUFFIXES = (
    ".tmp", ".temp", ".swp", ".swo", ".pyc", ".pyo", ".log", ".lock",
)

#: Suffixes of files an agent writes **for its own use** while answering -- the
#: query / build / debug plumbing of the round (``check_latest.sql``,
#: ``build_report.py``, ``dump.sh``, a ``.jsonl`` scratch stream). Their
#: existence says "how the round worked", never "this is the deliverable the
#: user asked for", so they are *not* delivered on the silent signal.
#:
#: Machine-generated intermediate formats (``.json`` / ``.svg`` / ``.map`` …) are
#: in the same bucket: an undeclared diff has no way to tell "the config the user
#: asked for" from "a manifest the app wrote for itself", and the honest default
#: is to withhold it. A **declared** file of any shape still goes out -- that is
#: what :data:`SOURCE_DECLARED` is for.
#:
#: This is deliberately **not** part of :data:`SNAPSHOT_IGNORE_SUFFIXES`: the
#: snapshot must still see them (they are real work, an agent may read them
#: back, and a *declared* script must stay deliverable -- see
#: ``kairos.skeleton.general_tools.DELIVERY_DECLARATION_NAME``). Only the
#: outbound *fallback* signal filters them.
SELF_USE_FILE_SUFFIXES = (
    ".sql", ".py", ".sh", ".ps1", ".bat", ".ipynb",
    ".log", ".tmp", ".db", ".jsonl",
    ".json", ".svg", ".map", ".har", ".snap", ".svgz",
)

#: Name prefixes of one-off plumbing: ``check_*`` (a probe query),
#: ``probe_*``, ``dump_*``.
SELF_USE_NAME_PREFIXES = ("check_", "probe_", "dump_")

#: Name infixes of one-off plumbing: ``*_dump*``, ``*_debug*``, ``*_scratch*``.
SELF_USE_NAME_MARKERS = ("_dump", "_debug", "_scratch")


def always_plumbing_file(name: str) -> bool:
    """Whether this file name says "throwaway probe" **whatever** was declared.

    Two levels of plumbing, and the difference matters:

    * :func:`self_use_tooling_file` matches on **shape** too (``.sql`` /
      ``.py`` / ``.sh`` …). A script of that shape may legitimately BE the
      deliverable -- the user asked for it, so it is filtered only when
      nobody claimed it (the filesystem-diff path).
    * this function matches on the **name alone** (``check_*`` / ``probe_*``
      / ``dump_*`` / ``*_dump*`` / ``*_debug*`` / ``*_scratch*``). A file
      named that way is the round's own plumbing in every case: it says how
      the round worked, never what the user asked for. So it is refused even
      when it appears in the deliverable declaration -- which is exactly how
      a probe script rode along with the report.

    One definition, so the chat lane, the WeChat lane and the workbench
    panel cannot disagree about what "plumbing" means.
    """
    low = (name or "").strip().lower()
    if not low:
        return False
    if low.startswith(SELF_USE_NAME_PREFIXES):
        return True
    return any(marker in low for marker in SELF_USE_NAME_MARKERS)


def self_use_tooling_file(name: str) -> bool:
    """Whether this file name looks like the agent's **own** working tooling.

    One definition, two consumers (the chat lane's artifact scan and the WeChat
    outbound fallback), so "what counts as plumbing" cannot drift between them.

    Matched on the *file name* only -- a directory never decides this, and the
    ignore list (:func:`snapshot_ignored_file`) stays a separate, stricter
    mechanism. Case-insensitive; ``""``/``None`` is not plumbing.
    """
    low = (name or "").strip().lower()
    if not low:
        return False
    if low.endswith(SELF_USE_FILE_SUFFIXES):
        return True
    if low.startswith(SELF_USE_NAME_PREFIXES):
        return True
    return any(marker in low for marker in SELF_USE_NAME_MARKERS)


#: Per-scan entry cap (including ignored entries): stop a huge directory from
#: dragging a single reply down.
SNAPSHOT_MAX_ENTRIES = 5000
#: Per-scan wall-clock cap (seconds); on timeout use whatever was scanned so
#: far, never slow a reply down. **Strict diff callers must not use this cap**:
#: a strict snapshot that truncates returns ``None`` and the round reports no
#: artifacts at all. They pass the roomier pair below instead.
SNAPSHOT_MAX_SECONDS = 0.5

#: Caps for a snapshot that is going to be **diffed**. A workspace in the
#: thousands-of-files range takes ~0.45s to walk; 0.5s was right on the edge,
#: so a strict snapshot timed out intermittently and suppressed legitimate
#: deliverables. These caps keep the walk bounded (it is still O(files)) while
#: making truncation the exception, and ``strict=True`` makes it safe anyway.
SNAPSHOT_STRICT_MAX_ENTRIES = 50_000
SNAPSHOT_STRICT_MAX_SECONDS = 5.0


def normalize_roots(value: Any) -> List[str]:
    """Normalise "the roots a resolver returned" to a de-duplicated list.

    Accepts ``None`` / a single path (``str``/``Path``) / a sequence of paths --
    so a caller may hand over just the project root, or the "project root +
    coder work tree" pair, and either shape is digestible.
    """
    if value is None:
        return []
    if isinstance(value, (str, Path)):
        single = str(value).strip()
        return [single] if single else []
    out: List[str] = []
    try:
        items = list(value)
    except TypeError:
        single = str(value).strip()
        return [single] if single else []
    for item in items:
        text = str(item or "").strip()
        if text and text not in out:
            out.append(text)
    return out


def snapshot_ignored_dir(name: str) -> bool:
    """Whether this **directory** is skipped whole while snapshotting."""
    low = (name or "").lower()
    if low in SNAPSHOT_IGNORE_DIRS:
        return True
    return any(low.startswith(p) for p in SNAPSHOT_IGNORE_PREFIXES)


def snapshot_ignored_file(name: str) -> bool:
    """Whether this **file** is skipped while snapshotting."""
    low = (name or "").lower()
    if any(low.startswith(p) for p in SNAPSHOT_IGNORE_PREFIXES):
        return True
    return low.endswith(SNAPSHOT_IGNORE_SUFFIXES)


def snapshot_tree_files(
    roots: Any,
    *,
    max_entries: int = SNAPSHOT_MAX_ENTRIES,
    max_seconds: float = SNAPSHOT_MAX_SECONDS,
    strict: bool = False,
) -> Optional[Dict[str, Tuple[float, int]]]:
    """Snapshot one or more roots as ``{realpath: (mtime, size)}``.

    Best-effort, capped, never raises. Any exception / missing root only means
    "less was captured" -- the caller degrades to "no output signal this round",
    never an error. Keys are ``os.path.realpath`` so the same file seen through
    different roots/symlinks lines up and de-duplicates.

    ``strict`` decides what a **limit hit** means, and it matters a lot:

    * ``strict=False`` (the legacy default) returns the partial snapshot. Fine
      for a caller that only uses it as a hint.
    * ``strict=True`` returns ``None`` instead. A partial snapshot is *worse
      than no snapshot* for a diff: a file missing from the "before" half and
      present in the "after" half looks newly created even though it is months
      old. On a large workspace that single truncation produced thousands of
      phantom "this round's output" files. A caller that diffs MUST use
      ``strict=True`` and treat ``None`` as "no diff signal this round".

    The generous caps a strict caller passes (``max_entries`` / ``max_seconds``)
    keep truncation rare; strictness keeps it safe when it does happen.
    """
    import stat as _stat

    snap: Dict[str, Tuple[float, int]] = {}
    root_list = normalize_roots(roots)
    if not root_list:
        return snap

    def _finish():
        # A truncated snapshot is not a baseline. Returning the partial dict
        # here is exactly the bug strict mode exists to prevent.
        return None if strict else snap

    try:
        deadline = time.monotonic() + max(0.0, float(max_seconds))
    except (TypeError, ValueError):
        deadline = time.monotonic() + SNAPSHOT_MAX_SECONDS
    try:
        limit = max(0, int(max_entries))
    except (TypeError, ValueError):
        limit = SNAPSHOT_MAX_ENTRIES
    count = 0
    for root in root_list:
        try:
            root_path = Path(str(root))
            if not root_path.is_dir():
                continue
        except (OSError, ValueError):
            continue
        try:
            for dirpath, dirnames, filenames in os.walk(root_path):
                if count >= limit or time.monotonic() >= deadline:
                    return _finish()
                # Prune in place: an ignored dir never has its subtree walked.
                dirnames[:] = [d for d in dirnames
                               if not snapshot_ignored_dir(d)]
                for filename in filenames:
                    if count >= limit or time.monotonic() >= deadline:
                        return _finish()
                    count += 1
                    if snapshot_ignored_file(filename):
                        continue
                    full = os.path.join(dirpath, filename)
                    try:
                        st = os.stat(full)
                        if not _stat.S_ISREG(st.st_mode):
                            continue
                        key = os.path.realpath(full)
                    except OSError:
                        continue
                    snap[key] = (st.st_mtime, st.st_size)
        except Exception:  # noqa: BLE001 - a whole-root snapshot is best-effort
            continue
    return snap


def diff_touched_files(
    before: Optional[Dict[str, Tuple[float, int]]],
    after: Optional[Dict[str, Tuple[float, int]]],
) -> List[Path]:
    """Snapshot difference: files this round **added** or changed.

    A file counts as changed when its ``(mtime, size)`` differs from the before
    snapshot. Untouched older files (even ones the model names in its reply) are
    not here. Order is stable (sorted), independent of ``os.walk`` order.
    """
    before = before or {}
    after = after or {}
    touched = [key for key, sig in after.items() if before.get(key) != sig]
    touched.sort()          # stable order, independent of walk order
    return [Path(p) for p in touched]


__all__ = [
    "SNAPSHOT_IGNORE_DIRS",
    "SNAPSHOT_IGNORE_PREFIXES",
    "SNAPSHOT_IGNORE_SUFFIXES",
    "SNAPSHOT_MAX_ENTRIES",
    "SNAPSHOT_MAX_SECONDS",
    "SNAPSHOT_STRICT_MAX_ENTRIES",
    "SNAPSHOT_STRICT_MAX_SECONDS",
    "SELF_USE_FILE_SUFFIXES",
    "SELF_USE_NAME_PREFIXES",
    "SELF_USE_NAME_MARKERS",
    "always_plumbing_file",
    "self_use_tooling_file",
    "normalize_roots",
    "snapshot_ignored_dir",
    "snapshot_ignored_file",
    "snapshot_tree_files",
    "diff_touched_files",
]
