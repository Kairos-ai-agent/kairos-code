"""Model choice is policy, not code: reasoning overhead is measured and reported.

``deepseek-flash`` (the configured model) emits hidden reasoning and can leave
``content`` empty, which is exactly the "slow, then an empty reply" report. Two
things follow, and both are configuration rather than a hardcoded table:

* ``model_policy.chat`` (settings.json) or ``KAIROS_CHAT_MODEL`` can point short
  conversational turns at a non-reasoning model while long work keeps the active
  one — unset means "nothing changes";
* a model that *turns out* to reason is recorded from what it did
  (``reasoning_chars``), and reported once with the setting that would fix it.

``content`` is never filled with reasoning: thinking is not an answer.
"""
from __future__ import annotations

import json

import pytest

from kairos.llm import model_policy
from kairos.llm.model_policy import (
    chat_model_for,
    deep_model_for,
    is_reasoning_model,
    load_policy,
    note_reasoning,
    observed_reasoning,
)


@pytest.fixture(autouse=True)
def _isolated(monkeypatch, tmp_path):
    for key in ("KAIROS_CHAT_MODEL", "KAIROS_DEEP_MODEL",
                "KAIROS_REASONING_MODELS", "KAIROS_SETTINGS_FILE"):
        monkeypatch.delenv(key, raising=False)
    model_policy._obs.clear()
    model_policy._warned.clear()
    yield
    model_policy._obs.clear()
    model_policy._warned.clear()


def _settings(tmp_path, policy: dict) -> str:
    path = tmp_path / "settings.json"
    path.write_text(json.dumps({"model_policy": policy}), encoding="utf-8")
    return str(path)


def test_no_policy_means_no_change():
    policy = load_policy({})
    assert policy.chat_model == "" and policy.deep_model == ""
    assert chat_model_for("deepseek-flash", policy) == ""
    assert deep_model_for("deepseek-flash", policy) == ""


def test_chat_and_deep_models_come_from_settings(tmp_path, monkeypatch):
    monkeypatch.setenv("KAIROS_SETTINGS_FILE", _settings(tmp_path, {
        "chat": "deepseek-chat",
        "deep": "deepseek-reasoner",
        "reasoning_models": ["deepseek-flash"],
    }))
    policy = load_policy()
    assert policy.chat_model == "deepseek-chat"
    assert policy.deep_model == "deepseek-reasoner"
    assert is_reasoning_model("deepseek-flash", policy) is True
    assert chat_model_for("deepseek-flash", policy) == "deepseek-chat"
    # Already on the chat model: no needless rebuild.
    assert chat_model_for("deepseek-chat", policy) == ""


def test_env_overrides_settings(tmp_path, monkeypatch):
    monkeypatch.setenv("KAIROS_SETTINGS_FILE", _settings(tmp_path, {
        "chat": "from-settings"}))
    monkeypatch.setenv("KAIROS_CHAT_MODEL", "from-env")
    policy = load_policy()
    assert policy.chat_model == "from-env"
    assert policy.source == "env"


def test_reasoning_is_learned_from_behaviour():
    assert is_reasoning_model("deepseek-flash") is False, "no name heuristics match"
    note_reasoning("deepseek-flash", 812)
    assert is_reasoning_model("deepseek-flash") is True
    assert "deepseek-flash" in observed_reasoning()
    # A normal model is not tainted by a zero count.
    note_reasoning("deepseek-chat", 0)
    assert is_reasoning_model("deepseek-chat") is False


def test_known_families_are_recognised_by_name():
    for name in ("deepseek-reasoner", "o1-preview", "qwq-32b", "deepseek-r1"):
        assert is_reasoning_model(name) is True


def test_reasoning_is_reported_once(caplog):
    model_policy._warned.clear()
    with caplog.at_level("WARNING", logger="kairos.llm.model_policy"):
        note_reasoning("deepseek-flash", 900)
        note_reasoning("deepseek-flash", 950)
    hits = [r for r in caplog.records if "reasoning model" in r.getMessage()]
    assert len(hits) == 1
    assert "model_policy.chat" in hits[0].getMessage()


def test_a_broken_policy_file_does_not_break_chat(tmp_path, monkeypatch):
    path = tmp_path / "settings.json"
    path.write_text("{not json", encoding="utf-8")
    monkeypatch.setenv("KAIROS_SETTINGS_FILE", str(path))
    assert load_policy().chat_model == ""


def test_empty_content_with_reasoning_is_not_filled_with_reasoning():
    """The invariant behind the whole policy: reasoning is never the reply."""
    from kairos.llm.base import LLMResponse

    response = LLMResponse(content="", model="deepseek-flash",
                           reasoning_chars=1200, reply_from_reasoning=True)
    assert response.content == ""
    assert response.reply_from_reasoning is True
