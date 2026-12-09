"""Versioned prompt registry.

Prompt text is code: it lives in ``kairos/prompts/<role>/vX.Y.Z.md`` with a
``meta.json`` that records the current version and its history. Agents import
``load_prompt(role)`` instead of embedding a multi-line string in Python, so a
prompt change can be reviewed, credited with a version, and rolled back by
flipping ``current`` -- no code change or binary rebuild needed.

``load_prompt()`` is deliberately small and dependency-free (stdlib only),
fails loudly on a missing/invalid file, and caches by (role, version) so the
hot path never re-reads disk. OTel spans record the resolved prompt version as
``gen_ai.prompt_version`` (see ``kairos.observability``).
"""
from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path
from typing import Any, Dict, Optional

PROMPT_ROOT = Path(__file__).resolve().parent


def prompt_meta_path(role: str) -> Path:
    return PROMPT_ROOT / role / "meta.json"


def load_meta(role: str) -> Dict[str, Any]:
    """Read and validate ``meta.json`` for *role*."""
    path = prompt_meta_path(role)
    if not path.exists():
        raise FileNotFoundError(f"no prompt registry for role {role!r}: {path}")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"invalid prompt meta for role {role!r}: {exc}") from exc
    current = data.get("current")
    if not isinstance(current, str) or not current:
        raise ValueError(f"prompt meta for {role!r} has no 'current' version")
    if not (PROMPT_ROOT / role / f"{current}.md").exists():
        raise FileNotFoundError(
            f"prompt {role}@{current} referenced by meta.json but file is missing")
    return data


@lru_cache(maxsize=64)
def load_prompt(role: str, version: Optional[str] = None) -> str:
    """Return the prompt body for *role* at *version* (default: current).

    Cached by (role, version); call ``clear_cache()`` after editing a prompt
    file in a long-running process.
    """
    resolved = version or load_meta(role)["current"]
    path = PROMPT_ROOT / role / f"{resolved}.md"
    text = path.read_text(encoding="utf-8")
    if not text.strip():
        raise ValueError(f"prompt {role}@{resolved} is empty")
    return text


def current_version(role: str) -> str:
    """The version currently selected for *role* (for span attributes)."""
    return str(load_meta(role)["current"])


def available_versions(role: str) -> list[str]:
    """All registered versions of *role*, newest metadata entry first."""
    history = load_meta(role).get("history") or []
    versions = [str(entry.get("version")) for entry in history if entry.get("version")]
    return versions or [current_version(role)]


def set_current_version(role: str, version: str) -> None:
    """Switch *role* to *version* atomically (write temp + replace).

    Intended for an operator rollback switch; does not edit any code.
    """
    if version not in available_versions(role):
        raise ValueError(f"unknown prompt version {role}@{version}")
    meta_path = prompt_meta_path(role)
    data = load_meta(role)
    data["current"] = version
    tmp = meta_path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n",
                   encoding="utf-8")
    tmp.replace(meta_path)
    clear_cache()


def clear_cache() -> None:
    load_prompt.cache_clear()


__all__ = [
    "PROMPT_ROOT", "load_prompt", "load_meta", "current_version",
    "available_versions", "set_current_version", "clear_cache",
]
