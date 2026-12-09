"""Nudge policy: is this turn *working*, or just talking about it?

Extracted from ``kairos/agents/base.py`` (which had grown past 1600 lines with
the chat loop, the tool loop and these predicates interleaved). Nothing here
touches the agent: every function is a pure judgement on text or on one tool
call, which is what makes it testable without standing up a model.

Two judgements, both learned the hard way:

* **a promise is not an action** -- "我先读一下再改" followed by no tool call
  used to be accepted as the final answer, so the work never happened. A turn
  that announces an action and then stops is nudged, at most
  ``MAX_FOLLOW_THROUGHS`` times.
* **investigation is not progress** -- ``ls`` / ``cat`` / ``git status`` in a
  ``terminal`` call cannot change state, so a run made only of those is
  spinning. Counting them as progress reset the streak and the no-progress
  nudge never fired.

Both lean the same way: an *unknown* tool counts as progress. A false nudge is
worse than silence.
"""
from __future__ import annotations

import re

# How many times the loop may call the model out on its own promise ("I'll
# read the rest and then fix it") when that turn emitted no tool call at
# all. Small on purpose: it finishes a sentence, it does not argue.
MAX_FOLLOW_THROUGHS = 2

# First-person announcements of an imminent action. Deliberately narrow:
# second-person suggestions ("接下来你可以...") are NOT a promise.
FOLLOW_THROUGH_MARKERS = (
    "先把", "先读", "先看", "先取", "先做", "先分析", "先评估", "先整理",
    "先生成", "接下来我", "然后我", "我将", "我会",
    "现在去", "这就去", "马上", "立刻就", "let me ", "i'll ", "i will ",
    "i am going to ", "next, i",
)

# Injected as the newest user turn when the model promised an action and then
# ended its turn without doing it.
# The tuple above misses how models actually talk: "\u6211\u53bb\u8bfb\u5b83\u3002" matched
# no marker, so the promise was accepted as an exit. The pattern below covers
# a first-person subject + motion/intent + action. Second person is excluded
# on purpose -- "\u63a5\u4e0b\u6765\u4f60\u53ef\u4ee5..." is not a promise.
_NL = chr(10)
FOLLOW_THROUGH_PATTERN = re.compile(
    "(?:^|[^\u4f60\u60a8\u628a\u5c06\u8ba9])(?:\u6211|\u54b1)[^\u3002\uff01\uff1f!?" + _NL + "]{0,4}"
    "(?:\u53bb|\u6765|\u5148|\u5c06|\u4f1a|\u8981|\u73b0\u5728|\u9a6c\u4e0a|\u7acb\u523b|\u63a5\u7740|\u7136\u540e|\u8fd9\u5c31)"
    "[^\u3002\uff01\uff1f!?" + _NL + "]{0,8}"
    "(?:\u8bfb|\u770b|\u67e5|\u641c|\u627e|\u6539|\u5199|\u5efa|\u8dd1|\u6267\u884c|\u4fee|\u53d6|\u6253\u5f00|\u8bfb\u53d6|\u6e05\u7406|\u8fd0\u884c|\u9a8c\u8bc1|\u8bd5|\u6574|\u505a|\u8bc4\u4f30|\u5206\u6790|\u6574\u7406|\u751f\u6210|\u62a5\u544a)",
    re.IGNORECASE,
)




def _promises_action(text: str) -> bool:
    """True when the message commits the model itself to an imminent action."""
    return bool(FOLLOW_THROUGH_PATTERN.search(text))


FOLLOW_THROUGH_NUDGE = (
    "你上一条说要动手（“先…再…”），但这一轮没有发出任何工具调用。\n"
    "现在立刻把它做掉——不要再解释计划，不要复述上一轮，直接发出工具调用，"
    "把该改的文件改掉，然后再说结果。"
)

# The intent parser has already decided the message is an execution request.
# A report-only reply is then a protocol violation, not a stylistic choice —
# so it is held to the work even when the model never used a first-person
# promise we could detect. This is the deterministic half of act-first.
ACT_EXECUTION_NUDGE = (
    "这条请求已被判定为「要动手执行」，但你只回了文字，没有发出任何工具调用。\n"
    "现在立刻发出真实工具调用，把用户点名的事做完；不要写评估报告，"
    "不要把计划贴进聊天窗口，也不要问是否继续。做完再用一两句话报结果。"
)


def intent_requires_tool(intent) -> bool:
    """Whether a parsed frame needs at least one real tool call to be answered."""
    if intent is None:
        return False
    act = str(getattr(intent, "act", "") or "")
    if bool(getattr(intent, "needs_tool", False)):
        return True
    if act in ("act", "file", "data"):
        return True
    # A short confirmation ("行" / "继续" / "改") sets needs_tool=False on
    # purpose (it inherits the prior turn's need, which the parser no longer
    # holds), so without this branch it never required a tool: the model could
    # answer "好的" and the acknowledged work simply never happened, with the
    # follow-through nudge structurally unable to fire.
    return act == "confirm"


def intent_requires_side_effect(intent) -> bool:
    """Whether the frame needs a state-changing tool, not merely a lookup."""
    if intent is None:
        return False
    return str(getattr(intent, "act", "") or "") in ("act", "file")

# Consecutive turns allowed to consist only of read-only tools before the loop
# stops treating investigation as progress. Two catches the read/read/read spin
# without firing on a single exploratory turn.
NO_PROGRESS_NUDGE_TURNS = 2

# Injected as the newest user turn once the read-only streak hits the threshold.
# Deliberately blunt: the model's failure mode was to keep investigating and
# then ask to be told to start, so this takes the question away.
NO_PROGRESS_NUDGE = (
    "你已经连续几轮只做只读调查（读文件 / 搜索 / 看 git），没有产出任何文件。"
    "调查到此为止。\n"
    "这一轮必须开始产生真实的副作用：用 file_write / file_edit_replace / "
    "multi_edit 写文件，或用 terminal 执行会落地结果的命令。\n"
    "不要再读一遍，不要再问用户是否继续，也不要请求批准——用户已经授权，"
    "直接动手，做完再汇报。"
)

#: For requests that only need words (a question, a lookup, a greeting), the
#: read-only streak means the model is *over*-investigating, not under-working.
#: Nudging it to "write a file" here is what turned every chat into a report:
#: the user asked a question and the model, told it "must produce a file",
#: invented one. The correct nudge is to stop reading and answer.
CONCLUDE_NUDGE = (
    "你已经连续几轮只读调查，但这条请求只要一个答复、不需要产出文件。\n"
    "调查到此为止：现在直接用已有的信息给出答案，不要再读文件、不要再搜索。"
    "除非用户明确要文件，否则不要写任何报告或文档——一句话答复就是交付。"
)


def nudge_for_intent(intent) -> str:
    """Pick the no-progress nudge that fits the request type.

    ``act`` / ``file`` requests need real side effects, so they keep the
    write-it-down nudge. Everything else (``answer`` / ``data`` /
    ``unknown``) needs the model to stop investigating and conclude -- a file
    was never the deliverable. A missing/unknown frame defaults to the
    concluding nudge: forcing a file on a request we cannot even classify is
    exactly the failure this split exists to prevent.
    """
    act = getattr(intent, "act", "") if intent is not None else ""
    if act in ("act", "file"):
        return NO_PROGRESS_NUDGE
    return CONCLUDE_NUDGE


def _tool_makes_progress(name: str) -> bool:
    """True when a tool call can change state (write / edit / run), not just read.

    The read-only set is the same one ``coder_modes`` uses to strip tools in
    read-only mode, so "investigation" means the same thing in both places. An
    unclassifiable tool counts as progress: firing the nudge on a tool we do not
    understand would be worse than staying quiet. Imported lazily so this module
    keeps no import-order coupling with the tool-layer modules.
    """
    try:
        from kairos.coder_modes import _is_read_only
        return not _is_read_only(name)
    except Exception:  # noqa: BLE001 - the chat loop must never break on this
        return True


# Shell tools whose state effect depends on the COMMAND, not the tool name.
_SHELL_TOOLS = frozenset({"terminal", "shell", "bash", "exec", "run_command"})

# Verbs that only look around. A turn made of these is investigation.
_READ_ONLY_VERBS = frozenset({
    "ls", "dir", "cat", "type", "head", "tail", "grep", "rg", "find", "fd",
    "pwd", "wc", "which", "where", "echo", "env", "stat", "file", "du", "df",
    "tree", "sort", "uniq", "date", "whoami", "hostname", "locate", "column",
})

# Anything that writes, deletes or moves wins over the verb list.
_WRITE_MARKERS = (" > ", " >> ", " 2> ", "| tee", " tee ", "set-content",
                  "out-file", "add-content", "new-item", "remove-item",
                  " rm ", " rm -", " del ", " mv ", " copy ", " cp ", " mkdir ",
                  " touch ", " chmod ", " chown ", " truncate ", " >>", ">")


def _terminal_command_is_read_only(command: str) -> bool:
    """True when a shell command only reads (no write verb, no redirection)."""
    cmd = (command or "").strip()
    if not cmd:
        return False
    low = cmd.lower()
    for marker in _WRITE_MARKERS:
        if marker in " " + low + " ":
            return False
    # git: only the inspecting subcommands count as reading.
    first = low.split()[0]
    if first == "git":
        parts = low.split()
        sub = parts[1] if len(parts) > 1 else ""
        return sub in {"status", "log", "diff", "show", "branch", "remote",
                       "rev-parse", "describe", "ls-files", "blame", "tag",
                       "--version"}
    return first in _READ_ONLY_VERBS


def _call_makes_progress(name: str, arguments: dict | None) -> bool:
    """Progress = the call can change state, judged per call, not per tool name.

    A ``terminal`` call running ``ls`` / ``cat`` / ``git status`` is
    investigation: treating it as progress reset the read-only streak every
    turn, so the no-progress nudge never fired and a pure-audit run burned the
    whole turn budget and stopped mid-work. Unknown tools and unknown commands
    still count as progress -- a false nudge is worse than silence.
    """
    if name in _SHELL_TOOLS and isinstance(arguments, dict):
        cmd = arguments.get("command") or arguments.get("cmd") or ""
        if isinstance(cmd, str) and cmd.strip():
            return not _terminal_command_is_read_only(cmd)
    return _tool_makes_progress(name)
