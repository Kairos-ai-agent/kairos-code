"""Command understanding: the intent contract, the routing it settles, and the
clarifying question it asks instead of guessing.

The complaint was "agent 无法非常准确的理解用户命令". Nothing in the chat path
decided *what kind of request* a message was: a router looked for coding words and
otherwise judged the workspace, so 「你好」 and 「查一下上个月销售额前 10 的客户」 both
took the Coder lane in a repo, and 「把这个发我」 was handed to a model with no
referent for 「这个」.

These tests pin the three behaviours that fix it, in the order a turn runs:

1. ``parse_intent`` reads the act, the slots, and whether the request can be
   executed at all;
2. an ambiguous request is answered with ONE question and **no model call**, and
   asked only once;
3. ``route_task(intent=...)`` puts a conversational request on the general lane
   even in a repo, while a coding word still wins.
"""
from __future__ import annotations

import asyncio
import importlib.util
import json
import sys
from pathlib import Path

import pytest

from kairos.core.message_bus import MessageBus
from kairos.intent import (
    ACT_ACT,
    ACT_ANSWER,
    ACT_DATA,
    ACT_FILE,
    ACT_STOP,
    ACT_UNKNOWN,
    clarify_question,
    parse_for_entrance,
    parse_intent,
    prompt_block,
    restatement,
)
from kairos.llm.base import LLMConfig, LLMResponse
from kairos.task_router import route_task

REPO = Path(__file__).resolve().parents[1]


def _repo_workspace(tmp_path: Path) -> Path:
    (tmp_path / ".git").mkdir()
    (tmp_path / "pyproject.toml").write_text("[project]\nname='x'\n", encoding="utf-8")
    (tmp_path / "main.py").write_text("x = 1\n", encoding="utf-8")
    return tmp_path


# --- parsing ----------------------------------------------------------------

@pytest.mark.parametrize("message,act", [
    ("2026 年的数据在哪儿", ACT_DATA),
    ("给我 excel 表格的报告", ACT_FILE),
    ("把这个发我", ACT_ACT),
    ("查一下上个月销售额前 10 的客户", ACT_DATA),
    ("停下", ACT_STOP),
    ("先别动，等我确认", ACT_STOP),
    ("重新做一版", ACT_ACT),
    ("谢谢", ACT_ANSWER),
    ("解释一下这个报错", ACT_ANSWER),
    ("重命名所有 .log 文件", ACT_ACT),
    ("总结一下这个 pdf 的第三章", ACT_ANSWER),
    ("写一份本周的项目周报，导出成 word", ACT_FILE),
])
def test_act_of_real_user_phrasings(message, act):
    assert parse_intent(message).act == act


def test_slots_are_extracted():
    frame = parse_intent("查一下上个月销售额前 10 的客户")
    assert frame.when == "上个月"
    assert "销售额" in frame.what, "the object is what the number is about"
    assert frame.needs_tool is True


@pytest.mark.parametrize("message,expected_object", [
    # A single-character particle (时 / 要 / 下 …) stripped with a substring
    # replace used to cut INSIDE real words, because Chinese has no word
    # spaces. The echoed object came out as 「登录超 间」 — the user reading
    # the agent's own restatement of their request, mangled.
    ("改一下登录超时时间", "登录超时时间"),
    ("整理会议纪要", "整理会议纪要"),
    ("把时间改成下午三点", "时间 下午三点"),
    ("新增一个用户导出功能", "新增 用户 功能"),
    ("统计一下今年的订单数量", "订单数量"),
])
def test_a_particle_never_cuts_inside_a_word(message, expected_object):
    """The object must survive the particle strip intact.

    This is the *user-visible* symptom of "the agent does not understand my
    request": the agent echoes the object back, and a mangled echo reads as
    a misread request even when the work that follows is right.
    """
    frame = parse_intent(message)
    assert frame.what == expected_object, (
        f"{message!r}: object came out as {frame.what!r}, "
        f"expected {expected_object!r}")
    for fragment in frame.what.split():
        # No orphan single characters left over from a cut word.
        assert len(fragment) >= 2 or fragment.isdigit(), (
            f"{message!r}: {fragment!r} is a fragment of a cut word")


def test_a_protected_word_is_never_cut():
    from kairos.intent import _PROTECTED_WORDS, _strip_object

    for word in ("功能", "纪要", "超时", "时间", "所有", "存在", "完成"):
        assert word in _PROTECTED_WORDS
        assert word in _strip_object(f"处理一下{word}")


def test_output_format_only_counts_when_framed_as_output():
    # "总结这个 pdf" names the INPUT: it is a question, not a request to write pdf.
    assert parse_intent("总结一下这个 pdf 的第三章",
                        has_attachment=True).wants_file is False
    assert parse_intent("把 report.md 转成 pdf").output_format == "pdf"
    assert parse_intent("把 report.md 转成 pdf").wants_file is True


def test_deictic_without_a_referent_is_ambiguous_and_with_one_is_not():
    bare = parse_intent("把这个发我")
    assert bare.ambiguous is True
    assert "这个" in clarify_question(bare)

    attached = parse_intent("把这个发我", has_attachment=True)
    assert attached.ambiguous is False


def test_a_bare_deliverable_noun_is_not_an_object():
    frame = parse_intent("给我 excel 表格的报告")
    assert frame.act == ACT_FILE
    assert frame.ambiguous is True, "a report ABOUT WHAT was never said"


def test_a_time_expression_is_not_a_pronoun():
    """「这个月还有多少预算」 has a date range, not a dangling 「这个」."""
    frame = parse_intent("这个月还有多少预算")
    assert frame.when == "这个月"
    assert frame.ambiguous is False


def test_stop_wins_over_everything():
    assert parse_intent("算了，不做了").is_stop
    # ... but only when the message really is a stop command.
    assert parse_intent("这个功能停了以后会怎样").is_stop is False


def test_restatement_names_the_parameters():
    echo = restatement(parse_intent("查一下上个月销售额前 10 的客户"))
    assert "时间=上个月" in echo
    assert "对象=" in echo


def test_prompt_block_states_the_contract():
    block = prompt_block(parse_intent("写一份本周的项目周报，导出成 word"))
    assert "要产出文件" in block
    assert "回述" in block
    assert "file_write" in block


# --- no-report discipline: the deliverable shape follows the request -------
# Regression for "不管输入什么，始终会忙于写报告". The intent parser was right
# all along; the bug was two-fold: the global work-discipline directive made
# "produce a file" the default action, and the intent block only pushed back
# for `answer`. Both halves are pinned here.

#: Messages whose correct answer is words, a code edit, or a queried result --
#: none of them asks for a written report. (message, expected act)
_NO_FILE_REQUESTS = [
    ("你好", ACT_ANSWER),
    ("解释一下这段代码", ACT_ANSWER),
    ("为什么测试挂了", ACT_ANSWER),
    ("ping", ACT_UNKNOWN),
    ("继续", ACT_UNKNOWN),
    ("1+1等于几", ACT_UNKNOWN),
    ("帮我看看这个 bug", ACT_ACT),
    ("改一下登录超时", ACT_ACT),
    ("查一下数据", ACT_DATA),
]

_NO_FILE_GUARD = ("不要写文件", "不要生成报告", "不要写报告")


@pytest.mark.parametrize("message,expected_act", _NO_FILE_REQUESTS)
def test_non_file_request_is_told_not_to_write_a_file(message, expected_act):
    frame = parse_intent(message)
    assert frame.act == expected_act, (message, frame.act)
    block = prompt_block(frame)
    assert any(guard in block for guard in _NO_FILE_GUARD), (message, block)
    assert "file_write" not in block, (message, block)


def test_file_request_still_requires_a_real_file():
    block = prompt_block(parse_intent("写个报告"))
    assert "要产出文件" in block
    assert "file_write" in block
    assert not any(guard in block for guard in _NO_FILE_GUARD)


def test_global_discipline_no_longer_forces_a_file_after_reading():
    """The clause that made every read-only turn end in a written file."""
    from kairos.agents.agent_parts.discipline import WORK_DISCIPLINE_DIRECTIVE

    text = WORK_DISCIPLINE_DIRECTIVE
    assert "下一轮必须开始写文件" not in text
    assert "直接开始产出文件" not in text
    # Replaced by an explicit 'shape follows the request' rule.
    assert "形态由请求决定" in text
    assert "用户没要文件时不要凭空写一份" in text


def test_no_progress_nudge_follows_the_request_type():
    """The injected-as-user-turn nudge must not order a file for a question.

    It rides in as the newest user message, so its weight is very high: a
    "must write a file" nudge on a greeting is what produced an unsolicited
    report after a few read-only turns.
    """
    from kairos.agents.agent_parts.progress import (
        CONCLUDE_NUDGE,
        NO_PROGRESS_NUDGE,
        nudge_for_intent,
    )

    # Act/file requests still get the side-effect nudge (keep the anti-spin fix).
    for message in ("改一下登录超时", "写个报告"):
        assert nudge_for_intent(parse_intent(message)) == NO_PROGRESS_NUDGE
    # Answers, lookups, greetings and unclassifiable input get the conclude nudge.
    for message in ("你好", "查一下数据", "1+1等于几", "ping"):
        assert nudge_for_intent(parse_intent(message)) == CONCLUDE_NUDGE
    # A missing frame fails safe toward concluding, never toward writing a file.
    assert nudge_for_intent(None) == CONCLUDE_NUDGE
    assert "不要写任何报告或文档" in CONCLUDE_NUDGE
    assert "file_write" not in CONCLUDE_NUDGE


def test_entrance_parse_sees_a_recent_deliverable(tmp_path):
    (tmp_path / "report.md").write_text("x", encoding="utf-8")
    frame = parse_for_entrance("重新做一版", project_root=tmp_path)
    assert frame.ambiguous is False, "a produced file IS the referent"


# --- routing ----------------------------------------------------------------

def test_conversational_request_goes_general_even_in_a_repo(tmp_path):
    workspace = _repo_workspace(tmp_path)
    decision = route_task(requirement="查一下上个月销售额前 10 的客户",
                          workspace=workspace,
                          intent=parse_intent("查一下上个月销售额前 10 的客户"))
    assert decision.uses_skeleton
    assert decision.source == "intent"


def test_coding_word_still_wins_over_intent(tmp_path):
    workspace = _repo_workspace(tmp_path)
    decision = route_task(requirement="为什么测试挂了", workspace=workspace,
                          intent=parse_intent("为什么测试挂了"))
    assert decision.route == "loop"
    assert decision.source == "coding_intent"


def test_stop_is_settled_by_the_router(tmp_path):
    decision = route_task(requirement="停下", workspace=_repo_workspace(tmp_path),
                          intent=parse_intent("停下"))
    assert decision.source == "intent"
    assert "stop" in decision.reason


def test_no_intent_keeps_the_old_decision(tmp_path):
    workspace = _repo_workspace(tmp_path)
    decision = route_task(requirement="你好，今天能做什么？", workspace=workspace)
    assert decision.route == "loop", "unchanged when no frame is passed"


# --- the turn: no model call for a stop or an ambiguity ---------------------

class _CountingProvider:
    """Stands in for the model; counts calls so 'no LLM call' is decidable."""

    def __init__(self):
        self.config = LLMConfig(provider="openai", model="stub", api_key="k",
                                base_url="https://api.example.com/v1")
        self.attempts = 0

    async def complete(self, messages, tools=None, temperature=None,
                       max_tokens=None):
        self.attempts += 1
        return LLMResponse(content="answer", model="stub")

    async def stream(self, messages, tools=None, temperature=None,
                     max_tokens=None):
        self.attempts += 1
        yield "answer"

    async def close(self):
        return None


def _coder(provider):
    from kairos.agents.roles.coder import Coder

    agent = Coder("test.coder", provider.config, MessageBus(), tools=[])
    agent._llm = provider
    return agent


def test_ambiguous_request_asks_once_without_calling_the_model():
    provider = _CountingProvider()
    agent = _coder(provider)

    async def go():
        first = await agent.chat("把这个发我", intent=parse_intent("把这个发我"))
        asked_after = provider.attempts
        # The user's answer to that question: the agent must now ACT on it, not
        # ask the same thing again.
        second = await agent.chat("report.md", intent=parse_intent("report.md"))
        return first, second, asked_after

    first, second, asked_after = asyncio.run(go())
    assert "这个" in first and "哪一份" in first
    assert asked_after == 0, "asking one question must cost nothing"
    assert second and second != first, "the answer must be acted on, not re-asked"


def test_stop_reply_needs_no_model_call():
    provider = _CountingProvider()
    agent = _coder(provider)
    reply = asyncio.run(agent.chat("停下", intent=parse_intent("停下")))
    assert "已停下" in reply
    assert provider.attempts == 0


# --- the eval set -----------------------------------------------------------

def _load_eval_module():
    path = REPO / "scripts" / "intent_eval.py"
    spec = importlib.util.spec_from_file_location("intent_eval_script", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_intent_eval_set_scores_above_90_percent():
    result = _load_eval_module().evaluate(legacy=False)
    assert result["total"] >= 40
    assert result["accuracy"] >= 0.9, (
        f"intent eval dropped to {result['accuracy']:.1%}: "
        + ", ".join(r["id"] for r in result["rows"] if not r["passed"]))


def test_the_legacy_path_is_measurably_worse():
    """The 'before' number is not folklore: same harness, pre-intent decision."""
    result = _load_eval_module().evaluate(legacy=True)
    assert result["per_field"]["act"] == 0.0
    assert result["accuracy"] < 0.2


def test_eval_set_is_a_fixture_with_expectations():
    payload = json.loads((REPO / "tests" / "fixtures" / "intent_eval.json")
                         .read_text(encoding="utf-8"))
    for case in payload["cases"]:
        assert case["expected_act"] in (
            ACT_STOP, ACT_ANSWER, ACT_FILE, ACT_DATA, ACT_ACT), case
        assert case["expected_lane"] in ("general", "coder")
        assert isinstance(case["expected_tool"], bool)
        assert isinstance(case["expected_clarify"], bool)


# --- the reply stays a reply, not a report ----------------------------------

def test_a_single_slot_request_is_not_asked_to_restate():
    """One slot means nothing to misread -- no restatement ceremony.

    The restatement exists so a misread PARAMETER is visible in one line.
    A request with one element has no parameter to misread, and asking the
    model to open every reply with a restatement of what was just asked is
    what made the replies feel heavy.
    """
    block = prompt_block(parse_intent("写一份项目周报"))
    assert "回述" not in block, block


def test_a_multi_slot_request_is_still_asked_to_restate():
    """Two slots: the wrong month is a real risk, so the echo earns its place."""
    block = prompt_block(parse_intent("写一份上个月的项目周报，导出成 word"))
    assert "回述" in block, block


def test_the_discipline_block_asks_for_a_short_reply():
    """The standing directive must not ask for a three-part report any more.

    Every agent and every chat turn carries this block, so a rule that
    demands "did / real result / what wasn't done" made every reply a
    report -- including a greeting.
    """
    from kairos.agents.agent_parts.discipline import WORK_DISCIPLINE_DIRECTIVE

    assert "结果先行" in WORK_DISCIPLINE_DIRECTIVE
    assert "聊天窗口不是文档" in WORK_DISCIPLINE_DIRECTIVE
    assert "三段" not in WORK_DISCIPLINE_DIRECTIVE
    # The block ships in every prompt of every session: it must stay short.
    assert len(WORK_DISCIPLINE_DIRECTIVE) <= 1500
