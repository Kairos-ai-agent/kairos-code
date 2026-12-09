"""The outbound gate -- one set of rules for every file that leaves the workspace.

Why this module exists
----------------------
Three channels hand files back to the user: the web chat (an ``artifacts``
array on the reply), the WeChat lane (files uploaded to the CDN and sent as
attachments), and the workbench deliverables panel. Each one used to decide
*what to hand back* on its own, and the answers disagreed:

* the WeChat lane had a full gate (ignore list + credential gate + caps);
* the web chat had the **wall** only -- so a file the WeChat lane refused to
  send (``.env``, ``runs/…``, the user's own uploaded attachment) was
  downloadable from the web, and the agent's own probe scripts rode along in
  the deliverables list;
* the workbench panel listed *every* changed file, with no notion of "the
  agent's own tooling" at all.

So the same file could be refused by one channel and delivered by another.
This module is the single definition of the rules, and every channel goes
through it.

The three rules, in order
--------------------------
1. **The wall** -- the file must resolve inside the project root. A path that
   escapes it (absolute, ``..``, an escaping symlink) is not ours.
2. **The ignore list** -- runtime and inbound directories (``.git``,
   ``node_modules``, ``attachments``, ``runs``, ``.kairos-*`` …) and temp
   suffixes. These are not deliverables: echoing the user's own upload back
   at them, or a run record, is noise at best.
3. **The credential gate** -- a name/suffix/directory/content sniff that
   refuses anything that looks like a secret. A published artefact carries no
   credentials, and that must not depend on someone remembering to check.

And one rule about *what the agent made*:

4. **The agent's own tooling** (``.sql`` / ``.py`` / ``.sh`` / ``check_*`` /
   ``probe_*`` …) is not a deliverable. It exists because the round had to
   query or build something; it says how the round worked, not what the user
   asked for. It is filtered **only** when the channel is guessing from a
   filesystem diff — when the model explicitly declared the file as the
   answer, that declaration wins (the user asked for a script; the script is
   the deliverable).
"""
from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Iterable, List, Sequence

from kairos.file_snapshot import (
    always_plumbing_file,
    self_use_tooling_file,
    snapshot_ignored_dir,
    snapshot_ignored_file,
)

logger = logging.getLogger(__name__)

#: Never hand back a file whose **name** says "this holds a credential".
NEVER_SEND_NAMES = frozenset({
    ".env", "settings.json", "credentials.json", "secrets.json",
    "id_rsa", "id_ed25519", "id_ecdsa", "id_dsa", "known_hosts", ".netrc",
    "netrc",
})

#: Never hand back a file with one of these **suffixes**.
NEVER_SEND_SUFFIXES = (
    ".env", ".pem", ".key", ".pfx", ".p12", ".jks", ".keystore", ".ppk",
    ".db", ".sqlite", ".sqlite3", ".kdbx",
)

#: Never hand back a file whose path contains one of these **directories**.
NEVER_SEND_DIRS = frozenset({".git", ".ssh", ".gnupg", ".aws"})

#: Never hand back a file whose **stem** contains one of these words.
NEVER_SEND_WORDS = (
    "secret", "credential", "password", "passwd", "token", "apikey",
    "api_key", "private",
)

#: How many bytes the content sniff reads (a heuristic must not read a whole
#: file into memory to decide).
CONTENT_SNIFF_BYTES = 65536

#: The two ways a candidate can be known.
#:
#: ``"declared"`` -- the model named this file as the answer (the
#: deliverable-declaration file, or the lane's own artifact list). Its
#: plumbing is allowed through: the user asked for a script, the script IS
#: the deliverable. The ignore list and the credential gate still apply.
#:
#: ``"diff"`` -- the candidate came from a filesystem diff, i.e. nobody said
#: it was the answer. The agent's own tooling is filtered out here.
#:
#: ``"tool_write"`` -- a write tool explicitly reported this path this round.
#: Stronger than a diff (the model chose to write it) but weaker than a
#: declaration (the model did not say it IS the answer). The wall, ignore list,
#: credential gate and probe-name rule all apply; only the "shape looks like
#: plumbing" filter is skipped, so a user who asked for a ``.json`` / ``.svg``
#: still receives it without having to declare it separately.
SOURCE_DECLARED = "declared"
SOURCE_DIFF = "diff"
SOURCE_TOOL_WRITE = "tool_write"


def is_ignored_path(path: Any, root: Any) -> bool:
    """Whether ``path`` falls in the ignore list, judged against ``root``.

    The ignore list is the snapshot's own (:mod:`kairos.file_snapshot`): a
    runtime / inbound / cache directory at any depth, a temp suffix, or the
    ``.kairos-`` prefix. One definition, every consumer.

    A path outside ``root`` is **not** judged here (the wall decides that);
    a path that cannot be read at all is refused (``True``) -- if we cannot
    tell what it is, it does not go out.
    """
    try:
        resolved = Path(str(path)).resolve()
    except (OSError, ValueError):
        return True
    try:
        rel = resolved.relative_to(Path(str(root)).resolve())
    except (OSError, ValueError):
        return False
    parts = rel.parts
    if not parts:
        return False
    if any(snapshot_ignored_dir(part) for part in parts[:-1]):
        return True
    return snapshot_ignored_file(parts[-1])


def is_credential_like(path: Any) -> bool:
    """Whether ``path`` looks like it holds a credential.

    Three name/directory shapes plus a **content sniff**: the content check
    reuses the sentinel's own redaction rule, so a file whose bytes would be
    redacted is one that must not be handed out.

    Never raises: an unreadable file is refused.
    """
    try:
        candidate = Path(str(path))
        name = candidate.name.lower()
        if name in NEVER_SEND_NAMES:
            return True
        if name.endswith(NEVER_SEND_SUFFIXES):
            return True
        if any(part.lower() in NEVER_SEND_DIRS for part in candidate.parts):
            return True
        stem = candidate.stem.lower()
        if any(word in stem for word in NEVER_SEND_WORDS):
            return True
        sample = candidate.open("rb").read(CONTENT_SNIFF_BYTES)
    except OSError:
        return True
    except (ValueError, TypeError):
        return True
    if b"-----BEGIN" in sample and b"PRIVATE KEY" in sample:
        return True
    # The content sniff only makes sense on a text file: the sentinel's rules
    # are text patterns, and running them over binary bytes would match by
    # accident (a PDF contains the literal "token" in a compressed stream).
    if b"\x00" in sample[:4096]:
        return False
    try:
        from kairos.sentinel import redact

        # The sentinel's own redaction rules: if applying them changes the
        # bytes, the file contains something that WOULD be redacted — and a
        # file whose contents would be redacted is one that must not be
        # handed out.
        text = sample.decode("utf-8", errors="replace")
        return redact(text) != text
    except Exception:  # noqa: BLE001 - the name checks above already decided
        return False


def is_credential_like_in_roots(path: Any, roots: Sequence[Any]) -> bool:
    """The credential gate for a candidate that may live under *any* root.

    The name / suffix / directory checks do not depend on the root, so they
    are evaluated once; the ignore-list check needs the root and is left to
    the caller (a channel may have several roots, and a path is judged
    against the root it actually sits in).
    """
    return is_credential_like(path)


def is_outbound_candidate(path: Any, root: Any, *,
                          source: str = SOURCE_DIFF) -> bool:
    """Whether ``path`` may be handed back to the user.

    The wall and the ignore list and the credential gate, in that order; then
    the agent's-own-tooling rule, which applies only to a ``"diff"``
    candidate (see :data:`SOURCE_DECLARED`).

    One rule applies to **both** sources: a file whose *name* says
    "throwaway probe" (``check_*`` / ``probe_*`` / ``dump_*`` /
    ``*_dump*`` / ``*_debug*`` / ``*_scratch*``) is never a deliverable, even
    when the model declared it. A script of a deliverable *shape* (``.sql``
    / ``.py``) is different: the user may have asked for exactly that, so it
    is filtered only when nobody claimed it.
    """
    try:
        resolved = Path(str(path)).resolve()
    except (OSError, ValueError):
        return False
    try:
        resolved.relative_to(Path(str(root)).resolve())
    except (OSError, ValueError):
        return False          # outside the project -> not ours
    if is_ignored_path(resolved, root):
        return False
    if is_credential_like(resolved):
        return False
    if always_plumbing_file(resolved.name):
        return False
    if source == SOURCE_DIFF and self_use_tooling_file(resolved.name):
        return False
    return True


def filter_outbound(paths: Iterable[Any], root: Any, *,
                    source: str = SOURCE_DIFF,
                    max_files: int = 0,
                    max_bytes: int = 0) -> List[Path]:
    """The outbound gate, applied to a list of candidates.

    Returns the paths that survive, in the order they were given, each
    resolved and de-duplicated. ``max_files`` / ``max_bytes`` are applied
    **after** the gate, so a rejected candidate never consumes a slot (the
    order bug that let three probe scripts crowd the real deliverable out
    of the outbound quota).
    """
    result: List[Path] = []
    seen = set()
    for raw in paths:
        try:
            candidate = Path(str(raw)).resolve()
        except (OSError, ValueError):
            continue
        key = str(candidate)
        if key in seen:
            continue
        seen.add(key)
        if not is_outbound_candidate(candidate, root, source=source):
            continue
        try:
            if not candidate.is_file():
                continue
            size = candidate.stat().st_size
        except OSError:
            continue
        if max_bytes and size > max_bytes:
            continue
        result.append(candidate)
        if max_files and len(result) >= max_files:
            break
    return result


def is_internal_artifact_path(path: Any) -> bool:
    """Whether a **stored** artifact path sits in an internal / archive tree.

    Read-time guard, not a write-time one. The ``messages`` table can still hold
    reply rows written by an older build whose fallback diff happily listed
    ``data/projects/_trash/…/foo.json`` as "this round's output". Those cards
    would keep showing up after the producer-side fix, so the API filters them
    on the way out too.

    Purely lexical (no filesystem access, never raises): the same ignore-list
    definition the snapshot and the outbound gate use, applied to every
    **directory** segment of a project-relative path. A legitimate deliverable
    at the project root is untouched.
    """
    try:
        text = str(path or "")
    except Exception:  # noqa: BLE001 - an unspellable path is not deliverable
        return True
    parts = [p for p in text.replace("\\", "/").split("/") if p]
    if not parts:
        return True
    return any(snapshot_ignored_dir(part) for part in parts[:-1])


def sanitize_stored_artifacts(entries: Any) -> List[Any]:
    """Drop internal / archive paths from a stored ``artifacts`` array.

    Tolerant by construction: a non-array, a non-dict entry or a dict without
    a usable ``path`` degrades to "not shown" instead of raising. The frontend
    does its own shape coercion; this only removes the noise the old producer
    left behind in the DB.
    """
    if not isinstance(entries, (list, tuple)):
        return []
    out: List[Any] = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        path = entry.get("path")
        if not isinstance(path, str) or not path.strip():
            continue
        if is_internal_artifact_path(path):
            continue
        out.append(entry)
    return out


def describe_gate(root: Any) -> str:
    """A one-line description of the gate, for logs and error messages."""
    return (f"wall=project root, ignore={len(snapshot_ignored_dir.__doc__ or '')}, "
            f"credentials=refused, tooling=filters only undeclared candidates")


__all__ = [
    "CONTENT_SNIFF_BYTES",
    "NEVER_SEND_DIRS",
    "NEVER_SEND_NAMES",
    "NEVER_SEND_SUFFIXES",
    "NEVER_SEND_WORDS",
    "SOURCE_DECLARED",
    "SOURCE_DIFF",
    "SOURCE_TOOL_WRITE",
    "filter_outbound",
    "is_credential_like",
    "is_ignored_path",
    "is_internal_artifact_path",
    "is_outbound_candidate",
    "sanitize_stored_artifacts",
]
