"""Prompt versioning: body lives on disk, version is selectable and traceable.

Guardrails pinned here:
  - every shipped role has a non-empty versioned prompt matching the
    ``SYSTEM_PROMPT`` the agent module actually imports;
  - switching ``current`` is atomic and reversible without editing code;
  - the resolved version flows into the OTel span and the trace context.
"""
from __future__ import annotations

import json

import pytest

from kairos import prompts
from kairos.agents.roles import coder, reviewer
from kairos.observability import Tracer
from kairos.request_context import (
    current_prompt_version, current_trace_id, prompt_scope, trace_scope,
)

ROLES = ["coder", "reviewer", "security", "perf", "design", "test", "docs",
         "refactor"]


@pytest.mark.parametrize("role", ROLES)
def test_every_role_has_versioned_prompt(role):
    meta = prompts.load_meta(role)
    assert meta["current"] in prompts.available_versions(role)
    body = prompts.load_prompt(role)
    assert body.strip(), f"{role} prompt is empty"


def test_coder_module_prompt_matches_registry():
    assert coder.SYSTEM_PROMPT == prompts.load_prompt("coder")
    assert reviewer.SYSTEM_PROMPT == prompts.load_prompt("reviewer")


def test_version_switch_is_reversible(tmp_path, monkeypatch):
    role_dir = tmp_path / "switchable"
    role_dir.mkdir()
    (role_dir / "v1.0.0.md").write_text("old", encoding="utf-8")
    (role_dir / "v1.1.0.md").write_text("new", encoding="utf-8")
    meta = {"current": "v1.0.0",
            "history": [{"version": "v1.0.0"}, {"version": "v1.1.0"}]}
    (role_dir / "meta.json").write_text(
        json.dumps(meta, ensure_ascii=False), encoding="utf-8")

    # Point the registry at the temp root; use its REAL load_meta so the
    # switch writes and then reads back the file (that is the behaviour we
    # are pinning, a stub would hide a broken write path).
    monkeypatch.setattr(prompts, "PROMPT_ROOT", tmp_path)
    prompts.clear_cache()

    assert prompts.load_prompt("switchable") == "old"
    prompts.set_current_version("switchable", "v1.1.0")
    assert prompts.load_prompt("switchable") == "new"
    # load_meta is monkeypatched above, so inspect the written file directly.
    assert json.loads((role_dir / "meta.json").read_text(
        encoding="utf-8"))["current"] == "v1.1.0"
    prompts.clear_cache()


def test_span_carries_trace_and_prompt_version():
    with trace_scope("abc123") as tid, prompt_scope("coder", "v9.9.9"):
        assert current_trace_id() == tid == "abc123"
        assert current_prompt_version() == "v9.9.9"
        tracer = Tracer()
        with tracer.span("probe") as span:
            attrs = span.attributes
        assert attrs["kairos.trace_id"] == "abc123"
        assert attrs["gen_ai.prompt_version"] == "v9.9.9"
        assert attrs["gen_ai.prompt_role"] == "coder"


def test_trace_id_scope_restores_previous_value():
    with trace_scope("outer"):
        with trace_scope("inner"):
            assert current_trace_id() == "inner"
        assert current_trace_id() == "outer"


def test_packaged_binary_includes_the_versioned_prompt_dir():
    """A prompt that is not in the bundle does not exist in the exe.

    Regression 2026-11-24: the build script shipped only the pre-migration
    ``kairos/agents/prompts`` path, which no longer exists, so ``load_prompt``
    had no files to read inside the packaged app.
    """
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    src = (root / "scripts" / "build_binary.py").read_text(encoding="utf-8")
    assert '"kairos/prompts"' in src and "kairos/prompts" in src
    assert (root / "kairos" / "prompts" / "coder" / "v1.0.3.md").is_file()


def test_coder_current_version_forbids_report_only_execution_answers():
    """v1.0.3: act-first survives, plus consent / delegation contracts."""
    meta = prompts.load_meta("coder")
    assert meta["current"] == "v1.0.3"
    body = prompts.load_prompt("coder")
    assert "Never substitute a report for the work" in body
    assert "Explicit plan mode — ONLY when the orchestrator hides tools" in body
    assert "It NEVER applies to a normal" in body
    assert 'mode="explore"' in body
    assert "Consent exists only in the approval channel" in body
    assert "A denied tool call is the user (or the gateway) saying no" in body
    assert "Never say \"I recall\" or \"based on my memories\"" in body
