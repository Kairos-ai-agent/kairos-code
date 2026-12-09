"""Which model answers which kind of turn — configurable, never hardcoded.

The reported symptom is 「反应速度很慢」 with ``deepseek-flash`` configured. That
model is a *reasoning* model: it spends thousands of hidden tokens before writing
a single visible character, and on a short chat turn it sometimes writes no
content at all (the ``reply_from_reasoning`` case, handled by the providers). A
reasoning model is the right choice for a long, hard task and the wrong one for
「查一下上个月销售额前 10 的客户」 — the user waits, sees a spinner, and gets a
notice about an empty answer.

So the choice is expressed as policy, not code:

    // data/settings.json
    "model_policy": {
      "chat": "deepseek-chat",              // greetings, Q&A, data lookups
      "deep": "deepseek-reasoner",          // hard/long work (opt-in)
      "reasoning_models": ["deepseek-flash", "deepseek-reasoner"]
    }

Environment overrides: ``KAIROS_CHAT_MODEL``, ``KAIROS_DEEP_MODEL``,
``KAIROS_REASONING_MODELS`` (comma separated).

Everything is optional. With no policy configured **nothing changes**: the agent
keeps using the active provider, and the only new behaviour is that a model which
turns out to be a reasoning model is *recorded* and reported once, in the log,
with the exact setting that would fix it. That is the "not silent" half of the
requirement; the "configurable" half is the mapping above.
"""
from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional, Tuple

logger = logging.getLogger(__name__)

#: Name fragments that identify a reasoning model when the user has not listed
#: it. Deliberately short: an unknown model is learned at runtime instead
#: (``note_reasoning``), because guessing from a name is unreliable.
_REASONING_MARKERS = (
    "reasoner", "-r1", "r1-", "thinking", "o1-", "o3-", "o4-", "qwq", "deepseek-r",
)

_obs: dict = {}          # model name -> True once it emitted hidden reasoning
_warned: set = set()     # model names already reported


@dataclass(frozen=True)
class ModelPolicy:
    """A (mostly empty) mapping from turn kind to model name."""

    chat_model: str = ""
    deep_model: str = ""
    reasoning_models: Tuple[str, ...] = field(default_factory=tuple)
    source: str = ""

    def to_dict(self) -> dict:
        return {"chat_model": self.chat_model, "deep_model": self.deep_model,
                "reasoning_models": list(self.reasoning_models),
                "source": self.source}


def _settings_path() -> Optional[Path]:
    override = os.environ.get("KAIROS_SETTINGS_FILE")
    if override:
        return Path(override)
    data_dir = os.environ.get("KAIROS_DATA_DIR")
    base = Path(data_dir) if data_dir else Path(__file__).resolve().parents[2] / "data"
    return base / "settings.json"


def _read_settings() -> dict:
    path = _settings_path()
    if path is None:
        return {}
    try:
        if not path.is_file():
            return {}
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, ValueError):
        logger.warning("model policy: could not read %s", path, exc_info=True)
        return {}


def _split_models(raw: object) -> Tuple[str, ...]:
    if isinstance(raw, str):
        items = raw.split(",")
    elif isinstance(raw, (list, tuple)):
        items = [str(x) for x in raw]
    else:
        return ()
    return tuple(x.strip() for x in items if x and x.strip())


def load_policy(settings: Optional[dict] = None) -> ModelPolicy:
    """Load the policy: env first (per process), then ``model_policy`` settings."""
    block = (settings if settings is not None else _read_settings()).get(
        "model_policy") or {}
    if not isinstance(block, dict):
        block = {}
    chat = (os.environ.get("KAIROS_CHAT_MODEL") or block.get("chat")
            or block.get("chatModel") or "").strip()
    deep = (os.environ.get("KAIROS_DEEP_MODEL") or block.get("deep")
            or block.get("deepModel") or "").strip()
    reasoning = _split_models(
        os.environ.get("KAIROS_REASONING_MODELS")
        or block.get("reasoning_models") or block.get("reasoningModels")
    )
    source = "env" if any(os.environ.get(k) for k in (
        "KAIROS_CHAT_MODEL", "KAIROS_DEEP_MODEL", "KAIROS_REASONING_MODELS"
    )) else ("settings" if block else "")
    return ModelPolicy(chat_model=chat, deep_model=deep,
                       reasoning_models=reasoning, source=source)


def is_reasoning_model(model: str, policy: Optional[ModelPolicy] = None) -> bool:
    """True when ``model`` is (known to be) a reasoning model."""
    name = (model or "").strip().lower()
    if not name:
        return False
    policy = policy or load_policy()
    if name in {m.lower() for m in policy.reasoning_models}:
        return True
    if _obs.get(name):
        return True
    return any(marker in name for marker in _REASONING_MARKERS)


def note_reasoning(model: str, reasoning_chars: int) -> None:
    """Record that ``model`` used a hidden-reasoning channel.

    This is how an unlisted reasoning model (``deepseek-flash``) becomes known
    without a hardcoded table: the provider reports how many characters arrived
    on the hidden channel, and one WARNING names the setting that switches the
    chat lane to a non-reasoning model.
    """
    if not model or not reasoning_chars:
        return
    name = model.strip().lower()
    _obs[name] = True
    if name not in _warned:
        _warned.add(name)
        logger.warning(
            "model %r is a reasoning model (%d chars of hidden reasoning on the "
            "last turn): it thinks before it answers, which makes short chat "
            "turns slow and can leave the answer empty. Set model_policy.chat "
            "(settings.json) or KAIROS_CHAT_MODEL to a non-reasoning model for "
            "the chat lane; reasoning models stay the right choice for long, "
            "hard work.", model, reasoning_chars,
        )


def observed_reasoning() -> dict:
    """Models seen reasoning in this process (for diagnostics/tests)."""
    return dict(_obs)


def chat_model_for(active_model: str,
                   policy: Optional[ModelPolicy] = None) -> str:
    """The model the **chat** lane should use, or ``""`` for "leave it alone".

    An explicit ``chat`` policy always wins. Otherwise the active model is kept
    unless it is a *known* reasoning model and a chat model was configured —
    which cannot happen here, because "configured" is the same field. Keeping the
    function total makes the caller's branch obvious: empty means unchanged.
    """
    policy = policy or load_policy()
    chat = (policy.chat_model or "").strip()
    if not chat:
        return ""
    if chat == (active_model or "").strip():
        return ""
    return chat


def deep_model_for(active_model: str,
                   policy: Optional[ModelPolicy] = None) -> str:
    """The model a *hard/long* turn should use, or ``""`` for unchanged."""
    policy = policy or load_policy()
    deep = (policy.deep_model or "").strip()
    if not deep or deep == (active_model or "").strip():
        return ""
    return deep
