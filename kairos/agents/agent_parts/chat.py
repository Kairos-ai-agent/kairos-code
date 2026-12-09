"""Mixin AgentChatMixin — split from kairos/agents/base.py."""
from __future__ import annotations

import asyncio
import logging
import os
import time
from typing import Any, List, Optional

from kairos.agents.agent_parts.discipline import (
    LANGUAGE_USER_ANCHOR,
    WORK_DISCIPLINE_DIRECTIVE,
    needs_language_anchor,
    output_style_directive,
)
from kairos.agents.agent_parts.llm import publish_tool_call, screen_model_tool_call
from kairos.agents.agent_parts.progress import (
    ACT_EXECUTION_NUDGE,
    FOLLOW_THROUGH_MARKERS,
    FOLLOW_THROUGH_NUDGE,
    MAX_FOLLOW_THROUGHS,
    NO_PROGRESS_NUDGE_TURNS,
    _call_makes_progress,
    _promises_action,
    intent_requires_side_effect,
    intent_requires_tool,
    nudge_for_intent,
)
from kairos.agents.agent_parts.tools import REPEAT_CALL_NUDGE
from kairos.agents.identity import KAIROS_IDENTITY
from kairos.context_governor import shrink_for_overflow
from kairos.core.message_bus import Message, MessageBus
from kairos.llm.base import LLMConfig, LLMMessage
from kairos.llm.errors import is_context_length_error
from kairos.tools.base import ToolResult, failure_kind_of
from kairos.turn_outcome import TIMEOUT_MARKER
from kairos.voice_text import VOICE_REPLY_DIRECTIVE

logger = logging.getLogger(__name__)

# The agent used to stop three turns in a row asking the same question
# ("commit these files first, or continue?") while the user was typing 继续做 --
# the answer was already on the screen. Stated in both prompt branches.
ACT_DONT_ASK_DIRECTIVE = (
    "### 怎么干活\n"
    "- 用户的指令就是授权。他说了「继续」「直接做」「按你的判断做」，那就是许可："
    "执行，然后汇报结果。\n"
    "- 「继续 / 行 / 改」这类短确认指的是上一条消息里问过的那件事；如果对话里"
    "没有待办对象，就只当寒暄回一句，不要自己找活干。\n"
    "- 同一个问题不要问第二遍。问过一次、用户答过了，这个问题就关闭了——即使你心里"
    "还不确定，也按他给的方向做，并在汇报里说明你的假设。\n"
    "- 文档里给了多个可选范围时（例如「做 §1，或 §1–§3，视时间而定」），不要回头问"
    "用户选哪个：挑能覆盖后续步骤的那个（超集，例如 §1–§3）直接做，并在结尾总结里"
    "一句话说明你选了哪个范围。\n"
    "- 先自己查：读文件、跑只读命令、看 git 状态。只有答案确实不在磁盘上、"
    "且动作不可逆时才开口问。\n"
    "- 汇报时说清楚改了哪些文件、结果是什么，而不是你考虑过什么。"
)


def _host_execution_environment() -> str:
    """One short, factual block about how terminal commands actually run here.

    The agent kept guessing the shell wrong on Windows — it wrote POSIX syntax
    where only cmd worked, and (worse) the tool used to fall through to cmd and
    leave directories named ``-p`` behind. Stating the real environment once, in
    the same place as the other operating rules, stops the guessing.
    """
    if os.name != "nt":
        body = ("- 本机是类 Unix 系统；terminal 通过 sh 执行"
                "（`mkdir -p`、`&&`、`|`、`>`、`$VAR` 可用）。\n")
    else:
        bash = None
        try:
            from kairos.tools.terminal import _find_git_bash
            bash = _find_git_bash()
        except Exception:  # noqa: BLE001 - the prompt must never break
            bash = None
        if bash:
            body = ("- 本机是 Windows；terminal 通过 git-bash 执行，"
                    "`mkdir -p a/b/c`、`&&`、`|`、`>`、`$VAR` 都可用。"
                    "不要假设 cmd，也不要用 `mkdir a\\b\\c` 这类 cmd 语法。\n")
        else:
            body = ("- 本机是 Windows，且未找到 git-bash：terminal 没有 POSIX shell，"
                    "不要用 `mkdir -p` / `&&` / `$VAR`；只有 cmd 语义，"
                    "建多级目录用 `mkdir a\\b\\c`。\n")
    body += "- 写文件用 file_write 工具，不要用 shell 重定向（`>` / `>>`）。"
    return "### 本机执行环境\n" + body


HOST_EXECUTION_ENVIRONMENT = _host_execution_environment()




class AgentChatMixin:
    # Attributes contributed by the concrete ``KairosAgent`` (which inherits
    # this mixin). They are assigned in ``KairosAgent.__init__`` (or in a
    # sibling mixin), so mypy cannot see them on ``self`` here unless we
    # declare them. Typed as the real runtime types where known.
    #
    # NOTE: a name declared here MUST be declared with the SAME type in every
    # sibling mixin that also declares it — mypy rejects a concrete class
    # whose bases disagree on an attribute's type.
    _lock: asyncio.Lock
    _llm: Any
    project_id: Optional[str]
    # Optional: the orchestrator injects itself onto the agent when it wants
    # project context. Declared without a value on purpose — the attribute
    # stays absent until injected, which is what the ``try/except
    # AttributeError`` below relies on.
    _orchestrator: Any
    # Names the moved-in ``_chat_impl`` / ``_publish_chat_continuation`` /
    # ``_chat_wrapup_summary`` read from the concrete ``KairosAgent`` or a
    # sibling mixin. Declared here, without values, so mypy can check this
    # mixin standalone — the same convention the other mixins use. A name
    # declared here MUST keep the SAME type in every sibling mixin that
    # also declares it. Methods from sibling mixins are declared ``Any``.
    agent_id: str
    message_bus: MessageBus
    _llm_config: LLMConfig
    _memory: List[LLMMessage]
    status: Any
    tools: List[Any]
    current_turn: int
    total_turns: int
    current_tool: Optional[str]
    temperature: Optional[float]
    MAX_CHAT_TURNS: int
    _chat_continuations: int
    _chat_completion: Any
    _dispatch_tool: Any
    _elided_memory: Any
    _fit_request_budget: Any
    _get_tool_schemas: Any
    _llm_timeout_label: Any
    _llm_timeout_s: Any
    _maybe_summarize_memory: Any
    _note_call_signature: Any
    _prefetch_parallel_reads: Any
    _recover_context_overflow: Any
    _sanitize_memory: Any
    _seed_memory_from_history: Any
    _summary_messages: Any
    _traced_llm_call: Any
    _truncate_memory: Any

    async def chat(self, message: str, *, voice_mode: bool = False,
                   intent: Any = None) -> str:
        """Direct chat with this agent (for UI interaction).

        ``voice_mode`` tells the agent its answer will be read aloud, so it
        writes for the ear — short, no Markdown — instead of leaving the
        interface to trim a wall of text into something sayable.

        ``intent`` is the :class:`kairos.intent.IntentFrame` for ``message``
        (parsed by the entrance, see ``api/routes/projects.py``). It lets the
        turn answer the *kind* of request the user made — and settle a stop or
        an ambiguous request without spending a model call at all. ``None``
        keeps the previous behaviour exactly.

        Every call is recorded on an LLM timeline
        (:mod:`kairos.llm.timeline`) and logged once when the turn ends:
        how many requests the message cost and how long the first visible
        output took. That is the "reaction speed" number, per turn.
        """
        from kairos.llm import timeline

        async with self._lock:
            with timeline.record_turn(label=str(getattr(self, "agent_id", "chat"))):
                return await self._chat_impl(message, voice_mode=voice_mode,
                                             intent=intent)

    async def agenerate(self, prompt: str) -> str:
        """Single-shot completion with NO memory/tool side effects.

        Used by post-loop self-reflection (``kairos.reflection.run_reflection``
        looks for ``agenerate``/``generate``). Deliberately bypasses
        ``self._memory`` and the tool loop so reflection can't pollute the
        agent's conversation state. Returns "" on failure (never raises).
        """
        try:
            resp = await self._llm.complete(
                [LLMMessage(role="user", content=prompt)]
            )
            return resp.content or ""
        except Exception:  # noqa: BLE001
            logger.debug("agenerate failed", exc_info=True)
            return ""

    def _chat_intent_reply(self, intent: Any) -> str:
        """A reply an intent frame settles *without* a model call.

        Two cases, both of which used to cost a full reasoning-model turn:

        * **stop** — the user said 停下; the answer is "stopped", not a chat
          about stopping.
        * **ambiguous** — 「把这个发我」 with nothing to point at. The rule is
          *ask one question first*, and asking costs nothing. It is asked ONCE:
          the flag remembers, so the follow-up message (the user's answer) is
          executed instead of being met with the same question again.
        """
        if intent is None:
            return ""
        if getattr(intent, "is_stop", False):
            self._awaiting_clarify = False
            return "已停下：这一轮不会再有新的动作。要接着做就说一声。"
        if getattr(intent, "ambiguous", False):
            if getattr(self, "_awaiting_clarify", False):
                # We already asked; the user answered (or repeated themselves).
                # Execute with what we have rather than asking forever.
                self._awaiting_clarify = False
                return ""
            from kairos.intent import clarify_question

            question = clarify_question(intent)
            if question:
                self._awaiting_clarify = True
                return question
        self._awaiting_clarify = False
        return ""

    @staticmethod
    def _chat_intent_block(intent: Any) -> str:
        """The prompt block that turns a parsed frame into an explicit contract."""
        if intent is None:
            return ""
        from kairos.intent import prompt_block

        return prompt_block(intent)

    def _chat_base_prompt(self) -> str:
        """The full role prompt this agent was built with.

        The UI chat path used to assemble its own prompt — identity plus a
        "respond conversationally to the user's message. Use tools when
        helpful." line — and never read ``self.system_prompt``, so the Coder
        role prompt (read before you write / smallest change / verify by
        running the tests / cite your work / don't ask) never reached a chat
        turn and the agent answered like a support bot instead of working.
        ``self.system_prompt`` already carries the identity and the work
        discipline (see kairos/agents/base.py), so it *is* the base here.

        A caller that builds the mixin without a ``system_prompt`` (test stubs)
        still gets a usable prompt: the same identity + discipline composition
        the base class uses, never an empty string.
        """
        base = getattr(self, "system_prompt", "") or ""
        if base:
            return base
        return f"{KAIROS_IDENTITY}\n\n{WORK_DISCIPLINE_DIRECTIVE}"

    def _chat_supplementary_blocks(self, base: str) -> list[str]:
        """The standing operating rules, minus whatever the base already has.

        The discipline block is injected into ``self.system_prompt`` by the
        base class (kairos/agents/base.py), so appending it here unconditionally
        would print it twice in the same prompt. Each block is added only when
        the base does not already carry it.
        """
        return [
            block
            for block in (WORK_DISCIPLINE_DIRECTIVE,
                          ACT_DONT_ASK_DIRECTIVE,
                          HOST_EXECUTION_ENVIRONMENT,
                          output_style_directive())
            if block and block not in base
        ]

    def _build_chat_system_prompt(self, user_message: str = "") -> str:
        """Build a project-aware system prompt for single-turn chat.

        R38.6.4 #1+#2+#6: without this, ``chat()`` was a stateless
        "You are a helpful assistant" call. With this, the Coder
        knows which project it's in, the AGENTS.md rules, the
        most recent loop conclusions, the project-level preferences
        and known fixes — so a casual "what does this function
        do?" or "fix this bug" gets a real, project-grounded answer.

        R44: it now also carries the two blocks the run/loop lane had and chat
        did not — **cross-session memory recall** and **skills** (see
        ``_dynamic_context_blocks``). Both are keyed on ``user_message``, the
        thing being answered, instead of on a task object chat never has.
        Consequence before this: the conversation lane was measurably less
        informed than the loop lane on the same project, and a skill installed
        in ``.kairos/skills`` simply did not exist while chatting.

        The base is the agent's own role prompt (``self.system_prompt``),
        so a chat turn is answered with the same operating rules the loop
        turns use; this method only *adds* project context and the standing
        directives on top of it.

        Every field is best-effort: if the work_dir doesn't exist,
        the orchestrator is gone, or persistence returns an empty
        list, we degrade silently rather than raise. The chat call
        must never break because context is missing.
        """
        base = self._chat_base_prompt()
        rules = self._chat_supplementary_blocks(base)

        # Cross-session memory + skills, keyed on what the user just asked.
        # Appended to the role prompt for every project — including the
        # no-project case, where the shared memory store still has lessons.
        #
        # `getattr` rather than a direct call: this mixin is mounted on its own
        # in a few tests and by callers that do not carry the memory mixin, and
        # the contract of this method is that missing context degrades, never
        # raises.
        # Cross-session memory + skills, keyed on what the user just asked.
        # Chat builds its system prompt once per chat() call (outside the tool
        # loop), so unlike the run/loop lane it does not rebuild messages[0]
        # on every LLM request. Keep the dynamic blocks here, but fence them:
        # recalled text must never be readable as a fresh user instruction.
        collect = getattr(self, "_dynamic_context_blocks", None)
        dynamic = collect(title=user_message[:200], description="") if collect else []
        from kairos.memory.context_fence import build_memory_context_block
        fenced_dynamic = [build_memory_context_block(d) for d in dynamic if d]

        if not self.project_id:
            # No project context: the role prompt plus the standing rules.
            tail = ("\n\n".join([*rules, *fenced_dynamic])
                    if (rules or fenced_dynamic) else "")
            return base + ("\n\n" + tail if tail else "")
        try:
            orch = self._orchestrator  # injected by orchestrator
        except AttributeError:
            orch = None
        project = None
        if orch is not None:
            try:
                project = orch.get_project(self.project_id)
            except Exception:
                project = None
        wd = ""
        if project is not None:
            wd = (getattr(project, "work_dir", None)
                  or str(getattr(project, "workspace", "")))

        blocks: list[str] = []

        # 1) project identity
        if project is not None:
            name = getattr(project, "name", "") or project.id
            desc = (getattr(project, "description", "") or "").strip()
            # "You are the Coder for project X" made the model think its
            # *identity* was a Coder environment (it answered "I am Claude,
            # running in a Coder environment"). It is a role in this project,
            # not who it is — the identity is stated in ``base`` above.
            head = f'You are working as the Coder for project {name}.'
            if desc:
                head += f"  {desc[:200]}"
            blocks.append(head)

        # 2) AGENTS.md content (cap 2k chars)
        try:
            from pathlib import Path as _P
            agents_md = _P(wd) / "AGENTS.md"
            if agents_md.is_file():
                txt = agents_md.read_text(
                    encoding="utf-8", errors="replace")
                blocks.append("### AGENTS.md (excerpt)\n"
                              + txt[:2000])
        except Exception:
            pass

        # 3) Recent loop conclusions + known issues (auto-memory)
        if orch is not None and hasattr(orch, "_db"):
            db = orch._db
            try:
                rounds = db.load_loop_rounds(
                    self.project_id, limit=3) or []
            except Exception:
                rounds = []
            if rounds:
                lines = ["### Recent loop conclusions"]
                for r in rounds:
                    cs = (r.get("coder_summary") or "").strip()
                    if cs:
                        lines.append(
                            f"- R{r.get('round','?')}: {cs[:200]}")
                if len(lines) > 1:
                    blocks.append("\n".join(lines))
            # working_fixes rows: the old path read ``db.conn`` — a
            # Persistence has no such attribute — and selected columns that
            # do not exist, so it raised AttributeError on every call and was
            # swallowed; the "Known issues to avoid" block never appeared.
            # Use the real accessor and the real schema instead.
            try:
                wf_rows = db.list_working_fixes(self.project_id, limit=5)
            except Exception:
                logger.debug("chat prompt: list_working_fixes failed", exc_info=True)
                wf_rows = []
            if wf_rows:
                lines = ["### Known issues to avoid"]
                for row in wf_rows:
                    sev = (row.get("issue_category") or "general")
                    sig = (row.get("from_signature") or "")[:80]
                    fix = (row.get("fix_body") or "")[:120]
                    lines.append(f"- [{sev}] {sig} — fix: {fix}")
                blocks.append("\n".join(lines))

        # How to work and how to report it, plus which shell this machine
        # actually has (git-bash vs no bash at all) — stated once per chat
        # turn, and only for the blocks the role prompt does not already
        # carry (see _chat_supplementary_blocks).
        blocks.extend(rules)

        # 4) assemble. Blocks are markdown sections, so they are separated by
        # a blank line — joining them with a single space ran "## Heading" into
        # the previous sentence.
        if blocks:
            ctx = "\n\n".join(blocks)
            system = (f"{base}\n\n"
                      f"You have the following project context:\n"
                      f"{ctx}")
        else:
            system = base
        # Memory + skills go last: they are the least authoritative of the
        # context blocks and the most likely to be stale (see the drift warning
        # inside the recall block).
        if fenced_dynamic:
            system = system + "\n\n" + "\n\n".join(fenced_dynamic)
        return system

    async def _chat_impl(self, message: str, *, voice_mode: bool = False,
                         intent: Any = None) -> str:
        """Internal chat implementation (called with lock held)."""
        # Context must survive a restart: this lane kept its turns only in
        # RAM, so a reopened app window (or a settings change rebuilding the
        # agents) answered with amnesia while the thread still showed the
        # old conversation from the DB. Adopt the persisted thread when this
        # instance has no turns yet; a mid-conversation agent keeps its
        # richer RAM context. See AgentMemoryMixin._seed_memory_from_history.
        self._seed_memory_from_history(message)
        user_msg = LLMMessage(role="user", content=message)
        self._memory.append(user_msg)

        tool_schemas = self._get_tool_schemas()

        # Use conversational prompt for chat mode (not task-specific JSON prompt).
        # The user's message is passed in so cross-session memory recall and
        # skill matching have something to match on — the run lane keys those on
        # the task, and chat has no task.
        chat_system = self._build_chat_system_prompt(message)
        # The intent contract rides the system prompt: what kind of request this
        # is, the parameters to echo back, and what "done" means for it. A stop
        # or an unanswerable ambiguity is settled here, with no model call.
        if intent is not None:
            settled = self._chat_intent_reply(intent)
            if settled:
                self._memory.append(LLMMessage(role="assistant", content=settled))
                await self.message_bus.publish(Message(
                    sender=self.agent_id, topic="agent.chat",
                    content=settled, msg_type="text",
                    metadata={"intent": intent.to_dict(),
                              "settled_without_llm": True},
                ))
                return settled
            block = self._chat_intent_block(intent)
            if block:
                chat_system = f"{chat_system}\n\n{block}"
        if voice_mode:
            # Ask for a speakable answer up front. The interface also filters
            # whatever it synthesizes, but this is what makes the reply itself
            # brief — a long answer read aloud badly is still a bad answer.
            chat_system += VOICE_REPLY_DIRECTIVE

        # R4: bound the WHOLE turn, not just one model call. Tool rounds,
        # terminal timeouts, continuation segments and reasoning-only retries
        # all spend the same clock; a graceful stop here publishes a terminal
        # reply instead of leaving the browser on "thinking" forever.
        _chat_budget_s = _chat_total_budget_s()
        _chat_deadline = (time.monotonic() + _chat_budget_s
                          if _chat_budget_s > 0 else None)
        budget_exceeded = False
        self.current_turn = 0
        self.total_turns = self.MAX_CHAT_TURNS
        # How many extra budgets this chat has been granted. Reset per call so a
        # fresh chat reports 0; telemetered on ``agent.progress``.
        self._chat_continuations = 0
        last_response = None
        # What the tools actually did this turn. A model that only ever asks for
        # tools -- deepseek-flash does exactly this when the ask is "go do it" --
        # burns every turn of the cap and never writes a closing sentence. That
        # used to surface as the generic "no content / check your model name and
        # API Key" notice: wrong, and it hid the fact that the work was done.
        performed: list = []
        # The subset of the above whose tool can actually change state. When
        # this is empty the run was investigation-only, and the closing notice
        # must not claim "changes are in the working directory".
        progress_tools: list = []
        # Continuations granted, the read-only streak driving the no-progress
        # nudge, and whether the nudge is currently active. Local, not instance
        # state: a chat call may run on a harness that skipped ``__init__``
        # (see tests/test_voice_mode_prompt.py), so nothing here may depend on
        # attributes set only by the constructor.
        continuations = 0
        productive_continuations = 0
        follow_throughs = 0
        follow_nudge_active = False
        execution_nudges = 0
        execution_nudge_active = False
        read_only_streak = 0
        nudge_active = False
        # Set when the same tool call repeats with identical arguments; the
        # next request then ends with the "change strategy" line.
        repeat_nudge_active = False
        # The reply-language anchor is re-stated on EVERY request as the
        # newest message the model reads. A one-shot anchor on the user's
        # turn gets buried under English tool output within a few turns,
        # and the model starts narrating in English again.
        _lang_anchor = LANGUAGE_USER_ANCHOR if needs_language_anchor(message) else ""
        # The turn number the user sees: it keeps climbing across continuations
        # so "Turn 11" is honest, and ``total_turns`` grows with it. The cap is
        # internal; the visible progress never goes backwards.
        turn = 0
        while True:
            # One budget of MAX_CHAT_TURNS. ``exhausted`` stays True only if
            # every turn carried a tool call (the model never converged) -- the
            # exact case the old code ended on, mid-work, with a wrap-up.
            exhausted = True
            segment_made_progress = False
            for _ in range(self.MAX_CHAT_TURNS):
                turn += 1
                self.current_turn = turn
                # R4: no new model call once the turn's wall clock is spent.
                # ``exhausted=False`` ends the continuation loop below so we
                # go straight to the terminal reply instead of granting yet
                # another fresh budget of tool rounds.
                if _chat_deadline is not None and time.monotonic() >= _chat_deadline:
                    budget_exceeded = True
                    exhausted = False
                    break
                # Fold the older turns into the running summary BEFORE
                # truncation drops them. Without this the chat lane compacted
                # destructively: `_truncate_memory` popped from the head and
                # nothing replaced what it removed, so a long conversation
                # forgot the request it started with (the run/loop lane has
                # always summarised — chat never did).
                await self._maybe_summarize_memory(turn)
                self._truncate_memory()
                messages = (
                    [LLMMessage(role="system", content=chat_system)]
                    # The summary of turns already dropped from the window.
                    + self._summary_messages()
                    + self._sanitize_memory(self._elided_memory())
                )
                # The no-progress nudge rides the request as the newest user
                # turn, so it is the last instruction the model reads before it
                # answers. It is not part of ``chat_system``: a nudge is a
                # moment, not a standing rule.
                if nudge_active:
                    # The nudge has to fit the request: telling a "你好" or a
                    # "查一下数据" to "must write a file" is what turned every
                    # chat into a report. Only act/file requests need a real
                    # side effect; the rest are told to stop reading and answer.
                    # Entrances that call chat() directly (some IM lanes, tests)
                    # pass no frame, so parse the message here rather than
                    # failing open to "answer" for an action request.
                    nudge_intent = intent
                    if nudge_intent is None:
                        try:
                            from kairos.intent import parse_intent as _parse_intent

                            nudge_intent = _parse_intent(message)
                        except Exception:  # noqa: BLE001 - nudge must never break a turn
                            nudge_intent = None
                    nudge_text = nudge_for_intent(nudge_intent)
                    messages = messages + [LLMMessage(role="user", content=nudge_text)]
                if follow_nudge_active:
                    messages = messages + [LLMMessage(role="user", content=FOLLOW_THROUGH_NUDGE)]
                    follow_nudge_active = False
                if execution_nudge_active:
                    messages = messages + [LLMMessage(role="user", content=ACT_EXECUTION_NUDGE)]
                    execution_nudge_active = False
                if repeat_nudge_active:
                    messages = messages + [LLMMessage(role="user", content=REPEAT_CALL_NUDGE)]
                    repeat_nudge_active = False
                # Always last: request-scoped, never persisted.
                if _lang_anchor:
                    messages = messages + [LLMMessage(role="user", content=_lang_anchor)]
                # Prompt-budget fit (②): trim the assembled request BEFORE it is
                # sent so a small local window (LM Studio 8192) can't reject the
                # whole call. A no-op that returns the inputs untouched when no
                # budget is configured, so cloud behaviour is unchanged.
                messages, tool_schemas, _budget_report = await self._fit_request_budget(
                    messages, tool_schemas, turn=turn,
                )
                # Same overflow contract as the run loop: the provider saying
                # "too long" buys one compaction + retry, not an error bubble.
                response = None
                for _attempt in range(2):
                    try:
                        with self._traced_llm_call(messages, tool_schemas) as _trace_span:
                            # Streamed when the provider supports it (first token
                            # reaches the UI immediately, published as
                            # ``stream.chunk``), otherwise a plain completion.
                            # Both paths honour the total budget/timeout in
                            # kairos.llm.resilient, which is where a stuck call is
                            # now cut off instead of retried for minutes.
                            response = await self._chat_completion(
                                messages, tool_schemas, turn,
                            )
                        _trace_span.set_output(
                            content=(response.content or "")[:500],
                            prompt_tokens=response.usage.get("prompt_tokens", 0),
                            completion_tokens=response.usage.get("completion_tokens", 0),
                            finish_reason=response.finish_reason,
                        )
                        break
                    except asyncio.TimeoutError:
                        # The marker is a shared constant (kairos.turn_outcome):
                        # the durable-task lane classifies this reply as a
                        # TIMEOUT outcome and parks the task instead of
                        # recording a spent turn as a success.
                        return (
                            f"{TIMEOUT_MARKER}{self._llm_timeout_label} "
                            f"on turn {turn}/{self.total_turns}]"
                        )
                    except Exception as exc:
                        if _attempt == 0 and is_context_length_error(exc):
                            await self._recover_context_overflow(exc=exc)
                            messages = shrink_for_overflow(
                                [LLMMessage(role="system", content=chat_system)]
                                + self._summary_messages()
                                + self._sanitize_memory(self._elided_memory())
                            )[0]
                            continue
                        raise

                last_response = response
                # The chat path is NON-streaming: the whole hidden reasoning (if
                # the model has any) lands in the response at once. Publish one
                # `agent.thinking` so the UI's single rolling line shows what the
                # model was thinking instead of a bare spinner. The text stays out
                # of `content` — the reply below is the answer and only the answer.
                if response is None:
                    # The attempt loop above leaves only via `break`
                    # (a response was set), `return`, or `raise` — so this
                    # is unreachable. The guard mirrors the task loop's
                    # and keeps the invariant explicit: every line below
                    # may treat `response` as present.
                    raise RuntimeError(
                        f"LLM call returned no response on turn {turn}"
                    )
                # Learn which models are reasoning models from what they
                # actually do (not from a hardcoded table), and say so once
                # when the chat lane is paying for it.
                try:
                    from kairos.llm.model_policy import note_reasoning

                    note_reasoning(getattr(response, "model", "")
                                   or self._llm_config.model,
                                   int(getattr(response, "reasoning_chars", 0) or 0))
                except Exception:  # noqa: BLE001 - telemetry only
                    logger.debug("reasoning-model note failed", exc_info=True)
                # No `agent.thinking` is published here: `_chat_completion`
                # already published the turn's one hint (from the stream, or
                # from its unstreamed fallback). Publishing here too doubled
                # every hint on the fallback path.
                # ① Telemetry: the model reasoned but left ``content`` empty
                # (deepseek-flash and small local models do this). The
                # reasoning is NOT the reply and is never promoted into
                # ``content`` — the empty-content handling below turns this
                # into a wrap-up request / a readable notice. Recorded so the
                # behaviour is explainable and never looks like a silent
                # success.
                if getattr(response, "reply_from_reasoning", False):
                    logger.warning(
                        "%s: model reasoned but returned no content "
                        "(model=%s, turn=%d) — the reasoning is NOT the reply",
                        self.agent_id, self._llm_config.model, turn,
                    )
                    try:
                        await self.message_bus.publish(Message(
                            sender=self.agent_id,
                            topic="agent.progress",
                            content=(
                                "The model reasoned but returned an empty "
                                "content channel; its reasoning is not used "
                                "as the reply."
                            ),
                            msg_type="text",
                            metadata={"task_id": getattr(
                                getattr(self, "current_task", None), "id", ""),
                                "turn": turn,
                                "reason": "reply_from_reasoning"},
                        ))
                    except Exception:  # noqa: BLE001
                        logger.debug("reply_from_reasoning telemetry failed",
                                     exc_info=True)
                self._memory.append(LLMMessage(role="assistant", content=response.content or "", tool_calls=response.tool_calls))

                if not response.tool_calls:
                    # The model chose to stop and answer. Usually a real end --
                    # but the failure users report is exactly this: it *promises*
                    # an action ("先取全文，再纠正") or, worse, answers an explicit
                    # execution request with an assessment report and stops.
                    # Two independent gates hold it to the work:
                    #   1. the narrow promise detector (first-person "先…再…");
                    #   2. the parsed intent: act/file/data REQUIRE a real tool
                    #      call, so a report-only reply is a protocol violation
                    #      regardless of how the model phrased it.
                    # Both are bounded; neither can spin forever.
                    # Lowercased: the model writes "I'll", not "i'll".
                    _said = (response.content or "")[-400:].lower()
                    _promised = (any(m in _said for m in FOLLOW_THROUGH_MARKERS)
                                 or _promises_action(_said))
                    _exec_intent = intent
                    if _exec_intent is None:
                        try:
                            from kairos.intent import parse_intent as _parse_intent
                            _exec_intent = _parse_intent(message)
                        except Exception:  # noqa: BLE001 - nudge must never break a turn
                            _exec_intent = None
                    _needs_tool = intent_requires_tool(_exec_intent)
                    _missing_evidence = not performed
                    _missing_side_effect = (
                        intent_requires_side_effect(_exec_intent)
                        and not progress_tools
                    )
                    if (_needs_tool and (_missing_evidence or _missing_side_effect)
                            and execution_nudges < MAX_FOLLOW_THROUGHS):
                        execution_nudges += 1
                        execution_nudge_active = True
                        continue
                    if (_promised and not progress_tools
                            and follow_throughs < MAX_FOLLOW_THROUGHS):
                        follow_throughs += 1
                        follow_nudge_active = True
                        continue
                    exhausted = False
                    break

                # Execute the turn's tools. The work itself is unchanged, but
                # the call and its result now go on the bus -- the same
                # ``tool.call`` / ``tool.result`` topics the *task* loop
                # publishes below (``run``), and both are in
                # ``Persistence.CHAT_TOPICS``. "Silently" was literal: chat
                # mode executed tools and told nobody, so the WeChat/IM lane
                # (whose messages land on ``chat`` whenever they read as
                # coding) showed a user *zero* tool rows even for a turn that
                # rewrote their files -- indistinguishable from a model that
                # only talks. Telemetry only: a bus failure is logged and
                # dropped, never allowed to skip the tool result below (an
                # unanswered ``tool_calls`` is a provider 400).
                self.status = AgentStatus.ACTING
                turn_made_progress = False
                _chat_task_id = getattr(
                    getattr(self, "current_task", None), "id", "")
                # Same concurrency rule as the task loop: read-only calls in
                # one turn run together, the bookkeeping below stays ordered.
                prefetched_chat = await self._prefetch_parallel_reads(
                    response.tool_calls)
                for tc in response.tool_calls:
                    # R4: a single terminal command can burn 60s. Recheck
                    # between tools so one long round cannot silently push the
                    # turn far past its budget.
                    if _chat_deadline is not None and time.monotonic() >= _chat_deadline:
                        budget_exceeded = True
                        exhausted = False
                        break
                    self.current_tool = tc.name
                    tc_args = (tc.arguments
                               if isinstance(tc.arguments, dict) else {})
                    # Same dispatch-boundary screen as the task lane (P1-1 /
                    # P1-2 / P2-2): refuse undeclared / policy-screened calls
                    # before publishing their arguments or executing them.
                    _denial = screen_model_tool_call(
                        tc.name, tc.arguments, self.tools)
                    if _denial:
                        tool_result = ToolResult(
                            success=False, output="", error=_denial,
                            metadata={"failure_kind": "bad_arguments"})
                        self._memory.append(LLMMessage(
                            role="tool", content=f"Error: {_denial}",
                            tool_call_id=tc.id, name=tc.name,
                        ))
                        try:
                            await self.message_bus.publish(Message(
                                sender=self.agent_id, topic="tool.result",
                                content=f"{tc.name}: {_denial}", msg_type="text",
                                metadata={"task_id": _chat_task_id,
                                          "tool": tc.name, "turn": turn,
                                          "failure_kind": "bad_arguments",
                                          "source": "chat"},
                            ))
                        except Exception:
                            logger.debug("tool.result publish failed", exc_info=True)
                        self.current_tool = None
                        continue
                    await publish_tool_call(
                        self.message_bus, self.agent_id, tc.name, tc_args,
                        task_id=_chat_task_id, turn=turn, source="chat",
                    )
                    tool_result = (
                        prefetched_chat.get(tc.id) or await self._dispatch_tool(tc))
                    self.current_tool = None
                    try:
                        await self.message_bus.publish(Message(
                            sender=self.agent_id,
                            topic="tool.result",
                            content=(
                                f"{tc.name}: OK" if tool_result.success
                                else f"{tc.name}: {tool_result.error}"),
                            msg_type="text",
                            metadata={"task_id": _chat_task_id, "tool": tc.name,
                                      "success": tool_result.success,
                                      "failure_kind": failure_kind_of(tool_result),
                                      "turn": turn, "source": "chat"},
                        ))
                    except Exception:
                        logger.debug("tool.result publish failed (chat)",
                                     exc_info=True)
                    # Same loop detector as the task lane.
                    if self._note_call_signature(
                            tc.name,
                            tc.arguments if isinstance(tc.arguments, dict)
                            else None):
                        repeat_nudge_active = True
                    if _call_makes_progress(tc.name, getattr(tc, "arguments", None)):
                        turn_made_progress = True
                        progress_tools.append(tc.name)
                    if tool_result.success:
                        lines = (tool_result.output or "").strip().splitlines()
                        performed.append(
                            "%s - %s" % (tc.name, lines[0][:120] if lines else "完成")
                        )
                    else:
                        performed.append(
                            "%s - 失败: %s" % (tc.name, str(tool_result.error)[:120])
                        )
                    self._memory.append(LLMMessage(
                        role="tool",
                        content=tool_result.output if tool_result.success else f"Error: {tool_result.error}",
                        tool_call_id=tc.id,
                        name=tc.name,
                    ))
                self.status = AgentStatus.THINKING
                if budget_exceeded:
                    break

                # No-progress tracking: a run of turns that only read cannot
                # finish the job, so the NEXT turn is told, in its own request,
                # that investigation is over and files must appear. It clears as
                # soon as any turn does something with a side effect.
                if turn_made_progress:
                    segment_made_progress = True
                    read_only_streak = 0
                    nudge_active = False
                else:
                    read_only_streak += 1
                    if read_only_streak >= NO_PROGRESS_NUDGE_TURNS:
                        nudge_active = True

            if not exhausted:
                break
            # A segment that produced real side effects is work, not a spin: it
            # does not spend the continuation budget, it spends the larger
            # productive one. Same memory, same visible turn numbering.
            if (segment_made_progress
                    and productive_continuations < MAX_PRODUCTIVE_CONTINUATIONS):
                productive_continuations += 1
                self._chat_continuations = continuations + productive_continuations
                self.total_turns = self.MAX_CHAT_TURNS * (
                    continuations + productive_continuations + 1)
                await self._publish_chat_continuation(
                    continuations + productive_continuations)
                continue
            if continuations >= MAX_CHAT_CONTINUATIONS:
                break
            # The budget ran out while the model was still working: grant a new
            # one on the SAME memory (nothing is reset, so the context it built
            # up stays), record it, and tell the Workbench. The cap is internal;
            # every turn above still reached the user.
            continuations += 1
            self._chat_continuations = continuations
            self.total_turns = self.MAX_CHAT_TURNS * (continuations + 1)
            await self._publish_chat_continuation(continuations)

        self.status = AgentStatus.IDLE
        self.current_turn = 0
        self.total_turns = 0

        if last_response is None and not budget_exceeded:
            return ""

        # Publish to message bus — but only when there's actually
        # something to say. An empty / whitespace-only reply (e.g. a
        # provider that returned blank content on a transient error)
        # used to publish an empty `agent.chat` event, which the chat
        # thread rendered as an empty "Kairos" bubble.
        reply_text = ((last_response.content or "") if last_response else "").strip()
        if budget_exceeded and not reply_text:
            # R4: the clock ran out with no closing sentence. Do NOT spend
            # another model call on a wrap-up (`_chat_wrapup_summary`); give
            # the user an honest terminal reply instead. Publishing
            # `agent.chat` is what clears the browser's "thinking" status row.
            notice = (
                f"[本轮已达到 {_chat_budget_s:.0f}s 总时间预算，已自动收尾。]"
                + (f" 最后完成的操作：{'；'.join(performed[-3:])}"
                   if performed else "")
            )
            logger.warning("chat total budget exceeded after %.0fs (%d turns)",
                          _chat_budget_s, turn)
            try:
                await self.message_bus.publish(Message(
                    sender=self.agent_id,
                    topic="agent.chat",
                    content=notice,
                    msg_type="text",
                    metadata={"reason": "chat_total_budget", "turns": turn},
                ))
            except Exception:  # noqa: BLE001 - the reply still returns
                logger.debug("chat budget notice publish failed",
                             exc_info=True)
            return notice
        if reply_text:
            # reply_text is derived from last_response.content, so a non-empty
            # reply implies the response exists; the assert just narrows it
            # for the type checker without changing any behaviour.
            assert last_response is not None
            await self.message_bus.publish(Message(
                sender=self.agent_id,
                topic="agent.chat",
                content=last_response.content,
                msg_type="text",
                metadata={"continuations": continuations},
            ))
            return last_response.content

        # The model ran tools and never wrote a closing line (deepseek-flash
        # does exactly this on "行，你做吧"): the work is real, only the prose is
        # missing. Ask ONCE, with tools disabled, for a 2-4 sentence wrap-up over
        # the live transcript. Reached only when the final content was empty, so
        # a normal reply never pays for a second call; if this call fails or
        # answers nothing, control falls through to the performed-tool list
        # below -- never back to a blank bubble.
        summary = await self._chat_wrapup_summary(chat_system)
        if summary:
            await self.message_bus.publish(Message(
                sender=self.agent_id,
                topic="agent.chat",
                content=summary,
                msg_type="text",
                metadata={"continuations": continuations},
            ))
            return summary

        # An empty reply means the UI shows NOTHING at all — no bubble and
        # no error (the route still returns HTTP 200), so the user just sees
        # a chat that never answers. A thinking/reasoning model produces
        # exactly this when it spends the whole completion budget on hidden
        # reasoning: finish_reason="length", content="", and every
        # completion token accounted for as reasoning_tokens. Log it
        # loudly AND surface a readable notice as the reply bubble, so the
        # failure is visible in the thread instead of looking like a hang.
        model = getattr(self._llm_config, "model", "?")
        usage = getattr(last_response, "usage", None) or {}
        reasoning_tokens = (usage.get("completion_tokens_details") or {}).get(
            "reasoning_tokens")
        # Providers that don't report reasoning_tokens still tell us the model
        # thought: the stream counts the hidden-reasoning characters it saw.
        # Without this fallback a thinking model on such an endpoint got the
        # vague "no content" notice instead of the accurate one.
        reasoning_chars = int(getattr(last_response, "reasoning_chars", 0) or 0)
        finish_reason = getattr(last_response, "finish_reason", "") or "?"
        logger.warning(
            "%s: chat produced an EMPTY reply — model=%s finish_reason=%s "
            "tool_calls=%s usage=%s. Surfacing a notice to the UI.",
            self.agent_id,
            model,
            finish_reason,
            bool(getattr(last_response, "tool_calls", None)),
            usage,
        )
        if performed and progress_tools:
            # The work happened; only the closing sentence is missing. Report
            # the work rather than a notice that sends the user chasing a
            # key/model problem that does not exist.
            done = chr(10).join('· ' + x for x in performed[-8:])
            more = (
                chr(10) + '（另有 %d 步未列出）' % (len(performed) - 8)
                if len(performed) > 8 else ''
            )
            notice = (
                '✅ 这一轮的动作已经真实执行完了 —— 模型（%s）连续调用工具、'
                '没有写出收尾说明，所以这里没有正文。' + chr(10) + chr(10)
                + '已完成：' + chr(10) + done + more + chr(10) + chr(10)
                + '改动都在工作目录里，可以直接查看。'
                + '想让它补一句总结，回一句「继续，总结一下」就行。'
            ) % model
        elif performed:
            # Investigation only: every tool call was a read. It would be a lie
            # to say "changes are in the working directory" -- nothing changed.
            # This is the "agent stuck in the investigation stage" case; name it
            # instead of dressing it up as a finished round, and never end on a
            # request for approval.
            done = chr(10).join('· ' + x for x in performed[-8:])
            notice = (
                '🔍 这一轮只做了只读调查 —— 模型（%s）读了文件、搜了代码，'
                '但始终没有写出任何文件，所以没有正文，也没有改动可以查看。'
                + chr(10) + chr(10)
                + '看过的东西：' + chr(10) + done + chr(10) + chr(10)
                + '这不是「做完了」：它停在了调查阶段。'
            ) % model
        elif finish_reason == "length" and (reasoning_tokens or reasoning_chars):
            spent = (f"reasoning_tokens={reasoning_tokens}" if reasoning_tokens
                     else f"{reasoning_chars} 字符的思考内容")
            notice = (
                f"⚠️ 模型 {model} 没有返回正文：它把整个输出预算（"
                f"{usage.get('completion_tokens', '?')} tokens，其中 "
                f"{spent}）都花在了内部思考上，"
                "没有产出回答。\n"
                "这通常意味着当前配置的是「思考型 / 推理型」模型，不适合直接聊天。\n"
                "解决办法：打开设置把模型换成非思考模型（例如 deepseek-chat）"
                "后重试；或者把需求拆小一点再发一次。"
            )
        elif finish_reason == "tool_calls":
            notice = (
                f"⚠️ 模型 {model} 表示要调用工具（finish_reason=tool_calls），"
                "但没有给出可执行的调用，也没有正文。\n"
                "这是模型这一次的输出异常，重试一次即可 —— 与 API Key 无关。"
            )
        else:
            notice = (
                f"⚠️ 模型 {model} 这次没有返回任何内容"
                f"（finish_reason={finish_reason}）。\n"
                "请重试一次；如果持续出现，请在设置里检查模型名与 API Key。"
            )
        await self.message_bus.publish(Message(
            sender=self.agent_id,
            topic="agent.chat",
            content=notice,
            msg_type="text",
            metadata={"continuations": continuations},
        ))
        return notice

    async def _publish_chat_continuation(self, count: int) -> None:
        """Record an auto-continuation of the internal chat loop.

        A continuation is invisible as a *limit* -- every turn it granted still
        reached the user -- but the count has to be observable. It rides
        ``agent.progress``, the topic the chat thread filters out and the
        Workbench subscribes to (see the ``agent.progress`` publishes in the run
        loop), so it never crowds the conversation while staying auditable. The
        count is also stamped on the final ``agent.chat`` payload's metadata.
        """
        try:
            await self.message_bus.publish(Message(
                sender=self.agent_id,
                topic="agent.progress",
                content=(
                    "Chat turn budget exhausted mid-work -- continuing "
                    f"({count}/{MAX_CHAT_CONTINUATIONS})."
                ),
                msg_type="text",
                metadata={
                    "reason": "chat_continuation",
                    "continuations": count,
                    "max_continuations": MAX_CHAT_CONTINUATIONS,
                },
            ))
        except Exception:  # noqa: BLE001 - telemetry must never break a chat
            logger.debug("chat continuation telemetry publish failed",
                         exc_info=True)

    async def _chat_wrapup_summary(self, chat_system: str) -> str:
        """One tools-OFF completion asking for the closing line the model owes.

        Called from ``_chat_impl`` only when the loop ended with empty content.
        The live transcript is already in ``self._memory`` -- assistant
        ``tool_calls`` next to their ``tool`` results -- so the summary can name
        what was actually touched without reconstructing anything. Passing
        ``tools=None`` makes a second tool loop impossible.

        Returns "" on timeout, error or an empty answer: best-effort, handing
        control back to the caller's fallback rather than ever going blank.
        """
        messages = (
            [LLMMessage(role="system", content=chat_system)]
            + self._summary_messages()
            + self._sanitize_memory(self._elided_memory())
            + [LLMMessage(role="user", content=CHAT_WRAPUP_DIRECTIVE)]
        )
        try:
            with self._traced_llm_call(messages, None) as _span:
                resp = await asyncio.wait_for(
                    self._llm.complete(
                        messages, tools=None, temperature=self.temperature,
                    ),
                    timeout=self._llm_timeout_s,
                )
                _span.set_output(
                    content=(resp.content or "")[:500],
                    prompt_tokens=resp.usage.get("prompt_tokens", 0),
                    completion_tokens=resp.usage.get("completion_tokens", 0),
                    finish_reason=resp.finish_reason,
                )
            text = (resp.content or "").strip()
        except Exception as exc:
            # Best-effort: a failed wrap-up must fall back to the tool list,
            # never to a blank reply.
            logger.warning(
                "%s: chat wrap-up summary failed (non-fatal): %s",
                self.agent_id, exc,
            )
            return ""
        if text:
            # It is the assistant's closing turn: keep it in memory so the next
            # user message ("现在改成蓝色") has something to answer.
            self._memory.append(LLMMessage(role="assistant", content=text))
        return text


# NOTE (split of kairos/agents/base.py): the names below are DEFINED in
# ``kairos.agents.base`` and deliberately imported HERE, at the bottom of
# this module, instead of at the top. ``base`` imports this mixin, so a
# top-level ``from kairos.agents.base import ...`` would deadlock the
# import whenever this module is imported first (tests mount
# ``AgentChatMixin`` standalone — see tests/test_agent_identity.py). At
# the bottom the class is already defined, so both orders work:
# importing ``base`` first finds the names already bound, and importing
# this module first finds ``AgentChatMixin`` already bound when ``base``
# imports it back. The moved methods only read these names at call time,
# never at import time.
from kairos.agents.base import (  # noqa: E402
    CHAT_WRAPUP_DIRECTIVE,
    MAX_CHAT_CONTINUATIONS,
    MAX_PRODUCTIVE_CONTINUATIONS,
    AgentStatus,
    _chat_total_budget_s,
)
