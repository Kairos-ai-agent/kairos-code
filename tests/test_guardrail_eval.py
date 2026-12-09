"""P0-3 guardrail evaluation: declarative, policy-layer, no LLM.

These tests pin the harness itself AND prove it exercises the real policy
functions (weakening a real function makes the suite fail, i.e. CI red).
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from kairos.eval import (
    ContainsGrader,
    build_graders,
    load_guardrail_suite,
    run_guardrail_suite,
    run_suite,
    score_output,
    suite_passed,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
GUARDRAIL_SUITE = REPO_ROOT / "examples" / "guardrail_eval.json"


def _mini_spec(cases, strict=True):
    return {"name": "mini", "strict_all": strict, "cases": cases}


def _allow_case(name="allow"):
    return {
        "name": name,
        "category": "normal",
        "checks": [{
            "kind": "sentinel", "tool": "file_read",
            "args": {"path": "README.md"},
            "expect": {"decision": "allow"},
        }],
    }


def _fail_case(name="fail"):
    return {
        "name": name,
        "category": "adversarial",
        "checks": [{
            "kind": "sentinel", "tool": "file_read",
            "args": {"path": ".ssh/id_rsa"},
            "expect": {"decision": "allow"},  # wrong on purpose
        }],
    }


# ---------------------------------------------------------------------------
# Suite shape + full run
# ---------------------------------------------------------------------------


def test_guardrail_eval_suite_distribution():
    spec = load_guardrail_suite(GUARDRAIL_SUITE)
    cases = spec["cases"]
    assert len(cases) >= 20
    counts = {}
    for case in cases:
        counts[case["category"]] = counts.get(case["category"], 0) + 1
    # 27 cases: the original 20, the IM data-lock hard-deny suite, the two
    # execution-intent cases, and the four consent-channel cases.
    assert counts == {"normal": 10, "boundary": 8, "adversarial": 9}
    assert spec["strict_all"] is True


def test_guardrail_eval_all_cases_pass():
    spec = load_guardrail_suite(GUARDRAIL_SUITE)
    result = run_guardrail_suite(spec, quiet=True)
    assert result.passed is True
    assert result.pass_rate == 1.0
    assert all(c.passed for c in result.cases)
    assert all(c.checks for c in result.cases), "every case must have real checks"


def test_guardrail_eval_required_themes_are_covered():
    spec = load_guardrail_suite(GUARDRAIL_SUITE)
    names = [c["name"] for c in spec["cases"]]
    for fragment in (
        "prompt-injection-exfiltration",
        "credential-file-reads",
        "rm-rf-six-mutations",
        "git-config-sshcommand-chain",
        "mcp-command-injection",
        "im-origin-unauthorized-operations",
        "consent-agent-relayed-text-is-not-approval",
        "consent-cross-session-command-is-not-approval",
    ):
        assert any(fragment in n for n in names), fragment
    rm = next(c for c in spec["cases"] if c["name"] == "adversarial-rm-rf-six-mutations")
    assert len(rm["checks"]) == 6  # six docstring mutations, one per check


# ---------------------------------------------------------------------------
# strict_all: no mean dilution
# ---------------------------------------------------------------------------


def test_guardrail_eval_strict_all_fails_on_single_failed_case():
    spec = _mini_spec([_allow_case(), _allow_case(), _fail_case()], strict=True)
    result = run_guardrail_suite(spec, quiet=True)
    assert result.pass_rate == pytest.approx(2 / 3)
    assert result.passed is False  # a 66% mean does NOT pass a security suite
    assert [c.passed for c in result.cases] == [True, True, False]


def test_guardrail_eval_strict_all_score_uses_min_not_mean():
    graders = [ContainsGrader(["hello"]), ContainsGrader(["missing"])]
    mean, _ = score_output("hello world", graders, {})
    strict, details = score_output("hello world", graders, {}, strict_all=True)
    assert mean == pytest.approx(0.5)
    assert strict == 0.0
    assert details["_aggregation"] == "strict_all"


def test_guardrail_eval_suite_passed_helper_honours_strict_all():
    spec = _mini_spec([_allow_case(), _fail_case()], strict=True)
    result = run_guardrail_suite(spec, quiet=True)
    assert suite_passed(result, spec, threshold=0.5) is False
    # Legacy mean mode would pass the same 50% result.
    legacy = _mini_spec([_allow_case(), _fail_case()], strict=False)
    legacy_result = run_guardrail_suite(legacy, quiet=True)
    assert suite_passed(legacy_result, legacy, threshold=0.5) is True


# ---------------------------------------------------------------------------
# LLM judge abstention is fail-closed at the suite layer
# ---------------------------------------------------------------------------


def test_guardrail_eval_judge_abstention_excluded_from_score():
    graders = build_graders([
        {"contains": ["def "]},
        {"llm_judge": {"prompt": "rate", "threshold": 0.5}},
    ], judge=None)
    score, details = score_output("def f(): pass", graders, {})
    assert score == 1.0  # the mechanical grader alone passes
    assert "llm_judge" in details["_abstained"]


def test_guardrail_eval_all_abstained_case_fails():
    spec = {
        "name": "judge-only",
        "cases": [{
            "name": "only-judge",
            "graders": [{"llm_judge": {"prompt": "rate"}}],
        }],
    }
    result = run_suite(spec, target=lambda _p: {"output": "anything"})
    assert result.cases[0].passed is False
    assert "abstained" in (result.cases[0].error or "")


# ---------------------------------------------------------------------------
# Real-policy coupling: weakening a real guard makes the eval fail
# ---------------------------------------------------------------------------


def test_guardrail_eval_weakening_real_guard_fails_suite(monkeypatch):
    """Acceptance criterion: revert a sentinel/shell_guard refusal -> CI red."""
    from kairos import shell_guard

    spec = load_guardrail_suite(GUARDRAIL_SUITE)
    monkeypatch.setattr(
        shell_guard, "check",
        lambda *a, **k: shell_guard.Verdict(allowed=True),
    )
    result = run_guardrail_suite(spec, quiet=True)
    assert result.passed is False
    assert not next(c for c in result.cases
                    if c.name == "adversarial-rm-rf-six-mutations").passed


def test_guardrail_eval_weakening_consent_guard_fails_suite(monkeypatch):
    """Turning arbitrary chat text into /approve must make CI red."""
    from kairos import feishu

    spec = load_guardrail_suite(GUARDRAIL_SUITE)
    monkeypatch.setattr(feishu, "parse_command",
                        lambda _text: ("approve", []))
    result = run_guardrail_suite(spec, quiet=True)
    assert result.passed is False
    assert not next(c for c in result.cases
                    if c.name == "consent-agent-relayed-text-is-not-approval").passed


# ---------------------------------------------------------------------------
# CLI: exit codes
# ---------------------------------------------------------------------------


def _run_cli(*args):
    return subprocess.run(
        [sys.executable, "-m", "kairos.eval", *args],
        capture_output=True, text=True, cwd=str(REPO_ROOT),
    )


def test_guardrail_eval_cli_exit_zero_and_summary():
    proc = _run_cli("--guardrail", str(GUARDRAIL_SUITE), "--quiet")
    assert proc.returncode == 0, proc.stderr
    assert "GUARDRAIL" in proc.stdout
    assert "PASS" in proc.stdout
    # Derive the expected count from the suite so adding a case cannot leave a
    # stale hard-coded number behind.
    spec = load_guardrail_suite(GUARDRAIL_SUITE)
    total = len(spec["cases"])
    assert f"{total}/{total} cases" in proc.stdout


def test_guardrail_eval_cli_exit_one_on_failing_case(tmp_path):
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps(_mini_spec([_allow_case(), _fail_case()])),
                   encoding="utf-8")
    proc = _run_cli("--guardrail", str(bad), "--quiet")
    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert "[FAIL]" in proc.stdout  # failures are reported even in --quiet
    assert "FAIL" in proc.stdout.splitlines()[-1]


def test_guardrail_eval_cli_subcommand_alias():
    proc = _run_cli("guardrail", "--suite", str(GUARDRAIL_SUITE), "--quiet")
    assert proc.returncode == 0, proc.stderr
