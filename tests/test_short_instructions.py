"""Short-token instructions: "行" / "继续" / "改" must not vanish.

The failure this file pins is not about token length: the intent parser had no
``confirm`` act, so every bare acknowledgement parsed as ``unknown`` with
confidence 0.20. Two prompt blocks then contradicted each other -- one said
"继续 is authorisation, go do it", the other said "no task recognised, don't
go find work" -- and the user saw a reply that acknowledged nothing.

The rule implemented here is deliberately narrow:

* a short instruction is executable ONLY when the previous assistant turn was
  one of our clarifying questions (the question supplies the missing object);
* without that context the same words keep their old meaning, so an idle "ok"
  can never authorise an action;
* an object-bearing message ("改一下登录超时") is never treated as a bare
  confirmation, whatever the previous turn was.

Each case is scored on four fields: act, lane, whether the frame is ambiguous,
and whether the prompt contract tells the model to carry on. The harness is a
pure function -- no model call, so a failure names the exact judgement that
broke.
"""
from __future__ import annotations

from pathlib import Path
from tempfile import mkdtemp

import pytest

from kairos.intent import (
    ACT_ACT,
    ACT_ANSWER,
    ACT_CONFIRM,
    ACT_FILE,
    ACT_STOP,
    ACT_UNKNOWN,
    is_bare_confirmation,
    is_clarify_question,
    parse_for_entrance,
    parse_intent,
    prompt_block,
)
from kairos.task_router import (
    ROUTE_LOOP,
    ROUTE_SKELETON,
    route_task,
)

#: (message, previous turn was our clarify, expected act, expected lane,
#:  expected ambiguous, expected "carry on" in prompt)
CASES = [
    # --- 0 pending: an idle acknowledgement must NOT start work -------------
    ("行", False, ACT_UNKNOWN, ROUTE_LOOP, False, False),
    ("继续", False, ACT_UNKNOWN, ROUTE_LOOP, False, False),
    ("改", False, ACT_UNKNOWN, ROUTE_SKELETON, True, False),
    ("嗯", False, ACT_UNKNOWN, ROUTE_LOOP, False, False),
    ("OK", False, ACT_UNKNOWN, ROUTE_LOOP, False, False),
    ("确定", False, ACT_UNKNOWN, ROUTE_LOOP, False, False),
    ("确认", False, ACT_UNKNOWN, ROUTE_LOOP, False, False),
    ("可以", False, ACT_UNKNOWN, ROUTE_LOOP, False, False),
    ("是", False, ACT_UNKNOWN, ROUTE_LOOP, False, False),
    ("对", False, ACT_UNKNOWN, ROUTE_LOOP, False, False),
    ("来吧", False, ACT_UNKNOWN, ROUTE_LOOP, False, False),
    ("就这么办", False, ACT_UNKNOWN, ROUTE_LOOP, False, False),
    # "好的" is an ordinary acknowledgement -> answer when nothing is pending.
    ("好的", False, ACT_ANSWER, ROUTE_SKELETON, False, False),
    ("收到", False, ACT_ANSWER, ROUTE_SKELETON, False, False),
    # --- 1 pending: the short word is an instruction ------------------------
    ("行", True, ACT_CONFIRM, ROUTE_SKELETON, False, True),
    ("继续", True, ACT_CONFIRM, ROUTE_SKELETON, False, True),
    ("改", True, ACT_CONFIRM, ROUTE_SKELETON, False, True),
    ("嗯", True, ACT_CONFIRM, ROUTE_SKELETON, False, True),
    ("OK", True, ACT_CONFIRM, ROUTE_SKELETON, False, True),
    ("确定", True, ACT_CONFIRM, ROUTE_SKELETON, False, True),
    ("确认", True, ACT_CONFIRM, ROUTE_SKELETON, False, True),
    ("可以", True, ACT_CONFIRM, ROUTE_SKELETON, False, True),
    ("按你说的", True, ACT_CONFIRM, ROUTE_SKELETON, False, True),
    ("请继续", True, ACT_CONFIRM, ROUTE_SKELETON, False, True),
    ("行。", True, ACT_CONFIRM, ROUTE_SKELETON, False, True),
    # --- object-bearing: NEVER a bare confirmation -------------------------
    ("改一下登录超时", True, ACT_ACT, ROUTE_SKELETON, False, False),
    ("继续上次那个报告", True, ACT_FILE, ROUTE_SKELETON, False, False),
    ("确认收货", True, ACT_UNKNOWN, ROUTE_LOOP, False, False),
    ("行的", True, ACT_UNKNOWN, ROUTE_LOOP, False, False),
    # --- stop still wins over confirmation ---------------------------------
    ("停", True, ACT_STOP, ROUTE_SKELETON, False, False),
]


def _repo_workspace() -> Path:
    root = Path(mkdtemp(prefix="kairos_short_instr_"))
    (root / ".git").mkdir(exist_ok=True)
    (root / "pyproject.toml").write_text("[project]\nname='x'\n", encoding="utf-8")
    (root / "main.py").write_text("x = 1\n", encoding="utf-8")
    return root


@pytest.fixture(scope="module")
def workspace() -> Path:
    return _repo_workspace()


@pytest.mark.parametrize(
    "message,clarify,expected_act,expected_lane,expected_ambiguous,expected_carry",
    CASES,
    ids=[f"{m}|clarify={c}" for m, c, *_ in CASES],
)
def test_short_instruction_contract(message, clarify, expected_act,
                                     expected_lane, expected_ambiguous,
                                     expected_carry, workspace):
    frame = parse_intent(message, last_reply_was_clarify=clarify)
    decision = route_task(requirement=message, workspace=workspace, intent=frame)
    block = prompt_block(frame)

    assert frame.act == expected_act, frame.to_dict()
    assert decision.route == expected_lane, decision.to_dict()
    assert frame.ambiguous is expected_ambiguous, frame.to_dict()
    carries_on = "不要再问" in block and "做完" in block
    assert carries_on is expected_carry, block


def test_case_set_covers_all_three_candidate_counts():
    """The set must contain 0-pending, 1-pending and object-bearing branches."""
    zero = [c for c in CASES if not c[1]]
    one = [c for c in CASES if c[1] and c[2] == ACT_CONFIRM]
    object_bearing = [c for c in CASES if c[1] and c[2] != ACT_CONFIRM]
    assert len(CASES) >= 20
    assert len(zero) >= 5
    assert len(one) >= 5
    assert len(object_bearing) >= 3


def test_is_bare_confirmation_only_matches_whole_messages():
    assert is_bare_confirmation("行")
    assert is_bare_confirmation("继续。")
    assert is_bare_confirmation(" OK ")
    assert not is_bare_confirmation("行的")
    assert not is_bare_confirmation("继续上次那个报告")
    assert not is_bare_confirmation("")


def test_is_clarify_question_matches_only_our_questions():
    assert is_clarify_question("「这个」是哪一份？把文件发我、说个路径")
    assert is_clarify_question("具体要我处理哪一件事？（对象 + 要的结果）")
    assert not is_clarify_question("好的，已经开始改了")
    assert not is_clarify_question(None)


def test_entrance_parse_does_not_treat_recent_file_as_clarify(tmp_path):
    """A recent deliverable is a referent for 「上一版」, not for 「行」.

    If it were, any "ok" in a project with a file touched in the last 48h
    would turn into an action -- the exact over-authorisation this fix avoids.
    """
    (tmp_path / "report.md").write_text("old", encoding="utf-8")
    frame = parse_for_entrance("行", project_root=tmp_path)
    # The file gives 「上一版」 a referent, but must NOT make "行" an action.
    assert frame.act == ACT_UNKNOWN
    assert frame.what == ""


def test_entrance_parse_binds_explicit_clarify_flag(tmp_path):
    frame = parse_for_entrance("行", project_root=tmp_path,
                               last_reply_was_clarify=True)
    assert frame.act == ACT_CONFIRM
    assert frame.confidence >= 0.9


def test_confirm_prompt_names_no_second_question():
    frame = parse_intent("继续", last_reply_was_clarify=True)
    block = prompt_block(frame)
    assert "不要再问第二遍" in block
    assert "直接按那个对象" in block
    assert "不要只回答「好的」" in block


# ---------------------------------------------------------------------------
# Execution fallback for confirmations (the "改" -> "好的" no-op)
# ---------------------------------------------------------------------------


def test_confirm_frames_require_a_tool_call():
    """A confirmation must be held to the work it acknowledged.

    Regression: ``parse_intent`` sets ``needs_tool=False`` for a bare
    confirmation (it inherits the prior turn's need), and
    ``intent_requires_tool`` only looked at ``needs_tool`` plus act/file/data —
    so a confirm never required a tool, the follow-through nudge could not
    fire, and "改" followed by a model reply of "好的" left the acknowledged
    work completely undone with nothing in the loop able to notice.
    """
    from kairos.agents.agent_parts.progress import intent_requires_tool
    from kairos.intent import parse_intent

    for word in ("行", "继续", "改", "嗯", "OK"):
        frame = parse_intent(word, last_reply_was_clarify=True)
        assert frame.act == ACT_CONFIRM
        assert frame.needs_tool is False  # parser contract unchanged
        assert intent_requires_tool(frame) is True, word

    # Without the clarify context the same words are not confirmations at all
    # and must NOT be forced into tool-land.
    idle = parse_intent("好的")
    assert idle.act != ACT_CONFIRM
    assert intent_requires_tool(idle) is False
    assert intent_requires_tool(None) is False
