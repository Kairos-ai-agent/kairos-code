"""Trace bridge: production trace JSONL is actually written and correlated."""
from __future__ import annotations

import json

from kairos import tracing
from kairos.request_context import trace_scope
from kairos.trace_bridge import RunTrace


def test_run_trace_writes_events_with_trace_id(tmp_path, monkeypatch):
    monkeypatch.setattr(tracing, "TRACE_DIR", tmp_path)
    with trace_scope("trace-abc"):
        with RunTrace(agent_id="coder", project_id="p1",
                      session_id="s1") as run:
            run.next_turn()
            run.record_prompt([{"role": "user", "content": "hi"}])
            run.record_completion("done")
            run.record_tool("grep", {"pattern": "x"}, success=True,
                            output="1 hit", duration_ms=12)
            run.record_blocked("terminal")

    path = tmp_path / "p1" / "s1.jsonl"
    assert path.exists()
    events = [json.loads(line) for line in path.read_text(
        encoding="utf-8").splitlines()]
    kinds = {e["kind"] for e in events}
    assert {"session_start", "prompt", "completion", "tool_call",
            "tool_result", "session_end"} <= kinds
    assert all(e["trace_id"] == "trace-abc" for e in events)


def test_trace_failure_never_breaks_the_caller(monkeypatch):
    def boom(*args, **kwargs):
        raise RuntimeError("telemetry down")

    monkeypatch.setattr(tracing, "TraceRecorder", boom)
    with RunTrace(agent_id="coder", project_id="p", session_id="s") as run:
        run.next_turn()
        run.record_tool("grep", {}, success=False, error="boom")
        run.record_prompt([])
    # Reaching here is the assertion: telemetry errors are swallowed.
