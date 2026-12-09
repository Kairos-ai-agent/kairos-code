"""B 方案：有实质进展的续跑不计次；以及"宣布了下一步却停下"会被追责。

覆盖方式说明（诚实边界）：
- 纯函数部分（承诺标记的识别）行为级验证；
- 装配部分用源码级守卫（与 tests/test_r37_ui_source.py 同一约定），
  因为构造一个可脚本化的 LLM 桩需要动用那个测试文件里的私有 harness，
  跨文件复用比这里钉位置更脆。
"""
from pathlib import Path

from kairos.agents import base as B

REPO_ROOT = Path(__file__).resolve().parents[1]


# --------------------------------------------------------------------------
# 1) 两个上限都存在，且生产性上限更大（有进展 = 更宽容）
# --------------------------------------------------------------------------

def test_productive_cap_is_larger_than_the_spin_cap():
    assert B.MAX_CHAT_CONTINUATIONS >= 1
    assert B.MAX_PRODUCTIVE_CONTINUATIONS > B.MAX_CHAT_CONTINUATIONS, (
        "a run that is producing real side effects must get more room than a "
        "run that is only investigating"
    )
    assert B.MAX_FOLLOW_THROUGHS >= 1


# --------------------------------------------------------------------------
# 2) 承诺标记：认第一人称的下一步，不认给用户的建议
# --------------------------------------------------------------------------

def test_first_person_promises_are_recognised():
    for text in ["先把原文取全，再据实纠正。",
                 "先看一下 ADR 列表，然后统一改。",
                 "接下来我会把 README 里的模块表改对。",
                 "I'll rewrite the module list next.",
                 "let me read the rest and then fix it"]:
        # 与实现一致：大小写不敏感（模型写 "I'll"，标记表是小写）
        assert any(m in text.lower() for m in B.FOLLOW_THROUGH_MARKERS), text


def test_second_person_suggestions_are_not_promises():
    for text in ["接下来你可以运行 npm run dev。",
                 "完成了，需要我继续吗？",
                 "All done. You can review the diff above."]:
        assert not any(m in text.lower() for m in B.FOLLOW_THROUGH_MARKERS), text


# --------------------------------------------------------------------------
# 3) 源码级守卫：装配必须真的在循环里
# --------------------------------------------------------------------------

def _code() -> str:
    # KairosAgent was split into base.py + agent_parts/*.py (chat.py holds the
    # continuation wiring). Read both so a source guard does not rot just
    # because a method moved to a mixin file.
    src = (REPO_ROOT / "kairos/agents/base.py").read_text(encoding="utf-8")
    parts = REPO_ROOT / "kairos/agents/agent_parts"
    if parts.is_dir():
        for p in sorted(parts.glob("*.py")):
            src += "\n" + p.read_text(encoding="utf-8")
    return "\n".join(l for l in src.splitlines() if not l.strip().startswith("#"))


def test_loop_grants_productive_continuations_without_spending_the_spin_budget():
    src = _code()
    assert "segment_made_progress = False" in src, "per-segment flag must be reset"
    assert "segment_made_progress = True" in src, "per-segment flag must be set"
    assert "productive_continuations += 1" in src
    assert "productive_continuations < MAX_PRODUCTIVE_CONTINUATIONS" in src
    # 生产性续跑必须排在"消耗式续跑"的判断之前，否则永远轮不到它
    i_productive = src.find("productive_continuations < MAX_PRODUCTIVE_CONTINUATIONS")
    i_spin = src.find("if continuations >= MAX_CHAT_CONTINUATIONS:")
    assert 0 < i_productive < i_spin, "productive branch must come first"


def test_a_promised_next_step_is_not_accepted_as_an_exit():
    src = _code()
    i = src.find("follow_nudge_active = True")
    assert i > 0, "the follow-through flag is never set"
    assert "FOLLOW_THROUGH_MARKERS" in src[:i + 400] or "FOLLOW_THROUGH_MARKERS" in src
    # 提示必须真的注入到请求里，并且排在语言锚点之前（锚点仍是最末）
    i_inject = src.find("content=FOLLOW_THROUGH_NUDGE")
    i_anchor = src.find("content=_lang_anchor")
    assert 0 < i_inject < i_anchor, (
        "the follow-through nudge must be injected into the request, before the "
        "language anchor so the anchor stays last"
    )


# --------------------------------------------------------------------------
# 4) 真实语料：用户截图里那句话必须被认出（固定短语表抓不住它）
# --------------------------------------------------------------------------

def test_the_exact_sentence_from_the_bug_report_is_a_promise():
    said = "我找到关键目标了：kairos.db（2.2MB）很可能就是会话历史库。我去读它。".lower()
    assert B._promises_action(said), "this is the sentence that was accepted as an exit"
    for ok in ["我来看一下配置。", "我接着改这两个文件。", "我现在去建目录。"]:
        assert B._promises_action(ok.lower()), ok


def test_pattern_does_not_fire_on_a_question_back_to_the_user():
    for bad in ["接下来你可以运行 npm run dev。", "完成了，需要我继续吗？",
                "要不要我把这份报告发给你？", "All done, you can review the diff."]:
        assert not B._promises_action(bad.lower()), bad


def test_history_scope_is_stated_honestly_and_forbids_reading_the_app_database():
    src = (REPO_ROOT / "kairos/agents/agent_parts/discipline.py").read_text(encoding="utf-8")
    # 措辞可变，原意不可丢：只见当前会话 + 不许直接翻库 + 出口指向工具
    assert "只能看到当前会话" in src
    assert "history_search" in src, "must point at the tool"
    assert "不要去直接读" in src or "不要去读" in src, "must still forbid reading the db"
    assert "kairos.db" in src, "the app's own database must be named explicitly"


# --------------------------------------------------------------------------
# 5) 执行意图是硬约束，不再依赖模型是否说出第一人称承诺
# --------------------------------------------------------------------------

def test_execution_intent_requires_a_real_tool_call():
    from kairos.agents.agent_parts.progress import (
        intent_requires_side_effect, intent_requires_tool,
    )
    from kairos.intent import parse_intent

    action = parse_intent("把这个配置改一下")
    assert action.act == "act", action.to_dict()
    assert intent_requires_tool(action)
    assert intent_requires_side_effect(action)

    for cmd in ("重写这个模块", "实现这个接口", "接入这个 SDK", "回滚这次改动"):
        frame = parse_intent(cmd)
        assert frame.act == "act", (cmd, frame.to_dict())
        assert intent_requires_tool(frame), cmd

    file_request = parse_intent("生成一份报告")
    assert file_request.act == "file", file_request.to_dict()
    assert intent_requires_tool(file_request)
    assert intent_requires_side_effect(file_request)

    greeting = parse_intent("你好")
    assert not intent_requires_tool(greeting)
    assert not intent_requires_side_effect(greeting)


def test_report_only_reply_is_held_by_intent_in_the_chat_loop():
    src = _code()
    assert "ACT_EXECUTION_NUDGE" in src, "execution nudge must exist"
    assert "intent_requires_tool(_exec_intent)" in src, (
        "a no-tool-call reply must be checked against the parsed intent"
    )
    assert "execution_nudges < MAX_FOLLOW_THROUGHS" in src, (
        "the enforcement must be bounded"
    )
    i_nudge = src.find("content=ACT_EXECUTION_NUDGE")
    i_anchor = src.find("content=_lang_anchor")
    assert 0 < i_nudge < i_anchor, (
        "the execution nudge must be injected before the language anchor"
    )


def test_general_lane_enforces_execution_intent_too():
    src = (REPO_ROOT / "kairos/skeleton/general_tools.py").read_text(
        encoding="utf-8")
    assert "_needs_execution_tool(intent)" in src
    assert "execution_recoveries < GENERAL_CHAT_PROMISE_RECOVERIES" in src
    assert "content=ACT_EXECUTION_NUDGE_LOCAL" in src
    service = (REPO_ROOT / "kairos/skeleton/service.py").read_text(
        encoding="utf-8")
    assert "round_out=round_out, intent=intent" in service, (
        "the parsed intent must reach the general tool loop"
    )
