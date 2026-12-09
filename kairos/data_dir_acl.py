"""Windows ACL hardening for the data directory.

Why this module exists
----------------------
``data/settings.json`` holds live LLM API keys, and the SQLite files sitting
next to it (``wecom.db``, ``im.db``, ``weixin.db``) hold channel credentials.
On a default Windows install the directory inherits
``Everyone:(OI)(CI)(F)`` -- every local account can read all of it. Measured
on the dev box before this module existed::

    data NT AUTHORITY\\SYSTEM:(I)(OI)(CI)(F)
         Everyone:(I)(OI)(CI)(F)

``os.chmod(path, 0o600)`` does not help there: on Windows it only flips the
read-only bit, so the protection the settings store *thought* it applied
never existed. A real ACL is the only lever, and ``icacls`` is the way to
set one without pulling in pywin32.

Safety rules this module follows
--------------------------------
1. **Grant before stripping.** ``/inheritance:r`` deletes every inherited
   ACE; on a normal user dir *all* ACEs are inherited, so running it first
   would leave the directory with no ACE at all -- the running app would
   lose access to its own database. The grant therefore goes first, and
   ``/inheritance:r`` only runs once the *current user's* ACE is known to
   exist.
2. **Keep SYSTEM and Administrators.** Windows grants those on every
   per-user profile directory, and stripping them breaks backup, the search
   indexer and elevated tooling without buying any protection (an
   administrator can take ownership of the folder regardless). "Tight"
   therefore means "no other *standard user*", not "literally one ACE".
3. **Never raise.** This is best-effort hardening called from startup and
   from every settings save; a broken ACL (or a locked-down machine where
   ``icacls`` is denied) must degrade, not take the process down.
4. **Verify, don't assume.** Exit code 0 from ``icacls`` is not proof that
   the result is tight -- a broad principal may still hold an *explicit*
   ACE that inheritance removal does not touch. ``acl_is_restricted``
   re-reads the ACL afterwards, and its verdict is what ``harden`` returns.
5. **Idempotent.** A directory that already has no broad ACE is not
   rewritten. Startup calls this on every launch, and a rewrite would
   silently drop ACEs another tool granted deliberately.

The long-term fix is a secrets store (see
``docs/SECURITY_THREAT_MODEL.md`` section 7.4); this narrows the exposure in
the meantime and does not pretend to be more than that.
"""

from __future__ import annotations

import getpass
import logging
import os
import subprocess
from pathlib import Path
from typing import List, Optional, Tuple

from kairos.platform_flags import hidden_kwargs, is_windows

logger = logging.getLogger(__name__)

# An ACE belonging to any of these means "a local user who is not the owner
# can still get in". Matched as case-insensitive substrings because icacls
# prints principal *names* when it can resolve them and raw SIDs when it
# cannot; both spellings are listed (S-1-1-0 = Everyone,
# S-1-5-32-545 = BUILTIN\Users, S-1-5-11 = Authenticated Users).
# "Users" alone is deliberately not a marker: it is a substring of
# "Authenticated Users" (good to match, but ambiguous on its own) and would
# also match unrelated local groups.
_BROAD_MARKERS = (
    "Everyone",
    "S-1-1-0",
    "Authenticated Users",
    "S-1-5-11",
    "BUILTIN\\Users",
    "S-1-5-32-545",
    "ANONYMOUS LOGON",
    "S-1-5-7",
)

#: Principals removed explicitly when removal of inheritance alone did not
#: clear them (i.e. they held an explicit ACE). Removed one at a time so an
#: unresolvable localised name cannot abort the whole operation.
_BROAD_PRINCIPALS_TO_DROP = ("Everyone", "BUILTIN\\Users", "Authenticated Users")

#: Supplemental ACEs re-applied before inheritance is stripped, by SID so a
#: localised Windows does not break the match: SYSTEM (S-1-5-18) and
#: Administrators (S-1-5-32-544). Windows grants both on per-user profile
#: directories; dropping them would break backup/indexing/elevated tools.
#: They are *not* part of the safety precondition -- see ``harden``.
_SUPPLEMENTAL_PRINCIPALS = ("*S-1-5-18", "*S-1-5-32-544")

#: icacls on a data dir with a browser profile inside can touch thousands of
#: entries; 60s is generous for a single-object call and keeps startup honest.
_ICACLS_TIMEOUT_S = 60


def _run_icacls(args: List[str], timeout: int = _ICACLS_TIMEOUT_S) -> Tuple[int, str]:
    """Run ``icacls`` with *args*; return (exit code, decoded stdout).

    A missing binary, a denied call or a timeout comes back as ``(-1, "")``
    rather than an exception: every caller is a best-effort hardening path
    that must not interrupt startup or a settings save.

    Output is decoded as UTF-8 with replacement rather than via the console
    code page: principal names and SIDs are ASCII, so they survive any
    decoding, while a GBK machine would otherwise raise on odd bytes. Nothing
    user-visible depends on the localised prose in that output.
    """
    try:
        proc = subprocess.run(
            ["icacls", *args],
            capture_output=True,
            timeout=timeout,
            check=False,
            **hidden_kwargs(),
        )
    except Exception as exc:  # noqa: BLE001 - see docstring (never raise)
        logger.debug("data dir ACL: icacls %s failed: %s", args, exc)
        return -1, ""
    raw = proc.stdout or b""
    if isinstance(raw, str):  # defensive: a patched runner may return str
        return proc.returncode, raw
    return proc.returncode, raw.decode("utf-8", "replace")


def read_acl(path: Path) -> str:
    """Raw ``icacls <path>`` output, or "" when it cannot be read."""
    if not is_windows():
        return ""
    try:
        return _run_icacls([str(path)])[1]
    except Exception as exc:  # noqa: BLE001 - callers treat "" as "unknown"
        logger.debug("data dir ACL: could not read ACL of %s: %s", path, exc)
        return ""


def acl_is_restricted(path: Path) -> bool:
    """True when no broad principal holds an ACE on *path*.

    Returns True on non-Windows (POSIX mode bits are the settings store's
    job) and for a path that does not exist yet (nothing to protect).
    Returns **False** when the ACL cannot be read at all: an unverified ACL
    must not be reported as a tight one.
    """
    p = Path(path)
    if not is_windows():
        return True
    if not p.exists():
        return True
    out = read_acl(p)
    if not out.strip():
        return False
    lowered = out.lower()
    return not any(marker.lower() in lowered for marker in _BROAD_MARKERS)


def _principal_candidates() -> List[str]:
    """Account spellings to try, most specific first.

    ``USERDOMAIN\\USERNAME`` resolves on domain-joined machines where the bare
    name may be ambiguous; the bare name is the fallback (and the only form on
    a local account). ``getpass`` covers services started without USERNAME in
    the environment.
    """
    user = os.environ.get("USERNAME", "").strip()
    if not user:
        try:
            user = getpass.getuser().strip()
        except Exception:  # noqa: BLE001 - no name available is a valid state
            user = ""
    if not user:
        return []
    domain = os.environ.get("USERDOMAIN", "").strip()
    if domain and not user.startswith(domain + "\\"):
        return [f"{domain}\\{user}", user]
    return [user]


def harden(path: Path) -> bool:
    """Restrict *path* to the current user (plus SYSTEM/Administrators).

    True also means "verified": the ACL was re-read and no broad principal is
    left. Callers may ignore the value -- nothing here raises.
    """
    if not is_windows():
        return True  # POSIX: the settings store's chmod 0600 is the real lever
    p = Path(path)
    if not p.exists():
        logger.debug("data dir ACL: %s does not exist, nothing to harden", p)
        return False

    candidates = _principal_candidates()
    if not candidates:
        logger.debug("data dir ACL: no current-user name available, skipped")
        return False

    # Idempotent: an ACL that is already tight is left byte-for-byte alone.
    # Rewriting it on every start would silently delete ACEs another tool
    # granted on purpose (seen in the wild: a sandbox group granted (RX) on
    # the packaged app's data dir), and there is nothing to fix when no broad
    # principal is present.
    if acl_is_restricted(p):
        logger.debug("data dir ACL: %s already restricted, left unchanged", p)
        return True

    granted: Optional[str] = None
    for principal in candidates:
        rc, _ = _run_icacls([str(p), "/grant:r", f"{principal}:(OI)(CI)F"])
        if rc == 0:
            granted = principal
            break
        logger.debug("data dir ACL: grant to %s failed (rc=%s)", principal, rc)
    if granted is None:
        # Rule 1: no explicit ACE exists, so stripping inheritance would leave
        # the directory with an empty ACL and lock the app out of its own data.
        logger.warning(
            "data dir ACL: could not grant access to %s; inheritance left "
            "intact (directory still readable by other local users)", p)
        return False

    # Supplemental ACEs, re-applied because the strip below deletes the
    # inherited copies. Failures are ignored and never gate the strip: the
    # precondition for stripping is the *user's* grant above, so a machine
    # that refuses to grant SYSTEM still leaves a directory the app can use.
    for principal in _SUPPLEMENTAL_PRINCIPALS:
        _run_icacls([str(p), "/grant:r", f"{principal}:(OI)(CI)F"])

    rc, _ = _run_icacls([str(p), "/inheritance:r"])
    if rc != 0:
        logger.warning("data dir ACL: /inheritance:r failed on %s (rc=%s)", p, rc)
        return False

    if acl_is_restricted(p):
        logger.info("data dir ACL: %s restricted to %s", p, granted)
        return True

    # A broad principal held an *explicit* ACE, which inheritance removal does
    # not touch. Drop them one by one (failures are expected and ignored: a
    # localised name may not resolve) and re-verify.
    for principal in _BROAD_PRINCIPALS_TO_DROP:
        _run_icacls([str(p), "/remove:g", principal])

    if acl_is_restricted(p):
        logger.info("data dir ACL: %s restricted to %s (dropped broad ACEs)",
                    p, granted)
        return True
    logger.warning(
        "data dir ACL: %s still grants access to a broad principal; run "
        "`icacls %s` and remove it by hand", p, p)
    return False
