"""R44: what the chat lane now carries, and how the tool loop behaves.

The chat lane is the one users actually talk to, and it used to be the least
informed: cross-session memory recall and skills were wired only into the
run/loop prompt, and compaction dropped the oldest turns without keeping a
summary. Pinned here:

* ``_dynamic_context_blocks`` returns the recall + skills blocks, and the chat
  prompt carries them;
* the compacted-turns summary rides the chat request as its own system message;
* read-only tool calls in one turn run concurrently, writes stay serial;
* a malformed tool call reports an actionable error instead of running on
  defaults;
* a tool that keeps failing says "change strategy", and a byte-identical call
  repeated three times trips the loop detector.
"""
from __future__ import annotations

import asyncio


from kairos.agents.agent_parts.tools import (
    REPEAT_CALL_NUDGE,
    TOOL_FAILURE_NUDGE_THRESHOLD,
    AgentToolMixin,
    describe_tool_error,
)
from kairos.agents.base import KairosAgent
from kairos.core.message_bus import MessageBus
from kairos.llm.base import LLMConfig, ToolCall
from kairos.memory_kb import MemoryKB, project_storage_path
from kairos.tools.base import BaseTool, ToolResult


def _agent(tmp_path, tools=None) -> KairosAgent:
    cfg = LLMConfig(provider="openai", model="m", api_key="sk-test",
                    base_url="https://example.invalid/v1")
    return KairosAgent(agent_id="a1", name="Coder", role="coder",
                       system_prompt="You are a coder.",
                       llm_config=cfg, message_bus=MessageBus(),
                       tools=tools or [], project_dir=str(tmp_path))


# ---------------------------------------------------------------------------
# chat context: memory recall + skills
# ---------------------------------------------------------------------------


def test_chat_prompt_carries_past_session_memory(tmp_path):
    kb = MemoryKB(storage_path=project_storage_path(tmp_path))
    kb.remember("fix:null-deref", "guard the empty list before indexing",
                scope="project")

    agent = _agent(tmp_path)
    prompt = agent._build_chat_system_prompt("那个 null deref 之前怎么修的？")

    assert "Memory (from past sessions)" in prompt
    assert "guard the empty list" in prompt


def test_chat_prompt_without_a_hit_stays_clean(tmp_path):
    agent = _agent(tmp_path)
    prompt = agent._build_chat_system_prompt("hello")
    assert "Memory (from past sessions)" not in prompt


def test_summary_rides_the_chat_request_as_its_own_system_message(tmp_path):
    agent = _agent(tmp_path)
    agent._memory_summary = "User asked for a CSV export; three columns done."

    msgs = agent._summary_messages()
    assert len(msgs) == 1
    assert msgs[0].role == "system"
    assert "Earlier conversation summary" in msgs[0].content
    assert "three columns done" in msgs[0].content


def test_no_summary_means_no_extra_message(tmp_path):
    assert _agent(tmp_path)._summary_messages() == []


# ---------------------------------------------------------------------------
# parallel read-only tools
# ---------------------------------------------------------------------------


class _SlowTool(BaseTool):
    """A stand-in whose overlap is observable, not inferred from wall time."""

    def __init__(self, name: str, delay: float = 0.15, *, state=None,
                 release=None):
        super().__init__(allowed_root=".")
        self.name = name
        self.description = "slow test tool"
        self._delay = delay
        self._state = state
        self._release = release

    async def execute(self, **kwargs) -> ToolResult:
        if self._state is None:
            await asyncio.sleep(self._delay)
            return ToolResult(success=True, output="ok")
        self._state["active"] += 1
        self._state["max_active"] = max(
            self._state["max_active"], self._state["active"])
        try:
            await self._release.wait()
        finally:
            self._state["active"] -= 1
        return ToolResult(success=True, output="ok")

    def to_schema(self) -> dict:
        return {"name": self.name, "description": self.description,
                "parameters": {"type": "object", "properties": {}}}


def _call(name: str, idx: int, **args) -> ToolCall:
    return ToolCall(id=f"call-{idx}", name=name, arguments=args)


def test_two_reads_run_concurrently(tmp_path):
    """Both reads must be *in flight* together; timing alone is flaky."""

    async def _run():
        release = asyncio.Event()
        state = {"active": 0, "max_active": 0}
        agent = _agent(tmp_path, [
            _SlowTool("file_read", state=state, release=release),
            _SlowTool("grep", state=state, release=release),
        ])
        calls = [_call("file_read", 1, path="a.py"),
                 _call("grep", 2, pattern="x")]

        async def _both_started():
            while state["active"] < 2:
                await asyncio.sleep(0.01)

        task = asyncio.create_task(agent._prefetch_parallel_reads(calls))
        try:
            await asyncio.wait_for(_both_started(), timeout=2)
        except asyncio.TimeoutError:
            pass  # the assertion below reports the serialised shape
        finally:
            release.set()
        return state, await task

    state, results = asyncio.run(_run())

    assert set(results) == {"call-1", "call-2"}
    assert state["max_active"] == 2, "reads were serialised"


def test_writes_are_never_prefetched(tmp_path):
    agent = _agent(tmp_path, [_SlowTool("file_write"), _SlowTool("file_write")])
    calls = [_call("file_write", 1, path="a.py"), _call("file_write", 2, path="b.py")]
    assert asyncio.run(agent._prefetch_parallel_reads(calls)) == {}


def test_a_single_read_is_not_prefetched(tmp_path):
    """One call has nothing to overlap with; the gather would only add overhead."""
    agent = _agent(tmp_path, [_SlowTool("file_read")])
    assert asyncio.run(agent._prefetch_parallel_reads([_call("file_read", 1)])) == {}


# ---------------------------------------------------------------------------
# failure reporting
# ---------------------------------------------------------------------------


def test_malformed_arguments_are_reported_not_silently_emptied(tmp_path):
    agent = _agent(tmp_path, [_SlowTool("file_read")])
    bad = ToolCall(id="c1", name="file_read", arguments="{not json")

    result = asyncio.run(agent._dispatch_tool(bad))
    assert result.success is False
    assert "not valid JSON" in result.error
    assert "Re-issue the call" in result.error


def test_errors_name_a_cause_and_a_next_move():
    text = describe_tool_error("file_read", FileNotFoundError("nope.py"))
    assert "FileNotFoundError" in text
    assert "does not exist" in text
    assert "find" in text  # names the tool to use instead of retrying


def test_repeated_failures_tell_the_model_to_change_strategy(tmp_path):
    agent = _agent(tmp_path)
    texts = [
        agent._note_tool_failure("terminal", RuntimeError("boom"))
        for _ in range(TOOL_FAILURE_NUDGE_THRESHOLD)
    ]
    assert "change strategy" not in texts[0]
    assert "failed 3 times in a row" in texts[-1]
    assert "Do not send the same call again" in texts[-1]

    # A success clears the streak, so the next failure starts from one.
    agent._note_tool_success("terminal")
    fresh = agent._note_tool_failure("terminal", RuntimeError("boom"))
    assert "times in a row" not in fresh


# ---------------------------------------------------------------------------
# loop detection
# ---------------------------------------------------------------------------


def test_identical_calls_trip_the_loop_detector(tmp_path):
    agent = _agent(tmp_path)
    args = {"path": "a.py"}
    verdicts = [agent._note_call_signature("file_read", args) for _ in range(3)]
    assert verdicts == [False, False, True]
    assert "完全相同的参数" in REPEAT_CALL_NUDGE


def test_a_different_call_resets_the_detector(tmp_path):
    agent = _agent(tmp_path)
    agent._note_call_signature("file_read", {"path": "a.py"})
    agent._note_call_signature("file_read", {"path": "a.py"})
    assert agent._note_call_signature("file_read", {"path": "b.py"}) is False
    assert agent._repeat_call_count == 0


def test_the_mixin_works_without_constructor_state():
    """A harness may skip ``__init__``; the counters must not depend on it."""

    class _Bare(AgentToolMixin):
        pass

    bare = _Bare()
    assert bare._note_call_signature("file_read", {"path": "a.py"}) is False
    assert "FileNotFoundError" in bare._note_tool_failure(
        "file_read", FileNotFoundError("x"))
