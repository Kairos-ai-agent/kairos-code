"""Update API — "is there a newer Kairos?" and "install it for me".

The check side is read-only (a cached GitHub Releases lookup). The apply side
only runs when the user clicked in the UI, and it refuses to touch an install it
cannot verify — see :mod:`kairos.updater` for the gating rules.

``/status`` doubles as the install's runtime fingerprint (D-5 / D-6): the UI
needs the *server's* stall thresholds and a build id to stop guessing at
hardcoded numbers, so those are returned here alongside the original update
fields. All additions are additive — an older client still reads the keys it
knows, and a missing ``web/dist`` / ``.git`` simply yields empty strings.
"""

from __future__ import annotations

import logging
import os
import re
from datetime import datetime, timezone
from pathlib import Path

from fastapi import APIRouter, Query

from kairos import updater

logger = logging.getLogger(__name__)
router = APIRouter()

# ``update.py`` lives at <repo>/api/routes/, so parents[2] is the repo root.
# Resolved from the file (not the CWD) so a server started from elsewhere still
# finds the built frontend and the git metadata.
_REPO_ROOT = Path(__file__).resolve().parents[2]

# Commits are hex shas; anything longer than 7 chars is shortened to the usual
# "short sha". Used to match a value pulled from CI env vars or .git/HEAD.
_SHA_RE = re.compile(r"[0-9a-f]{7,40}", re.IGNORECASE)


def _first_env(*names: str) -> str:
    """First non-empty environment variable, or ""."""
    for name in names:
        value = os.environ.get(name, "").strip()
        if value:
            return value
    return ""


def _stream_stall_s() -> float:
    """The provider's stream-stall guard, exactly as the task watchdog reads it.

    ``kairos.chat_tasks.model_silence_guard_s()`` uses
    ``float(resolve_stream_stall(None) or 120.0)``; mirror that arithmetic (and
    its 120s fallback) so the number shown in the UI can never drift from the
    one the server actually enforces. The import is deliberately local: an
    update-status probe must never become an import-time dependency.
    """
    try:
        from kairos.llm.retry_policy import resolve_stream_stall

        return float(resolve_stream_stall(None) or 120.0)
    except Exception:  # noqa: BLE001 - a status probe must never fail a request
        logger.debug("stream stall probe failed; reporting 120s", exc_info=True)
        return 120.0


def _short_sha() -> str:
    """Short HEAD sha from env / ``.git`` files — never spawn a git subprocess.

    CI and packaged builds usually inject the commit as an env var, so those
    win. For a source checkout we read ``.git/HEAD`` directly (loose ref, then
    ``packed-refs``, then a detached raw sha). Anything unreadable returns "".
    """
    raw = _first_env(
        "KAIROS_COMMIT_SHA", "GITHUB_SHA", "CI_COMMIT_SHA",
        "VERCEL_GIT_COMMIT_SHA", "SOURCE_VERSION",
    )
    if raw:
        match = _SHA_RE.search(raw)
        return (match.group(0)[:7] if match else raw[:12])

    git_dir = _REPO_ROOT / ".git"
    try:
        head = (git_dir / "HEAD").read_text(encoding="utf-8").strip()
    except OSError:
        return ""
    if not head:
        return ""
    if not head.startswith("ref:"):
        match = _SHA_RE.search(head)
        return match.group(0)[:7] if match else ""

    ref = head[4:].strip()
    # A loose ref file is the common case after a local commit.
    try:
        loose = (git_dir / ref).read_text(encoding="utf-8").strip()
        match = _SHA_RE.search(loose)
        if match:
            return match.group(0)[:7]
    except OSError:
        logger.debug("build id: loose ref %s unreadable", ref, exc_info=True)
    # Cloned repos often keep the ref only in packed-refs.
    try:
        for line in (git_dir / "packed-refs").read_text(
                encoding="utf-8").splitlines():
            if line.endswith(" " + ref):
                match = _SHA_RE.search(line)
                if match:
                    return match.group(0)[:7]
    except OSError:
        logger.debug("build id: packed-refs unreadable", exc_info=True)
    return ""


def _build_id(version: str) -> str:
    """Explicit override wins; else ``<version>-<short sha>`` (or just version)."""
    override = os.environ.get("KAIROS_BUILD_ID", "").strip()
    if override:
        return override
    sha = _short_sha()
    return f"{version}-{sha}" if sha else version


def _frontend_fingerprint() -> tuple[str, str]:
    """(entry filename, mtime ISO) of the newest built ``index-*.js``.

    A source checkout that was never built has no ``web/dist/assets``; in that
    case both values are empty strings, which the UI treats as "unknown" rather
    than inventing a fingerprint.
    """
    assets = _REPO_ROOT / "web" / "dist" / "assets"
    try:
        entries = sorted(
            assets.glob("index-*.js"),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
    except OSError:
        entries = []
    if not entries:
        return "", ""
    entry = entries[0]
    try:
        built = datetime.fromtimestamp(
            entry.stat().st_mtime, tz=timezone.utc).isoformat()
    except OSError:
        built = ""
    return entry.name, built


@router.get("/status")
async def status() -> dict:
    """What this install is, whether it could replace itself, and its runtime
    fingerprint (stall thresholds + build id). All original keys are kept."""
    ok, reason = updater.can_self_update()
    version = updater.current_version()
    stall = _stream_stall_s()
    frontend_entry, build_time = _frontend_fingerprint()
    return {
        # ---- original fields (kept verbatim for existing clients) ----
        "version": version,
        "installKind": updater.install_kind(),
        "canSelfUpdate": ok,
        "reason": reason,
        "enabled": updater.update_check_enabled(),
        "platform": updater.platform_key(),
        # ---- D-5 / D-6 additions (optional, backward compatible) ----
        "stream_stall_s": stall,
        "silence_guard_s": stall + 30.0,
        "build_id": _build_id(version),
        "frontend_entry": frontend_entry,
        "build_time": build_time,
    }


@router.get("/check")
async def check(force: bool = Query(False)) -> dict:
    """Look for a newer release. Cached for 12 h; ``force=true`` bypasses it."""
    return updater.check_for_update(force=force)


@router.post("/apply")
async def apply() -> dict:
    """Download, verify and stage the update. The app restarts to finish it."""
    result = updater.apply_update()
    if not result.get("ok"):
        logger.info("update not applied: %s", result.get("reason"))
    return result
