"""Chat memory must survive a restart: the seed from the persisted thread.

The complaint was concrete: reopen the app window (or change settings, which
re-runs ``_create_agents``) and the agent answered with amnesia — the thread
still showed the old conversation (the UI re-hydrates it from the DB), but the
Coder lane kept its turns only in RAM, so the agent's context was gone. The
general (skeleton) lane already replays the persisted thread on every turn;
the Coder lane had no equivalent.

``AgentMemoryMixin._seed_memory_from_history`` (called at the top of
``_chat_impl``) is the fix. This file pins, one clause at a time:

* a fresh agent adopts the persisted bubbles (user + assistant, oldest first)
  and they reach the first LLM request;
* the live turn — persisted by the entrance a moment before ``chat()`` runs —
  is not duplicated;
* an agent that already has turns is never re-seeded;
* process rows (``tool.call`` …) and foreign-project rows are skipped, and
  paging with the cursor finds bubbles buried under process rows;
* no DB / no project / a failing loader degrade to a plain no-op;
* the seed is capped by both message count and character budget.
"""
from __future__ import annotations

import asyncio
from typing import Any, Dict, List

from kairos.agents.base import KairosAgent
from kairos.core.message_bus import MessageBus
from kairos.llm.base import LLMConfig, LLMResponse

PROJECT = "p1"


# ---------------------------------------------------------------------------
# stubs
# ---------------------------------------------------------------------------


def _row(rid: str, *, sender: str, topic: str, content: str,
         ts: float, project_id: str = PROJECT, meta_project: str = PROJECT,
         msg_type: str = "text") -> Dict[str, Any]:
    return {
        "id": rid, "sender": sender, "receiver": f"{PROJECT}.coder",
        "topic": topic, "content": content, "msg_type": msg_type,
        "timestamp": ts,
        "metadata": f'{{"project_id": "{meta_project}"}}',
        "project_id": project_id,
    }


class _FakeDB:
    """``load_messages`` with the real cursor semantics (timestamp DESC)."""

    def __init__(self, rows: List[Dict[str, Any]]):
        self.rows = rows
        self.calls: List[Dict[str, Any]] = []

    def load_messages(self, *, limit: int = 100, project_id=None,
                      chat_only: bool = False, before_ts: float = 0.0,
                      before_id: str = "") -> List[Dict[str, Any]]:
        self.calls.append({"limit": limit, "project_id": project_id,
                           "chat_only": chat_only,
                           "before_ts": before_ts, "before_id": before_id})
        rows = self.rows
        if chat_only:
            from kairos.core.persistence import Persistence

            rows = [r for r in rows if r["topic"] in Persistence.CHAT_TOPICS]
        if project_id is not None:
            rows = [r for r in rows if r["project_id"] == project_id]
        if before_ts or before_id:
            rows = [r for r in rows
                    if (r["timestamp"] < before_ts
                        or (r["timestamp"] == before_ts
                            and str(r["id"]) < before_id))]
        rows = sorted(rows, key=lambda r: (r["timestamp"], str(r["id"])),
                      reverse=True)
        return rows[:limit]


def _make_agent(db=None, *, project_id: str | None = PROJECT,
                memory: List[Any] | None = None) -> KairosAgent:
    cfg = LLMConfig(provider="openai", model="stub-model", api_key="sk-test",
                    base_url="https://example.invalid/v1")
    agent = KairosAgent(
        agent_id=f"{PROJECT}.coder", name="Coder", role="coder",
        system_prompt="ROLE PROMPT", llm_config=cfg, message_bus=MessageBus(),
        tools=[],
    )
    agent.project_id = project_id
    if db is not None:
        agent._orchestrator = type("_Orch", (), {"_db": db})()
    if memory:
        agent._memory.extend(memory)
    return agent


class _PlainLLM:
    """One content reply, no tools — the shortest possible chat turn."""

    def __init__(self):
        self.calls: List[list] = []

    async def complete(self, messages, tools=None, **kw):
        self.calls.append(list(messages))
        return LLMResponse(content="done", model="stub",
                           finish_reason="stop", usage={})

    async def close(self):
        pass


def _history_rows() -> List[Dict[str, Any]]:
    """Two prior turns, oldest first by timestamp."""
    return [
        _row("m1", sender="user", topic="user.chat",
             content="We agreed the config lives in settings.py", ts=1.0),
        _row("m2", sender="p1.coder", topic="agent.chat",
             content="Understood: settings.py is the single source.", ts=2.0),
        _row("m3", sender="user", topic="user.chat",
             content="Now rename the helper", ts=3.0),
    ]


# ---------------------------------------------------------------------------
# a) a fresh agent adopts the persisted thread
# ---------------------------------------------------------------------------


def test_fresh_agent_adopts_persisted_history():
    db = _FakeDB(_history_rows())
    agent = _make_agent(db)
    agent._seed_memory_from_history("fix it")
    roles = [m.role for m in agent._memory]
    assert roles == ["user", "assistant", "user"]
    assert agent._memory[0].content == "We agreed the config lives in settings.py"
    assert agent._memory[-1].content == "Now rename the helper"


def test_seeded_turns_reach_the_first_llm_request():
    db = _FakeDB(_history_rows())
    agent = _make_agent(db)
    llm = _PlainLLM()
    agent._llm = llm
    asyncio.run(agent.chat("fix it"))
    first = llm.calls[0]
    texts = [getattr(m, "content", "") for m in first]
    assert "We agreed the config lives in settings.py" in texts
    assert "Understood: settings.py is the single source." in texts
    assert "Now rename the helper" in texts
    # The live turn is the LAST real message of the request.
    assert texts[-1] == "fix it"


# ---------------------------------------------------------------------------
# b) the live turn is not duplicated
# ---------------------------------------------------------------------------


def test_the_live_turn_persisted_by_the_entrance_is_dropped():
    """Every entrance saves the user bubble before calling chat()."""
    rows = _history_rows()
    rows.append(_row("m4", sender="user", topic="user.chat",
                     content="fix it", ts=4.0))
    db = _FakeDB(rows)
    agent = _make_agent(db)
    agent._seed_memory_from_history("fix it")
    assert [m.content for m in agent._memory].count("fix it") == 0


def test_older_repeats_of_the_same_text_are_kept():
    """Only the NEWEST matching row is the live turn; a genuine repeat stays."""
    rows = [
        _row("m1", sender="user", topic="user.chat", content="fix it", ts=1.0),
        _row("m2", sender="p1.coder", topic="agent.chat", content="done", ts=2.0),
        _row("m3", sender="user", topic="user.chat", content="fix it", ts=4.0),
    ]
    db = _FakeDB(rows)
    agent = _make_agent(db)
    agent._seed_memory_from_history("fix it")
    contents = [m.content for m in agent._memory]
    assert contents == ["fix it", "done"]


# ---------------------------------------------------------------------------
# c) an agent mid-conversation is never re-seeded
# ---------------------------------------------------------------------------


def test_an_agent_with_turns_is_not_reseeded():
    db = _FakeDB(_history_rows())
    agent = _make_agent(db)
    agent._seed_memory_from_history("fix it")   # seeded once
    seeded_len = len(agent._memory)
    agent._seed_memory_from_history("fix it")   # second call: no-op
    assert len(agent._memory) == seeded_len


# ---------------------------------------------------------------------------
# d) filtering: process rows, foreign rows, and cursor paging
# ---------------------------------------------------------------------------


def test_process_rows_are_skipped_and_paging_finds_bubbles():
    """Page 1 is all process rows; the bubbles live beyond the cursor."""
    rows: List[Dict[str, Any]] = []
    ts = 100.0
    for i in range(60):  # a full first page of tool noise
        rows.append(_row(f"t{i}", sender="p1.coder", topic="tool.call",
                         content="toolcall", ts=ts, msg_type="event"))
        ts += 1.0
    rows.append(_row("m1", sender="user", topic="user.chat",
                     content="buried question", ts=ts))
    db = _FakeDB(rows)
    agent = _make_agent(db)
    agent._seed_memory_from_history("go on")
    assert [m.content for m in agent._memory] == ["buried question"]
    # The cursor actually moved: more than one page was fetched.
    assert len(db.calls) >= 2


def test_foreign_project_rows_are_skipped():
    rows = [
        _row("m1", sender="user", topic="user.chat", content="other thread",
             ts=1.0, meta_project="other"),
        _row("m2", sender="user", topic="user.chat", content="this thread",
             ts=2.0),
    ]
    db = _FakeDB(rows)
    agent = _make_agent(db)
    agent._seed_memory_from_history("go on")
    assert [m.content for m in agent._memory] == ["this thread"]


# ---------------------------------------------------------------------------
# e) degradation: no project, no DB, a broken loader
# ---------------------------------------------------------------------------


def test_no_project_means_no_seed():
    agent = _make_agent(_FakeDB(_history_rows()), project_id=None)
    agent._seed_memory_from_history("hello")
    assert agent._memory == []


def test_no_db_degrades_to_a_noop():
    agent = _make_agent(None)
    agent._seed_memory_from_history("hello")
    assert agent._memory == []


def test_a_failing_loader_degrades_to_a_noop():
    class _BadDB:
        def load_messages(self, **kw):
            raise RuntimeError("disk on fire")

    agent = _make_agent(_BadDB())
    agent._seed_memory_from_history("hello")
    assert agent._memory == []


def test_empty_history_seeds_nothing():
    agent = _make_agent(_FakeDB([]))
    agent._seed_memory_from_history("hello")
    assert agent._memory == []


# ---------------------------------------------------------------------------
# f) caps: message count and character budget
# ---------------------------------------------------------------------------


def test_the_seed_is_capped_by_message_count():
    rows = [
        _row(f"m{i}", sender="user" if i % 2 == 0 else "p1.coder",
             topic="user.chat" if i % 2 == 0 else "agent.chat",
             content=f"turn {i}", ts=float(i))
        for i in range(30)
    ]
    agent = _make_agent(_FakeDB(rows))
    agent._seed_memory_from_history("go on")
    assert len(agent._memory) == 20
    # The NEWEST turns are the ones kept.
    assert agent._memory[-1].content == "turn 29"


def test_a_persisted_summary_is_restored_for_a_fresh_agent():
    """Raw bubbles alone forget what a long chat already concluded."""
    class _SummaryDB(_FakeDB):
        def load_agent_memory(self, agent_id):
            assert agent_id == "p1.coder"
            return {"summary": "earlier decision: keep the report in Chinese"}

    agent = _make_agent(_SummaryDB([]))
    agent._seed_memory_from_history("continue")
    assert agent._memory_summary == "earlier decision: keep the report in Chinese"


def test_a_new_summary_is_persisted_not_only_kept_in_ram():
    class _SummaryDB(_FakeDB):
        def __init__(self, rows):
            super().__init__(rows)
            self.saved = []

        def load_agent_memory(self, agent_id):
            return None

        def save_agent_memory(self, agent_id, summary, project_id=""):
            self.saved.append((agent_id, summary, project_id))

    rows = [
        _row(f"m{i}", sender="user" if i % 2 == 0 else "p1.coder",
             topic="user.chat" if i % 2 == 0 else "agent.chat",
             content=f"turn {i}", ts=float(i))
        for i in range(8)
    ]
    db = _SummaryDB(rows)
    agent = _make_agent(db)
    agent._seed_memory_from_history("continue")
    agent._llm = _PlainLLM()
    asyncio.run(agent._maybe_summarize_memory(9, force=True))
    assert db.saved and db.saved[-1][0] == "p1.coder"
    assert db.saved[-1][2] == PROJECT
    assert "done" in db.saved[-1][1]


def test_the_seed_is_capped_by_characters():
    big = "x" * 5000
    rows = [
        _row(f"m{i}", sender="user" if i % 2 == 0 else "p1.coder",
             topic="user.chat" if i % 2 == 0 else "agent.chat",
             content=big, ts=float(i))
        for i in range(6)
    ]
    agent = _make_agent(_FakeDB(rows))
    agent._seed_memory_from_history("go on")
    # 8000-char budget: the newest big turn fits (5000), the next would
    # exceed it, so exactly one seeded turn is adopted.
    assert len(agent._memory) == 1
