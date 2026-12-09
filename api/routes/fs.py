"""Filesystem browse endpoints — power the "click to pick a folder" UX.

R38.6 §25: previously the FolderPicker modal only had a manual path
Input. The user reported "不是填写文档路径，而是直接点击选择本机
文件夹" — they want a click-first experience, not a typing one.

Browser security forbids `window.showDirectoryPicker` from giving
back the absolute path, so the only real way to deliver "click a
folder" is to ask the *backend* (which has full FS access) to list
the directory contents. The frontend renders the result as a
clickable list; clicking a folder navigates into it, double-clicking
(or pressing "Select this folder") commits the path to the project.

Endpoints
---------

GET /api/fs/roots
    Returns the "starting points" the user can pick from. On
    Windows, this is home + kairos workspace + every mounted
    drive letter (A: through Z:, enumerated dynamically via
    ``GetLogicalDrives()`` — covers fixed, removable, and
    network drives). On Linux/macOS, this is home + kairos
    workspace + common mount points (/, /mnt, /media,
    /Volumes, /Users, /home) that exist on the current system.
    Each root has ``{name, path, is_dir}``.

GET /api/fs/list?path=...
    Returns the immediate children of *path*. Each child has
    ``{name, path, is_dir, has_children}``. Symlinks and
    inaccessible entries are filtered out. Paths are returned as
    absolute, OS-native strings (e.g. ``C:\\Users\\me\\projects``).

Security
--------

Browsing *is* restricted to a root list — the older note here claimed the
opposite ("not restricted… add KAIROS_FS_ALLOW_ROOTS in a future
deployment"), which was true before the allow-list was implemented and has
been wrong since: ``_list_path_allowed`` enforces ``_fs_allow_roots()`` on
both /roots and /list.

``KAIROS_FS_ALLOW_ROOTS`` is a comma-separated list of absolute paths;
``*`` restores "everywhere"; when it is unset the default is
``settings.workspace_dir`` + home, unless the global full-access switch
(``KAIROS_FULL_ACCESS`` / ``settings.json:fullAccess``) is on — one switch,
one answer, because a picker that still refused other drives after the
sandbox was disabled was a trap. Ancestors of an allowed root stay
listable (so the picker can be seeded at ``C:\\``) but descending *away*
from the allowed subtree still 403s.

The authoritative boundary is authentication: api/auth.py marks
``/api/fs`` sensitive, so these endpoints need the API token whenever one
is configured.
"""
from __future__ import annotations

import logging
import os
import string
from pathlib import Path
from typing import List, Optional

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel

from kairos.access_control import is_full_access
from kairos.config.settings import settings

logger = logging.getLogger(__name__)

router = APIRouter()


# ---------------------------------------------------------------------------
# Schemas
# ---------------------------------------------------------------------------


class FsEntry(BaseModel):
    name: str
    path: str
    is_dir: bool
    has_children: bool = False  # True if at least one subdir exists


class FsRoot(FsEntry):
    """A starting-point for the browse UI (a "root" the user can
    pick from — typically home, workspace_dir, and drives on
    Windows)."""


# ---------------------------------------------------------------------------
# Roots
# ---------------------------------------------------------------------------


def _windows_drives() -> List[FsRoot]:
    """Return mounted drives on Windows (C:\\, D:\\, …)."""
    roots: List[FsRoot] = []
    if os.name != "nt":
        return roots
    try:
        import ctypes
        bitmask = ctypes.windll.kernel32.GetLogicalDrives()
        for i, letter in enumerate(string.ascii_uppercase):
            if bitmask & (1 << i):
                path = f"{letter}:\\"
                if Path(path).is_dir():
                    roots.append(FsRoot(
                        name=f"{letter}:",
                        path=path,
                        is_dir=True,
                        has_children=True,
                    ))
    except Exception as exc:
        logger.debug("windows drive enumeration failed: %s", exc)
    return roots


def _home_roots() -> List[FsRoot]:
    """Return home + kairos workspace as roots."""
    roots: List[FsRoot] = []
    home = Path.home()
    if home.is_dir():
        roots.append(FsRoot(
            name=f"~ ({home.name or str(home)})",
            path=str(home),
            is_dir=True,
            has_children=True,
        ))
    ws = settings.workspace_dir
    try:
        # Resolve relative paths against CWD so the displayed path
        # is always absolute (frontend renders it as a pill label
        # and uses it for navigation).
        ws_abs = ws if ws.is_absolute() else (Path.cwd() / ws).resolve()
        if ws_abs.is_dir():
            roots.append(FsRoot(
                name=f"workspace ({ws_abs.name or str(ws_abs)})",
                path=str(ws_abs),
                is_dir=True,
                has_children=True,
            ))
    except OSError:
        pass
    return roots


def _posix_mount_roots() -> List[FsRoot]:
    """Return common mount points on POSIX systems.

    R38.6 §25.2: the user asked "是拉取电脑中的所有盘符吗？否则
    其他人用又是找不到其他盘符" — yes, on Windows we use
    GetLogicalDrives() to enumerate ALL mounted drive letters.
    On Linux/macOS, drive letters don't exist; users have mount
    points instead. We list the common ones that exist on the
    current system so a Linux user with /mnt/data or a Mac user
    with /Volumes/External can browse them just like a Windows
    user can browse E:.

    We only include directories that ACTUALLY EXIST on the
    current system (Path.is_dir check), so the user never sees
    a "phantom" root that 404s when clicked.
    """
    roots: List[FsRoot] = []
    # Common mount points across distros / macOS.
    candidates = [
        ("/",  "FS root (/)"),
        ("/mnt",   "mnt"),
        ("/media", "media"),
        ("/Volumes", "Volumes (macOS)"),
        ("/Users", "Users (macOS)"),
        ("/home",  "home"),
    ]
    for path, label in candidates:
        try:
            p = Path(path)
            if p.is_dir():
                roots.append(FsRoot(
                    name=label,
                    path=str(p),
                    is_dir=True,
                    has_children=True,
                ))
        except (PermissionError, OSError):
            continue
    return roots


# ---------------------------------------------------------------------------
# Allowed-roots (SSRF / path traversal hardening)
# ---------------------------------------------------------------------------
# ``KAIROS_FS_ALLOW_ROOTS`` is a comma-separated list of absolute paths the
# folder picker may descend into. ``*`` means "everything" (the historical
# local-tool behavior). When unset we default to workspace_dir + home so an
# accidentally-exposed /fs/* endpoint cannot enumerate the whole filesystem.
# See also api/auth.py — the authoritative boundary is authentication.


def _fs_allow_roots() -> Optional[list]:
    """Return allowed root Paths (resolved), or ``None`` to mean *all*."""
    raw = os.environ.get("KAIROS_FS_ALLOW_ROOTS", "").strip()
    if raw == "*":
        return None
    if raw:
        roots = []
        for part in raw.split(","):
            part = part.strip()
            if not part:
                continue
            p = Path(part)
            roots.append(p if p.is_absolute() else (Path.cwd() / p).resolve())
        return roots
    # The global sandbox switch (``KAIROS_FULL_ACCESS`` env or
    # ``settings.json:fullAccess``) is what lets the agent touch any file. The
    # picker used to keep a *separate* boundary of its own, so a user who had
    # already switched the sandbox off still saw home + workspace here — and on
    # Windows that is a single drive letter, because both of those live on
    # ``C:``, while the other drives were filtered out of the roots row
    # entirely. One switch, one answer: full access means every root.
    if is_full_access():
        return None
    roots = []
    ws = settings.workspace_dir
    ws_abs = ws if ws.is_absolute() else (Path.cwd() / ws).resolve()
    roots.append(ws_abs)
    roots.append(Path.home())
    return roots


def _list_path_allowed(p: Path) -> bool:
    """True iff ``p`` is under an allowed root (or all are allowed).

    Ancestors of an allowed root count too. ``_root_reaches_allowed``
    keeps them in the roots row on purpose (so the picker can be seeded
    at ``C:\\`` and walked down towards home), and a row the user can
    click but not open is a trap — that was the old asymmetry: ``C:\\``
    was listed, then answered 403. Descending *away* from an allowed
    root still 403s, so the boundary itself is unchanged.
    """
    allowed = _fs_allow_roots()
    if allowed is None:
        return True
    resolved = p.resolve()
    return any(
        resolved == ar.resolve()
        or resolved.is_relative_to(ar.resolve())
        or ar.resolve().is_relative_to(resolved)
        for ar in allowed
    )


def _root_reaches_allowed(entry) -> bool:
    """True iff a browsable root is an allowed root or one of its ancestors
    (so the picker can be seeded at ``C:\\`` and still reach an allowed
    subdirectory)."""
    allowed = _fs_allow_roots()
    if allowed is None:
        return True
    pr = Path(entry.path).resolve()
    return any(
        pr == ar.resolve() or ar.resolve().is_relative_to(pr)
        for ar in allowed
    )


@router.get("/fs/roots", response_model=List[FsRoot])
async def list_roots() -> List[FsRoot]:
    """List the user's starting points for the folder picker.

    Returns:
      - the user's home directory (``~``)
      - the kairos ``workspace_dir`` (resolved to absolute path)
      - on Windows: every mounted drive letter (A: through Z:,
        via ``GetLogicalDrives()`` — includes fixed, removable,
        and network drives)
      - on Linux/macOS: common mount points (/, /mnt, /media,
        /Volumes, /Users, /home) that exist on the current system

    The user asked "是拉取电脑中的所有盘符吗？" — yes, this is
    dynamic. It scans the current machine for whatever's mounted
    right now. If a user plugs in a USB drive, restarts the
    backend, then opens the picker, the new drive letter will
    appear in the roots row automatically.
    """
    if os.name == "nt":
        roots = _home_roots() + _windows_drives()
    else:
        roots = _home_roots() + _posix_mount_roots()
    # Only surface roots that can reach an allowed directory (see
    # ``_fs_allow_roots``). With the default workspace+home policy this
    # filters out unrelated drive letters / mount points.
    roots = [r for r in roots if _root_reaches_allowed(r)]
    # De-dupe by absolute path (in case workspace_dir == home, or
    # /home is also a separate root).
    seen: set = set()
    out: List[FsRoot] = []
    for r in roots:
        key = os.path.normcase(os.path.abspath(r.path))
        if key in seen:
            continue
        seen.add(key)
        out.append(r)
    return out


# ---------------------------------------------------------------------------
# List
# ---------------------------------------------------------------------------


@router.get("/fs/list", response_model=List[FsEntry])
async def list_directory(
    path: str = Query(..., description="Absolute path to list"),
) -> List[FsEntry]:
    """List the immediate children of *path*.

    Returns only directories (not files) so the picker is a "where
    do I want my project to live" tree, not a file browser. Each
    entry has ``has_children`` so the frontend can render a
    disclosure arrow without an extra round-trip.

    Errors:
      - 400: path is empty / not absolute
      - 404: path does not exist or is not a directory
    """
    if not path or not path.strip():
        raise HTTPException(status_code=400, detail="path is required")
    p = Path(os.path.abspath(path))
    if not p.is_absolute():
        raise HTTPException(status_code=400, detail="path must be absolute")
    if not p.exists():
        raise HTTPException(status_code=404, detail=f"path does not exist: {p}")
    if not p.is_dir():
        raise HTTPException(status_code=400, detail=f"not a directory: {p}")
    # Root whitelist: refuse to enumerate directories outside the allowed
    # roots (default workspace_dir + home; see _fs_allow_roots).
    if not _list_path_allowed(p):
        raise HTTPException(
            status_code=403,
            detail="path is not under an allowed root (set KAIROS_FS_ALLOW_ROOTS to grant access)",
        )
    try:
        entries: List[FsEntry] = []
        for child in sorted(p.iterdir(), key=lambda x: (not x.is_dir(), x.name.lower())):
            # Skip symlinks to avoid loops.
            if child.is_symlink():
                continue
            try:
                if not child.is_dir():
                    continue
                # Probe for children cheaply (one stat call).
                has_children = any(
                    not sub.is_symlink() and sub.is_dir()
                    for sub in child.iterdir()
                )
            except (PermissionError, OSError):
                # Unreadable dir; surface it as a leaf (no children).
                has_children = False
            entries.append(FsEntry(
                name=child.name,
                path=str(child),
                is_dir=True,
                has_children=has_children,
            ))
        return entries
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=f"permission denied: {exc}")
    except OSError as exc:
        raise HTTPException(status_code=500, detail=f"list failed: {exc}")
