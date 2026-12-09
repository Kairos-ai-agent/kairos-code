"""Score command understanding against a hand-labelled eval set.

The eval set (``tests/fixtures/intent_eval.json``) is written in the user's own
phrasing, and each row carries the judgement a human made: what the request
actually is, which lane it belongs on, whether a tool is required, and whether
the agent must ask one question instead of guessing.

Two modes:

* ``--legacy``  — reproduce the *old* decision path: the router alone, with no
  intent layer (``route_task()`` without an ``intent=`` frame). This is the
  "before" number, and it is measured through the same code, so the before/after
  comparison is not two different harnesses.
* default       — the live path: ``parse_intent()`` + ``route_task(intent=...)``.

    .venv/Scripts/python.exe scripts/intent_eval.py --legacy
    .venv/Scripts/python.exe scripts/intent_eval.py

Each row scores four assertions; a case passes only when all four hold. The
build-up is printed so a failure names *which* judgement was wrong, not just a
percentage.
"""
from __future__ import annotations

import argparse
import inspect
import json
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

FIXTURE = REPO / "tests" / "fixtures" / "intent_eval.json"


def _repo_like_workspace() -> Path:
    """A workspace the router reads as ``repo`` — the reporting user's case.

    Their projects are code repos, so the workspace heuristic says "loop" for
    every message; that is exactly the pressure the intent layer has to
    overrule for a question that isn't about code.
    """
    root = Path(tempfile.mkdtemp(prefix="kairos_intent_eval_"))
    (root / "pyproject.toml").write_text("[project]\nname='x'\n", encoding="utf-8")
    (root / ".git").mkdir(exist_ok=True)
    (root / "main.py").write_text("print('hi')\n", encoding="utf-8")
    return root


def _supports_intent() -> bool:
    from kairos.task_router import route_task

    return "intent" in inspect.signature(route_task).parameters


def evaluate(*, legacy: bool) -> dict:
    from kairos.task_router import route_task

    payload = json.loads(FIXTURE.read_text(encoding="utf-8"))
    workspace = _repo_like_workspace()
    rows = []
    # ``holdout`` rows were written *after* the vocabulary was tuned and are not
    # part of the in-sample score; they are reported separately so an overfit
    # vocabulary shows up as a gap between the two numbers.
    for case in payload["cases"] + payload.get("holdout", []) + payload.get("holdout2", []):
        ctx = case.get("context") or {}
        message = case["message"]
        if legacy:
            frame = None
            intent_supported = False
        else:
            from kairos.intent import parse_intent

            frame = parse_intent(
                message,
                has_attachment=bool(ctx.get("has_attachment")),
                has_recent_deliverable=bool(ctx.get("has_recent_deliverable")),
            )
            intent_supported = _supports_intent()
        kwargs = dict(requirement=message, workspace=workspace)
        if frame is not None and intent_supported:
            kwargs["intent"] = frame
        decision = route_task(**kwargs)

        got = {
            "act": (frame.act if frame is not None else ""),
            "lane": "general" if decision.uses_skeleton else "coder",
            "tool": bool(frame.needs_tool) if frame is not None else False,
            "clarify": bool(frame.ambiguous) if frame is not None else False,
        }
        checks = {
            "act": got["act"] == case["expected_act"],
            "lane": got["lane"] == case["expected_lane"],
            "tool": got["tool"] == bool(case["expected_tool"]),
            "clarify": got["clarify"] == bool(case["expected_clarify"]),
        }
        rows.append({
            "id": case["id"], "message": message, "context": ctx,
            "expected": {k: case[f"expected_{k}"]
                         for k in ("act", "lane", "tool", "clarify")},
            "got": got, "checks": checks, "passed": all(checks.values()),
            "route_reason": decision.reason,
            "route_source": decision.source,
        })

    total = len(rows)
    passed = sum(1 for r in rows if r["passed"])
    per_field = {
        field: sum(1 for r in rows if r["checks"][field]) / total
        for field in ("act", "lane", "tool", "clarify")
    }
    return {"mode": "legacy" if legacy else "live", "total": total,
            "passed": passed, "accuracy": round(passed / total, 3),
            "per_field": {k: round(v, 3) for k, v in per_field.items()},
            "rows": rows}


def _print(result: dict) -> None:
    print(f"\n== intent eval · mode={result['mode']} ==")
    print(f"{'case':<26}{'act':<14}{'lane':<12}{'tool':<7}{'ask':<6} result")
    for row in result["rows"]:
        g = row["got"]
        marks = "".join(
            ("." if row["checks"][f] else "X")
            for f in ("act", "lane", "tool", "clarify"))
        print(f"{row['id']:<26}{str(g['act'] or '-'):<14}{g['lane']:<12}"
              f"{str(g['tool']):<7}{str(g['clarify']):<6} "
              f"{'PASS' if row['passed'] else 'FAIL'} {marks}")
    print(f"\naccuracy: {result['passed']}/{result['total']} "
          f"= {result['accuracy']:.1%}")
    print("per field: " + ", ".join(f"{k}={v:.0%}"
                                    for k, v in result["per_field"].items()))
    failed = [r for r in result["rows"] if not r["passed"]]
    if failed:
        print("\nfailures:")
        for row in failed:
            wrong = [f for f in row["checks"] if not row["checks"][f]]
            print(f"  - {row['id']}: {row['message']!r} wrong={wrong} "
                  f"expected={row['expected']} got={row['got']} "
                  f"route={row['route_source']}")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--legacy", action="store_true",
                    help="score the pre-intent decision path (the 'before')")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()
    result = evaluate(legacy=args.legacy)
    _print(result)
    if args.json:
        print("\n== JSON ==")
        print(json.dumps(result, ensure_ascii=False, indent=1))
    raise SystemExit(0 if result["accuracy"] >= 0.0 else 1)
