/**
 * ChatThread — the scrollable transcript in the main area.
 *
 * Structure: a Codex-style flat transcript, organised by *turn*. There are no
 * chat bubbles, no per-message cards and no header above the activity: the same
 * way a terminal agent prints its work, every turn is one block of aligned
 * lines, read top to bottom.
 *
 *   › 帮我看下这个项目有没有死循环                  ← 用户输入，前缀回声
 *
 *   • 读取文件  kairos/chat_tasks.py          0.3s   ← 一行一个动作
 *     └ 1,481 lines…                                ← 输出预览，点开看全文
 *   • 搜索内容  while True                    1.1s
 *     └ … 还有 12 行
 *   ✗ 执行命令  pytest -q                     8.1s
 *     └ E AssertionError: …
 *
 *   答案正文（markdown，全宽、无气泡、无边框）
 *
 *   ─────────── 用时 12.4s · 4 步 ───────────
 *
 * Why: the events an agent emits while working (agent.progress, tool.call,
 * tool.result, agent.thinking) are the *how*. Hiding them behind a collapsed
 * card made the transcript read as "question … answer" with a black box in
 * between, so the run looked opaque and a stalled step was invisible. The rows
 * are therefore always inline; only each row's full output stays behind a click
 * (one dim preview line + "… N more lines", exactly like a terminal's truncated
 * command output). A titled block header was tried and removed: it was the last
 * piece of panel chrome left in a transcript that should read as text.
 *
 * Tool calls are paired with their results by (turn, tool) — the backend emits
 * both with those fields — so each step shows its own duration and outcome.
 * Nothing here invents a step: a message with no result yet renders as running,
 * and a call whose result can never arrive (the turn is over) settles as
 * interrupted instead of spinning forever.
 *
 * Every duration is read off the events' own timestamps (``Message.timestamp``,
 * stamped at publish time): a step's own span, and the turn's total as the span
 * from the question to the last event. The total is NOT a sum of the steps'
 * durations — a step only carries one when a result closed it, so summing them
 * made every reasoning-heavy turn report "0.0s" however long it ran.
 *
 * Two exceptions get their own treatment:
 *   - the sub-agent tools (spawn_subagent / subagent_status / subagent_result)
 *     render as cards, not rows — a spawned child is its own long-running run,
 *     and "is it running / has it finished" has to be answerable at a glance
 *     (see SubagentCard);
 *   - the model's live reasoning renders as a single rolling line (see
 *     ThinkingLine), so a long train of thought never pushes the answer aside.
 */
import React, { useEffect, useMemo, useRef, useState } from 'react';
import { Tag, Empty, Segmented } from 'antd';
import {
  AuditOutlined, ToolOutlined, CodeOutlined,
  CheckCircleOutlined, CloseCircleOutlined, LoadingOutlined,
  BranchesOutlined, BulbOutlined,
  ExclamationCircleOutlined, ArrowDownOutlined,
} from '@ant-design/icons';

import { useThemeTokens } from '../hooks/useThemeTokens';
import { useT } from '../i18n';
import type { Message } from '../types';
import { useChatStore } from '../stores/chatStore';
import { toolLabel } from '../lib/toolLabels';
import { describeToolArgs, summarizeFailure, summarizeThinking } from '../lib/toolArgSummary';
import { parseBlocks, renderBlock, MONO_STACK, type MarkdownStyle } from '../utils/markdown';
import { isAgentSender } from '../utils/agentBubble';
import { shortDuration, SILENT_HINT_S, getRuntimeThresholds } from '../utils/duration';
import ChatArtifacts from './ChatArtifacts';

interface Props {
  messages: Message[];
  emptyHint?: string;
  /** Show a "raw" toggle to dump the raw JSON instead of the parsed view. */
  showRawToggle?: boolean;
}

interface Step {
  kind: 'thinking' | 'tool';
  /** Tool name (tool steps only). */
  tool?: string;
  args?: string;
  /**
   * The call's arguments as an object, recovered before the 80-char summary
   * clamp. The sub-agent card reads ``task`` / ``background`` from here, so it
   * does not have to re-parse a truncated one-line preview.
   */
  rawArgs?: Record<string, unknown>;
  /** null = no result arrived yet: the step is still running. */
  ok?: boolean | null;
  /**
   * The call was issued and never answered, and the turn is now over (the
   * answer landed, another question came, or the task reached a terminal
   * state). Without this the row kept a spinner forever and the turn footer
   * never printed — the "任务跑完了，过程中还有执行命令在进行中" bug.
   * It is not a failure: nothing says the tool was at fault.
   */
  interrupted?: boolean;
  /**
   * The command RAN but exited non-zero (tests failed, grep found nothing,
   * git diff returned 1). The tool itself worked, so this is not a failed
   * step: it gets a neutral icon instead of a red cross. The backend keeps
   * ``success=false`` so the model still sees the stderr.
   */
  softFail?: boolean;
  /** Seconds source: the call's own timestamp, set when the step is created. */
  startedAt: number;
  ms?: number;
  /** Free text: the thinking body, or (for tools) the RESULT body. */
  text: string;
}

interface Turn {
  key: string;
  user?: Message;
  steps: Step[];
  /**
   * Every reply in the turn, in arrival order. A turn can produce more than
   * one (a streamed answer plus a follow-up message); keeping only the first
   * and pushing the rest into `others` — which renders *above* the reply —
   * showed a turn's answers backwards.
   */
  replies: Message[];
  /** Additional bubbles that are neither user, process nor reply. */
  others: Message[];
}

// ------------------------------------------------------------------ grouping

const isProcessTopic = (m: Message): boolean => {
  const topic = (m.topic || '').toLowerCase();
  return topic === 'agent.progress' || topic === 'agent.thinking'
      || topic.startsWith('tool.');
};

/**
 * Split "the tool broke" from "the command ran and returned a result".
 *
 * The backend publishes ``failure_kind='command_nonzero'`` for a non-zero
 * exit code while still marking ``success=false`` (the Coder needs stderr in
 * memory). Without this distinction every `pytest -q` with a failing test,
 * every `grep` with no match and every `git diff` with changes was counted
 * as a broken tool.
 */
function classifyToolResult(meta: Record<string, unknown>): {
  ok: boolean; softFail: boolean;
} {
  const rawFail = meta.ok === false || meta.success === false || !!meta.error;
  const kind = meta.failure_kind ?? meta.failureKind;
  const softFail = rawFail && kind === 'command_nonzero';
  return { ok: !(rawFail && !softFail), softFail };
}

// Topics that carry the agent's answer — the settled reply and its streaming
// form alike. A streamed turn used to match none of the checks below, so its
// bubble fell through to the centred SystemBubble and the answer rendered
// centred (and in the small "system notice" style) instead of left-aligned.
const REPLY_TOPICS = new Set([
  'agent.chat', 'agent.response', 'agent.chat_reply', 'agent.message',
  'stream.chunk', 'stream.complete',
]);
// Lifecycle notices that are never the answer, even when an agent lane sends
// them. These stay in the centred system bubble on purpose.
const NOTICE_TOPICS = new Set(['task.error', 'task.result']);

const isReply = (m: Message): boolean => {
  if (isProcessTopic(m)) return false;
  const topic = (m.topic || '').toLowerCase();
  const sender = (m.sender || '').toLowerCase();
  if (sender === 'user' || sender === 'human') return false;
  // Reviewer feedback has its own bubble (MessageBubble → ReviewerBubble); keep
  // it out of the reply lane so it is not rendered as a plain answer.
  if (sender.includes('reviewer') || topic.includes('review')) return false;
  if (REPLY_TOPICS.has(topic)) return true;
  if (NOTICE_TOPICS.has(topic)) return false;
  // Any other publisher on an agent lane is still the agent talking. isAgentSender
  // knows every lane the backend uses — including the general lane's
  // ``<project>.skeleton`` sender that the old inline checks missed.
  return isAgentSender(m.sender)
      || sender.includes('planner') || sender.includes('specialist');
};

/**
 * Tools that spawn or read a child agent. They are not ordinary rows: a
 * spawned child is its own little run, so each call gets a live card (see
 * ``SubagentCard``) instead of a name-and-duration line in the tool list.
 */
const SUBAGENT_TOOLS = ['spawn_subagent', 'subagent_status', 'subagent_result'];

const isSubagentStep = (s: Step): boolean =>
  s.kind === 'tool' && !!s.tool && SUBAGENT_TOOLS.includes(s.tool);

/**
 * A tool call's arguments as an object.
 *
 * Preferred source is ``metadata.args`` (what a bus that carries them sends);
 * otherwise we recover them from the ``Calling name({...})`` content the
 * backend writes. That JSON is clamped to 200 chars server-side, so a long
 * ``task`` can arrive truncated and ``JSON.parse`` can fail — hence the
 * tolerant scan for the two fields the sub-agent card actually needs.
 */
function extractToolArgs(meta: Record<string, unknown>, content: string): Record<string, unknown> {
  const fromMeta = meta?.args ?? meta?.arguments;
  if (fromMeta && typeof fromMeta === 'object' && !Array.isArray(fromMeta)) {
    return fromMeta as Record<string, unknown>;
  }
  const open = content.indexOf('(');
  const close = content.lastIndexOf(')');
  if (open < 0 || close <= open) return {};
  const inner = content.slice(open + 1, close);
  try {
    const parsed = JSON.parse(inner);
    if (parsed && typeof parsed === 'object' && !Array.isArray(parsed)) {
      return parsed as Record<string, unknown>;
    }
  } catch { /* clamped JSON — fall through to the tolerant scan */ }
  const out: Record<string, unknown> = {};
  const task = inner.match(/"task"\s*:\s*"((?:[^"\\]|\\.)*)/);
  if (task) {
    out.task = task[1].replace(/\\"/g, '"').replace(/\\n/g, ' ').replace(/\\\\/g, '\\');
  }
  const bg = inner.match(/"background"\s*:\s*(true|false)/);
  if (bg) out.background = bg[1] === 'true';
  const handle = inner.match(/"handle"\s*:\s*"([^"]+)"/);
  if (handle) out.handle = handle[1];
  return out;
}

/**
 * A background handle out of a result body ("Sub-agent spawned in background.
 * handle=abc123 …"). The backend names the key, not the format, so accept
 * ``handle=`` and ``handle:``.
 */
function parseHandle(text: string): string {
  const m = (text || '').match(/\bhandle\s*[=:]\s*([A-Za-z0-9._-]+)/i);
  return m ? m[1] : '';
}

function groupIntoTurns(messages: Message[]): Turn[] {
  const turns: Turn[] = [];
  let current: Turn | null = null;
  const keyOf = (m: Message, i: number) => m.id || `i${i}`;

  messages.forEach((m, i) => {
    const sender = (m.sender || '').toLowerCase();
    if (sender === 'user' || sender === 'human') {
      current = { key: keyOf(m, i), user: m, steps: [], replies: [], others: [] };
      turns.push(current);
      return;
    }
    if (isProcessTopic(m)) {
      if (!current) {
        current = { key: keyOf(m, i), steps: [], replies: [], others: [] };
        turns.push(current);
      }
      const topic = (m.topic || '').toLowerCase();
      const meta = m.metadata || {};
      if (topic.startsWith('tool.')) {
        const tool = String(meta.tool || meta.name || 'tool');
        if (topic === 'tool.result') {
          // Attach to the oldest open call for this tool in this turn.
          const open = current.steps.find(
            (s) => s.kind === 'tool' && s.tool === tool && s.ok === null);
          const body = stringifyContent(m.content);
          if (open) {
            // The bus reports the outcome as ``ok`` on some paths and
            // ``success`` on others (kairos/agents/base.py publishes
            // ``success``); honour both, or every failed call would read as ok.
            const verdict = classifyToolResult(meta);
            open.ok = verdict.ok;
            open.softFail = verdict.softFail;
            open.ms = Math.max(0, (m.timestamp - open.startedAt) * 1000);
            // `text` stays the RESULT (reason / handle / output) — subagent
            // cards and the failure row both read it. The call body moves to
            // `callText` so a failed empty call no longer shows a bare `{}`.
            open.text = body;
          } else {
            const verdict = classifyToolResult(meta);
            current.steps.push({
              kind: 'tool', tool, ok: verdict.ok,
              softFail: verdict.softFail, text: body,
              startedAt: m.timestamp,
            });
          }
        } else {
          const callBody = stringifyContent(m.content);
          const rawArgs = extractToolArgs(meta, callBody);
          current.steps.push({
            kind: 'tool', tool, ok: null,
            // A readable one-liner (path / pattern / command), not raw JSON —
            // the tool label already says WHAT; this says WHICH thing.
            args: describeToolArgs(tool, rawArgs, callBody),
            rawArgs,
            text: callBody,       // provisional; tool.result overwrites with result
            startedAt: m.timestamp,
          });
        }
      } else if (topic === 'agent.progress') {
        // Progress chatter is not a step of its own — it would triple the
        // row count. It only tells us a turn is running, which the live row
        // already says.
      } else {
        current.steps.push({
          kind: 'thinking', ok: true, text: stringifyContent(m.content),
          startedAt: m.timestamp,
        });
      }
      return;
    }
    // A failure notice is NOT an answer: keep it out of `replies` (which are
    // rendered straight into AssistantBubble) so it reaches MessageBubble and
    // gets the failure treatment. Its sender is an agent lane, so isReply()
    // would otherwise misclassify it as a successful reply.
    if ((m.topic || '').toLowerCase() === 'task.failure') {
      if (current) current.others.push(m);
      else {
        const t: Turn = { key: keyOf(m, i), steps: [], replies: [], others: [m] };
        turns.push(t);
        current = t;
      }
      return;
    }
    if (isReply(m) && current) {
      // Keep every reply, in the order the agent produced them.
      current.replies.push(m);
      return;
    }
    if (current) current.others.push(m);
    else {
      const t: Turn = { key: keyOf(m, i), steps: [], replies: [m], others: [] };
      turns.push(t);
      current = t;
    }
  });

  // A duration needs two timestamps, and only a tool call has both (its own,
  // then its result's). A thinking step has no result event of its own, so its
  // ``ms`` stayed undefined — and every number derived from the steps counted
  // that missing time as zero. Close such a step at the next thing the turn
  // did (the next step's start, else the turn's first reply): that is what the
  // clock actually ran, so the expanded row can show it instead of a blank.
  // A step that is still running (``ok === null``) claims nothing.
  for (const turn of turns) {
    const replyAt = turn.replies.find((r) => (r.timestamp || 0) > 0)?.timestamp;
    turn.steps.forEach((s, i) => {
      if (typeof s.ms === 'number' || s.ok === null) return;
      const nextStart = turn.steps[i + 1]?.startedAt;
      const end = (nextStart && nextStart > s.startedAt) ? nextStart : replyAt;
      if (end && end > s.startedAt) {
        s.ms = Math.max(0, (end - s.startedAt) * 1000);
      }
    });
  }

  // Settle the calls that will never answer.
  //
  // ``ok === null`` means "no result yet", which is only true while the turn
  // is alive. Once the answer landed, a later question was asked, or the task
  // reported a terminal state, no result is ever coming: the row used to keep
  // its spinner and the turn footer never appeared ("任务跑完了，过程中还有
  // 执行命令都在进行中"). Marking it ``interrupted`` keeps the row honest —
  // no result, so neither success nor failure.
  //
  // "The turn ended" is a moment, not a boolean. A streamed reply can land
  // *before* a later tool call of the same turn (the model narrates, then
  // calls a tool); settling every open call on any reply would freeze a call
  // that is genuinely still running. So a step is settled only when it
  // started at or before that moment.
  const ENDED_TOPICS = new Set([
    'task.failure', 'chat.task.succeeded', 'chat.task.failed',
    'chat.task.paused', 'chat.task.cancelled',
  ]);
  turns.forEach((turn, i) => {
    const marks: number[] = [];
    if (i < turns.length - 1) {
      // Another question came after this turn: everything in it is history.
      marks.push(Number.POSITIVE_INFINITY);
    }
    for (const m of turn.others) {
      if (ENDED_TOPICS.has((m.topic || '').toLowerCase())) {
        marks.push(m.timestamp || Number.POSITIVE_INFINITY);
      }
    }
    for (const r of turn.replies) {
      marks.push(r.timestamp || Number.POSITIVE_INFINITY);
    }
    if (!marks.length) return;
    const endedAt = Math.max(...marks);
    for (const s of turn.steps) {
      if (s.ok !== null) continue;
      if (s.startedAt > endedAt) continue;   // still inside the live turn
      s.ok = false;
      s.interrupted = true;
    }
  });
  return turns;
}

/**
 * How long this turn took, in ms — the wall clock from the question to the last
 * thing the turn did.
 *
 * The folded line used to SUM the steps' own durations. Only a tool call has
 * one (it is set when the result closes it); a thinking step has none, so a
 * turn that spent its time reasoning summed to exactly 0 and the line read
 * "0.0s" however long it ran — a statistic that was really a placeholder. A
 * span is defined as soon as the events carry timestamps, which the bus
 * guarantees (``Message.timestamp`` is stamped at publish time, and the chat
 * page stamps every event again on arrival), so the line reports real time for
 * every turn, tool-heavy or not.
 */
function turnDurationMs(turn: Turn): number {
  const times: number[] = [];
  const push = (t: number | undefined) => {
    if (typeof t === 'number' && t > 0) times.push(t);
  };
  push(turn.user?.timestamp);
  for (const s of turn.steps) {
    push(s.startedAt);
    if (typeof s.ms === 'number') push(s.startedAt + s.ms / 1000);
  }
  for (const m of [...turn.replies, ...turn.others]) push(m.timestamp);
  if (times.length < 2) return 0;
  return Math.max(0, (Math.max(...times) - Math.min(...times)) * 1000);
}

// ------------------------------------------------------------------ thread

const ChatThread: React.FC<Props> = ({ messages, emptyHint, showRawToggle = false }) => {
  const tokens = useThemeTokens();
  const t = useT();
  const [view, setView] = useState<'pretty' | 'raw'>('pretty');
  const containerRef = useRef<HTMLDivElement | null>(null);
  const stickToBottomRef = useRef(true);
  // State mirror of stickToBottomRef: the jump-to-bottom button renders off
  // it, so a ref alone (which never re-renders) cannot show or hide it.
  const [atBottom, setAtBottom] = useState(true);

  // Detect manual scroll: if user scrolls up, stop auto-sticking.
  useEffect(() => {
    const el = containerRef.current;
    if (!el) return;
    const onScroll = () => {
      const distFromBottom = el.scrollHeight - el.scrollTop - el.clientHeight;
      const next = distFromBottom < 80;
      if (next !== stickToBottomRef.current) setAtBottom(next);
      stickToBottomRef.current = next;
    };
    el.addEventListener('scroll', onScroll);
    return () => el.removeEventListener('scroll', onScroll);
  }, []);

  const jumpToBottom = () => {
    stickToBottomRef.current = true;
    setAtBottom(true);
    const el = containerRef.current;
    if (el) el.scrollTo({ top: el.scrollHeight, behavior: 'smooth' });
  };

  // Auto-scroll on new messages, after the new bubble has been painted (a
  // synchronous scrollTop read would still see the old scrollHeight).
  //
  // ``scrollTop = scrollHeight``, not ``scrollIntoView`` on the last child: the
  // browser clamps the assignment to the real maximum, and it includes the
  // scroller's own 24px bottom padding. Aligning the last child's edge instead
  // parked the transcript flush against the boundary with its padding outside
  // the viewport, which reads as "the last line is being covered" — and
  // ``scrollIntoView`` also scrolls every scrollable ancestor, moving the page
  // under the user.
  useEffect(() => {
    const el = containerRef.current;
    if (!el || !stickToBottomRef.current) return;
    const raf = requestAnimationFrame(() => {
      el.scrollTop = el.scrollHeight;
    });
    return () => cancelAnimationFrame(raf);
  }, [messages]);

  // Re-pin when the SCROLLPORT changes size, not the message list.
  //
  // Keeping the tail visible has three inputs and only one was handled above:
  // new events change ``messages``; the reader changes the scroll position; and
  // the box itself shrinks while a run is live — the "正在思考…" strip appears
  // (≈55px), the background-task pill appears (≈34px), the composer grows to a
  // second line, the window is resized. All of those are siblings in the same
  // column, so the transcript's bottom edge moves up underneath them, and with
  // no scroll correction the last lines end up below the boundary: that is the
  // "回复区域还有遮挡" the user reported — not an overlay on top of the text,
  // but text sliding under a boundary that moved after the scroll.
  //
  // Only re-pin for a reader who is already at the tail. Someone reading
  // history keeps their position (the jump-to-bottom button is the way back).
  useEffect(() => {
    const el = containerRef.current;
    if (!el || typeof ResizeObserver === 'undefined') return;
    const ro = new ResizeObserver(() => {
      if (!stickToBottomRef.current) return;
      el.scrollTop = el.scrollHeight;
    });
    ro.observe(el);
    return () => ro.disconnect();
  }, []);

  const turns = useMemo(() => groupIntoTurns(messages), [messages]);
  const mdStyle = useMemo<MarkdownStyle>(() => ({
    text: tokens.labelPrimary,
    muted: tokens.labelTertiary,
    codeBackground: tokens.toolBubble,
    codeColor: tokens.labelPrimary,
    border: tokens.border,
    link: tokens.coderAccent,
    mono: MONO_STACK,
  }), [tokens]);

  return (
    <div style={{ display: 'flex', flexDirection: 'column',
                  height: '100%', minHeight: 0, position: 'relative' }}>
      {/* The blinking dots on the live thinking row. One keyframes block for
          the whole thread rather than an animation per render. */}
      <style>{THINKING_KEYFRAMES + MOTION_KEYFRAMES}</style>
      {showRawToggle && (
        <div style={{ display: 'flex', justifyContent: 'flex-end',
                      padding: '8px 16px 0' }}>
          <Segmented
            size="small"
            value={view}
            onChange={(v) => setView(v as 'pretty' | 'raw')}
            options={[{ label: t('chat.thread.viewPretty'), value: 'pretty' },
                       { label: t('chat.thread.viewRaw'), value: 'raw' }]}
          />
        </div>
      )}
      <div ref={containerRef} data-testid="thread-scroll"
           style={{ flex: 1, overflowY: 'auto', padding: '24px 16px 24px' }}>
        <div style={{ maxWidth: 768, margin: '0 auto' }}>
          {messages.length === 0 ? (
            <div style={{ display: 'flex', alignItems: 'center',
                          justifyContent: 'center', minHeight: '60vh' }}>
              <Empty
                image={<BranchesOutlined style={{ fontSize: 40,
                                                  color: tokens.labelTertiary }} />}
                description={
                  <span style={{ color: tokens.labelTertiary }}>
                    {emptyHint || t('chat.thread.empty')}
                  </span>
                }
              />
            </div>
          ) : view === 'raw' ? (
            <pre style={{
              background: tokens.toolBubble, color: tokens.labelPrimary,
              padding: 16, borderRadius: 8, overflow: 'auto',
              fontSize: 12, lineHeight: 1.5, fontFamily: MONO_STACK,
            }}>
              {JSON.stringify(messages, null, 2)}
            </pre>
          ) : (
            turns.map((turn) => <TurnView key={turn.key} turn={turn} mdStyle={mdStyle} />)
          )}
        </div>
      </div>
      {/* Live status bar, OUTSIDE the scroller: a sibling strip between the
          thread and the composer, visible at every scroll position. A
          bottom-sticky row inside the scroller was tried twice and both times
          it overlaid the process fold beneath it whenever the viewport sat
          anywhere above the exact tail — overlaying is simply what sticky
          does. Out here that failure mode is geometrically impossible, while
          the 82-step run keeps its progress on screen while the user reads
          history. */}
      {view !== 'raw' && (
        <div style={{ flexShrink: 0, padding: '0 16px',
                      background: 'transparent' }}>
          <div style={{ maxWidth: 768, margin: '0 auto' }}>
            <LiveStatusRow messages={messages} />
          </div>
        </div>
      )}
      {/* Jump back to the live tail. The auto-stick disengages the moment the
          user scrolls up to read; without this the only way back down is
          dragging the scrollbar through a long turn. Sits inside the thread
          column, clear of the composer. */}
      {!atBottom && (
        <button
          type="button"
          data-testid="jump-to-bottom"
          aria-label={t('chat.thread.jumpToBottom')}
          title={t('chat.thread.jumpToBottom')}
          onClick={jumpToBottom}
          style={{
            position: 'absolute', bottom: 18, insetInlineEnd: 22,
            width: 32, height: 32, borderRadius: '50%',
            border: `1px solid ${tokens.border}`,
            background: tokens.bgElevated, color: tokens.labelSecondary,
            display: 'flex', alignItems: 'center', justifyContent: 'center',
            cursor: 'pointer', boxShadow: '0 2px 8px rgba(0,0,0,0.18)',
            fontSize: 14, zIndex: 5,
          }}
        >
          <ArrowDownOutlined />
        </button>
      )}
    </div>
  );
};

export default React.memo(ChatThread);

// ------------------------------------------------------------------ turn

const TurnViewBase: React.FC<{ turn: Turn; mdStyle: MarkdownStyle }> = ({ turn, mdStyle }) => {
  // A turn is still running only while a step is genuinely unsettled AND no
  // answer has landed. ``groupIntoTurns`` settles every call that can no longer
  // answer, so this stays false for a finished task even when the last thing
  // the agent did was a tool call with no result.
  const running = turn.replies.length === 0
    && turn.steps.some((s) => s.ok === null);
  return (
    <div data-testid="chat-turn" style={{ paddingBottom: 14 }}>
      {turn.user && <UserBubble message={turn.user} />}
      {turn.steps.length > 0 && <ProcessBlock steps={turn.steps} />}
      {turn.others.map((m, i) => (
        <MessageBubble key={m.id || i} message={m} mdStyle={mdStyle} />
      ))}
      {turn.replies.map((m, i) => (
        <AssistantBubble key={m.id || i} message={m} mdStyle={mdStyle} />
      ))}
      {!running && <TurnFooter turn={turn} />}
    </div>
  );
};

/**
 * The closing rule of a turn: `── 用时 12.4s · 4 步 ──`.
 *
 * Codex ends every exchange with "Worked for 1m 23s"; the rule is what makes a
 * long transcript scannable, because it marks where one run stopped and the
 * next question begins. Only facts we actually have are printed — an empty
 * turn prints nothing at all. The token count that used to ride along here is
 * gone: it is a billing number, not something you read while following a run,
 * and it made the one line that should be scannable into three facts.
 */
const TurnFooter: React.FC<{ turn: Turn }> = ({ turn }) => {
  const tokens = useThemeTokens();
  const t = useT();
  const ms = turnDurationMs(turn);
  const facts: string[] = [];
  // The date the turn happened. A chat fed by the WeChat bot can sit for days
  // between exchanges — "worked for 12.4s" alone cannot say WHICH day that
  // run ran, so the turn's own first timestamp leads the facts line. Test
  // fixtures and lost stamps (ts < 1e9) print no date rather than 1970.
  const date = turnDateLabel(turn);
  if (date) facts.push(date);
  if (ms > 0) facts.push(t('chat.turn.workedFor', { time: formatMs(ms) }));
  if (turn.steps.length > 0) facts.push(t('chat.turn.steps', { n: turn.steps.length }));
  if (facts.length === 0) return null;
  const rule: React.CSSProperties = {
    flex: 1, minWidth: 12, height: 1, background: tokens.border,
  };
  return (
    <div
      data-testid="turn-footer"
      style={{
        display: 'flex', alignItems: 'center', gap: 10,
        marginTop: 10, paddingBottom: 2,
        fontSize: 11.5, color: tokens.labelTertiary,
        fontVariantNumeric: 'tabular-nums',
      }}
    >
      <span aria-hidden style={rule} />
      <span style={{ flexShrink: 0, whiteSpace: 'nowrap' }}>{facts.join(' · ')}</span>
      <span aria-hidden style={rule} />
    </div>
  );
};

// The thread re-renders on every poll tick (every 2s) and on every streamed
// chunk, and a finished turn has nothing new to show: memo stops the markdown
// of every settled turn being walked again. `turns` and `mdStyle` are already
// memoised in this component, so the comparison actually hits.
const TurnView = React.memo(TurnViewBase);

// ------------------------------------------------------------------ process

/** `0.4s` / `12.3s` / `1m 04s` — seconds are enough for a tool call. */
function formatMs(ms: number | undefined): string {
  if (ms === undefined || ms < 0) return '';
  const s = ms / 1000;
  if (s < 60) return `${s.toFixed(1)}s`;
  const m = Math.floor(s / 60);
  return `${m}m ${String(Math.round(s - m * 60)).padStart(2, '0')}s`;
}

/**
 * The turn's date, as `2026-11-19 16:17` (local time).
 *
 * Source of truth is the turn's own events — the user prompt if it has one,
 * otherwise the earliest reply/notice. Timestamps are epoch SECONDS on this
 * bus. Anything below 1e9 (a test fixture, a stamp the backend never wrote)
 * returns '' and the footer simply omits the date.
 */
function turnDateLabel(turn: Turn): string {
  const marks: number[] = [];
  if (turn.user?.timestamp) marks.push(turn.user.timestamp);
  for (const m of turn.replies) if (m.timestamp) marks.push(m.timestamp);
  for (const m of turn.others) if (m.timestamp) marks.push(m.timestamp);
  if (marks.length === 0) return '';
  const ts = Math.min(...marks);
  if (ts < 1e9) return '';
  const d = new Date(ts * 1000);
  const p = (n: number) => String(n).padStart(2, '0');
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} `
       + `${p(d.getHours())}:${p(d.getMinutes())}`;
}

/**
 * The turn's activity, printed as transcript lines instead of a panel.
 *
 * Codex prints one `•` line per action, its output underneath, and no header
 * at all — the run is simply what happened between the prompt and the answer.
 * The previous version wrapped the same rows in a titled card ("处理过程 ·
 * 12 步 · 8.2s — 展开/收起"), which read as an attachment to the answer and
 * cost a click before the user could see what the agent did. There is no fold
 * here on purpose: a row is one line, and a long output is still one click
 * inside the row.
 */
const ProcessBlock: React.FC<{ steps: Step[] }> = ({ steps }) => {
  const tokens = useThemeTokens();
  // Sub-agent calls get their own cards: "is the child still running?" must be
  // answerable at a glance, and a child is a long-running run of its own.
  // They are taken out of the row list so the same call does not render twice.
  const subagentSteps = steps.filter(isSubagentStep);
  const toolSteps = steps.filter((s) => !isSubagentStep(s));

  // A call that failed and was followed by a later success of the SAME tool
  // reads as recovered: the failed row keeps its red record (truthful), but a
  // "recovered" badge tells the user the turn healed itself — one failed
  // webfetch must not read as a failed task. Inferred frontend-side from the
  // (turn, tool) pairing we already maintain; when the runtime grows real
  // phase events this becomes an emitted state instead of a heuristic.
  // An interrupted call (no result at all) is not a failure and proves
  // nothing: it must not make its tool look like it broke.
  const recoveredIdx = new Set<number>();
  for (let i = 0; i < toolSteps.length; i++) {
    const row = toolSteps[i];
    if (row.ok !== false || row.interrupted || !row.tool) continue;
    for (let j = i + 1; j < toolSteps.length; j++) {
      if (toolSteps[j].tool === row.tool && toolSteps[j].ok === true) {
        recoveredIdx.add(i);
        break;
      }
    }
  }

  return (
    <div
      data-testid="process-block"
      // No border, no surface, no header: the list reads as lines of the
      // transcript the way a terminal prints them.
      style={{ margin: '2px 0 8px 0', minWidth: 0 }}
    >
      {subagentSteps.length > 0 && (
        <div data-testid="subagent-cards" style={{ marginTop: 4 }}>
          {subagentSteps.map((s, i) => (
            // Keyed by identity, not just position: when one child finishes the
            // others must keep their component (and their ticking clock).
            <SubagentCard key={`${s.tool}-${s.startedAt}-${i}`} step={s} />
          ))}
        </div>
      )}
      <div style={{
        marginTop: 4,
        paddingInlineStart: 10,
        borderInlineStart: `2px solid ${tokens.border}`,
      }}>
        {toolSteps.map((s, i) => (
          <StepRow key={i} step={s} recovered={recoveredIdx.has(i)} />
        ))}
      </div>
    </div>
  );
};

/**
 * One action, one line: `• 读取文件  web/src/App.tsx          1.2s`.
 *
 * Codex's transcript has no status-icon column — a bullet, the verb, and the
 * thing it touched. The green check / red cross / bulb column made every row
 * look like a notification and pushed the argument into a third column; state
 * is carried by colour now (red only when the tool really failed, dim while it
 * runs, neutral when it is simply done). Output stays one click away beneath.
 */
const StepRow: React.FC<{
  step: Step;
  recovered?: boolean;
}> = ({ step, recovered = false }) => {
  const tokens = useThemeTokens();
  const t = useT();
  const [open, setOpen] = useState(false);

  const isThinking = step.kind === 'thinking';
  // Three settled states, not two: a call that ran and failed, a call that was
  // cut off before it answered, and a call that completed. The middle one used
  // to sit at ``ok === null`` and spin forever once the task was over.
  const cut = step.interrupted === true;
  const running = step.ok === null;
  const bad = step.ok === false && !cut;
  // A non-zero exit is a RESULT, not a broken tool: neutral marker, and the
  // stderr preview stays readable without a red "failed" treatment.
  const soft = !bad && !cut && step.softFail === true;

  const color = bad ? tokens.danger
    : soft ? tokens.labelSecondary
    : running ? tokens.labelSecondary
    : tokens.labelTertiary;

  // Glyph, not icon: `•` for anything that finished, `✗` for a real failure,
  // `⊘` for a call that never answered, and a spinner only while it runs.
  // `◇` marks the model's own reasoning, which is not a tool at all.
  const glyph = running
    ? <LoadingOutlined spin style={{ fontSize: 11 }} />
    : isThinking ? '◇'
    : bad ? '✗'
    : cut ? '⊘'
    : '•';

  const label = isThinking
    ? t('chat.process.thinkingStep')
    : (step.tool ? toolLabel(step.tool, t) : 'tool');

  // One line of detail so each row says one thing. Priority:
  //  - thinking  → the first clause of the reasoning (short, not 140 chars
  //                cut mid-word — that was the "乱" in the old process panel);
  //  - failed    → WHY it failed, from the result. An empty model call used to
  //                show a bare `{}`; the reason is the useful information.
  //  - otherwise → the readable argument (path / pattern / command).
  const detail = isThinking
    ? summarizeThinking(step.text)
    : bad
      ? (summarizeFailure(step.text) || step.args)
      : step.args;

  // The timeline carries the SUMMARY only — verb, target, duration. The raw
  // output (file bodies, command dumps, logs) is code-and-data, and data does
  // not belong on the action stream: it stays one click away behind the
  // "查看输出" affordance below. Nothing of the body is mounted until then,
  // so a 1,481-line read costs nothing to render and nothing to read.
  const body = step.text;
  // Expandable when there is anything behind the click: a long body, or a
  // multi-line one. A one-line "ok" stays inert — nothing to open.
  const expandable = (body || '').length > 160
    || (!isThinking && (body || '').includes('\n'));

  // The right-hand column says what the row's state is, not a number it does
  // not have: an unfinished call has no duration, and printing `0.0s` for it
  // (or a frozen "进行中" after the task ended) was the visible bug.
  const trailing = running ? t('chat.process.running')
    : cut ? t('chat.process.noResult')
    : formatMs(step.ms);

  return (
    <div data-testid="process-step" data-failed={bad ? 'true' : undefined}
         data-soft-fail={soft ? 'true' : undefined}
         data-interrupted={cut ? 'true' : undefined}
         data-recovered={recovered ? 'true' : undefined}
         style={{ fontSize: 12, marginBottom: 2,
                  animation: 'kairos-row-in .3s ease both' }}>
      <div
        onClick={() => expandable && setOpen((v) => !v)}
        style={{
          display: 'flex', alignItems: 'baseline', gap: 7,
          cursor: expandable ? 'pointer' : 'default',
          color: tokens.labelSecondary, minWidth: 0, lineHeight: '20px',
        }}
      >
        <span aria-hidden data-testid="step-glyph" style={{
          flexShrink: 0, width: 11, textAlign: 'center',
          color, fontFamily: MONO_STACK, fontSize: 12,
          display: 'inline-flex', justifyContent: 'center',
        }}>{glyph}</span>
        <span style={{
          fontWeight: 600,
          color: bad ? tokens.danger : cut ? tokens.labelSecondary
                                         : tokens.labelPrimary,
          flexShrink: 0, fontSize: 12.5,
        }}>{label}</span>
        {recovered && (
          // "Healed itself" badge next to the red record: the failure stays
          // inspectable, but the state of the turn is no longer the failure.
          <span data-testid="step-recovered" style={{
            flexShrink: 0, fontSize: 11, fontWeight: 700,
            color: tokens.success, padding: '0 2px',
          }}>{t('chat.process.recovered')}</span>
        )}
        {detail && (
          <span data-testid="step-detail" title={bad ? step.text : detail} style={{
            color: bad ? tokens.danger
              : isThinking ? tokens.labelTertiary : tokens.labelSecondary,
            whiteSpace: 'nowrap', overflow: 'hidden', textOverflow: 'ellipsis',
            minWidth: 0, flex: 1,
          }}>{detail}</span>
        )}
        <span style={{ marginInlineStart: 'auto', flexShrink: 0,
                       color: tokens.labelTertiary, fontSize: 11.5,
                       fontVariantNumeric: 'tabular-nums' }}>
          {trailing}
        </span>
      </div>
      {expandable && !open && (
        // The single hint that raw output exists, without a byte of it on the
        // timeline. Clicking anywhere on the row opens the full body.
        <div data-testid="step-view-output"
             onClick={() => expandable && setOpen(true)}
             style={{ display: 'flex', gap: 7, alignItems: 'center',
                      minWidth: 0, cursor: 'pointer' }}>
          <span aria-hidden style={{
            flexShrink: 0, color: tokens.labelTertiary, opacity: 0.5,
            fontFamily: MONO_STACK, fontSize: 12,
          }}>└</span>
          <span style={{
            fontSize: 11.5, color: tokens.labelTertiary, userSelect: 'none',
          }}>
            {t('chat.process.viewOutput')}
          </span>
        </div>
      )}
      {open && body && (
        <pre style={{
          // Indented under the glyph with marginInlineStart, not marginLeft:
          // RTL locales (ar/fa/he/ku/ur) mirror the whole thread.
          margin: '4px 0 6px', marginInlineStart: 18, padding: '6px 8px',
          background: tokens.toolBubble, color: tokens.labelSecondary,
          borderRadius: 6, fontSize: 12, lineHeight: 1.5,
          fontFamily: MONO_STACK, whiteSpace: 'pre-wrap',
          wordBreak: 'break-word', maxHeight: 240, overflow: 'auto',
        }}>{body}</pre>
      )}
    </div>
  );
};

// ------------------------------------------------------------------ sub-agent

/** Characters of the delegated task shown on the card, before the ellipsis. */
const SUBAGENT_TASK_CHARS = 60;

/**
 * One sub-agent call, as a card rather than a row.
 *
 * The complaint this answers: a spawned child used to be a line in the tool
 * list indistinguishable from a file read, so "a sub-agent is running" and
 * "the sub-agent has finished" were both invisible. A card shows the delegated
 * task, a clock that ticks while the child works, and — the part that matters
 * most — an unmistakable finished/failed state.
 *
 * The clock lives in this component. Its interval is created and torn down
 * from ``running`` alone, so a sibling card finishing cannot restart or reset
 * this one.
 */
const SubagentCard: React.FC<{ step: Step }> = ({ step }) => {
  const tokens = useThemeTokens();
  const t = useT();
  const tool = step.tool || 'spawn_subagent';
  const isSpawn = tool === 'spawn_subagent';
  const args = step.rawArgs || {};
  const background = args.background === true;
  const running = step.ok === null;
  const bad = step.ok === false;

  const task = String(args.task ?? '').replace(/\s+/g, ' ').trim();
  const taskSummary = task.length > SUBAGENT_TASK_CHARS
    ? `${task.slice(0, SUBAGENT_TASK_CHARS)}…` : task;

  const [now, setNow] = useState(() => Date.now() / 1000);
  useEffect(() => {
    if (!running) return undefined;
    const id = window.setInterval(() => setNow(Date.now() / 1000), 1000);
    return () => window.clearInterval(id);
  }, [running]);

  const seconds = running
    ? Math.max(0, now - step.startedAt)
    : Math.max(0, (step.ms || 0) / 1000);
  const elapsed = t('market.installElapsed', { n: Math.round(seconds) });

  const handle = parseHandle(step.text) || String(args.handle ?? '');
  const report = (step.text || '').trim();
  // A background spawn returns a handle immediately while the child keeps
  // running server-side, so "the tool returned" is not "the child is done".
  const backgroundMode = isSpawn && background;

  const state = running
    ? (backgroundMode ? 'background-running' : 'running')
    : bad ? 'failed'
    : backgroundMode ? 'background' : 'done';

  const headline = bad
    ? t('common.failed')
    : running
      ? (backgroundMode ? t('chat.subagent.background')
                        : `${t('tasks.subagents')} · ${t('common.running')}`)
      : backgroundMode ? t('chat.subagent.background')
      : t('common.done');

  const accent = bad ? tokens.danger
    : running ? (tokens.coderAccent ?? tokens.brand)
    : tokens.success;
  const icon = running ? <LoadingOutlined spin style={{ fontSize: 12 }} />
    : bad ? <CloseCircleOutlined style={{ fontSize: 12 }} />
    : <CheckCircleOutlined style={{ fontSize: 12 }} />;

  return (
    <div
      data-testid="subagent-card"
      data-state={state}
      style={{
        margin: '3px 0 4px 0', padding: '2px 0 2px 9px',
        // Nested run: a left rule, not a bordered card. It reads as a child of
        // the activity list rather than as a separate message.
        borderInlineStart: `2px solid ${accent}`,
        fontSize: 12, minWidth: 0,
      }}
    >
      <div style={{ display: 'flex', alignItems: 'center', gap: 6, minWidth: 0 }}>
        <span style={{ color: accent, flexShrink: 0 }}>
          <BranchesOutlined style={{ fontSize: 12 }} />
        </span>
        <span style={{ color: accent, flexShrink: 0 }}>{icon}</span>
        <span data-testid="subagent-state"
              style={{ fontWeight: 600, color: tokens.labelPrimary,
                       flexShrink: 0 }}>
          {headline}
        </span>
        {!isSpawn && (
          <span style={{ fontFamily: MONO_STACK, fontSize: 12,
                         color: tokens.labelTertiary, flexShrink: 0 }}>{tool}</span>
        )}
        <span data-testid="subagent-elapsed"
              style={{ marginInlineStart: 'auto', flexShrink: 0,
                       color: tokens.labelTertiary, fontSize: 12 }}>
          {elapsed}
        </span>
      </div>
      {taskSummary && (
        <div data-testid="subagent-task"
             style={{ marginTop: 3, color: tokens.labelSecondary,
                      overflow: 'hidden', textOverflow: 'ellipsis',
                      whiteSpace: 'nowrap' }}>
          {taskSummary}
        </div>
      )}
      {(backgroundMode || (!isSpawn && !!handle)) && (
        <div data-testid="subagent-handle"
             style={{ marginTop: 3, fontFamily: MONO_STACK, fontSize: 12,
                      color: tokens.labelTertiary }}>
          {t('chat.subagent.handle', { handle: handle || '…' })}
        </div>
      )}
      {backgroundMode && !running && (
        <div data-testid="subagent-hint"
             style={{ marginTop: 2, color: tokens.labelTertiary }}>
          {t('chat.subagent.pollHint')}
        </div>
      )}
      {bad && report && (
        <div data-testid="subagent-reason"
             style={{ marginTop: 3, color: tokens.danger,
                      whiteSpace: 'pre-wrap', wordBreak: 'break-word' }}>
          {report.replace(/\s+/g, ' ').trim().slice(0, 200)}
        </div>
      )}
      {!running && !bad && !backgroundMode && report && (
        <details data-testid="subagent-report" style={{ marginTop: 4 }}>
          <summary style={{ cursor: 'pointer', fontSize: 12,
                            color: tokens.labelTertiary, userSelect: 'none' }}>
            {t('chat.thread.expandResult', { n: report.length })}
          </summary>
          <pre style={{
            margin: '4px 0 2px 0', padding: '6px 8px',
            background: tokens.bgLay1, color: tokens.labelSecondary,
            borderRadius: 8, fontSize: 12, lineHeight: 1.5,
            fontFamily: MONO_STACK, whiteSpace: 'pre-wrap',
            wordBreak: 'break-word', maxHeight: 240, overflow: 'auto',
          }}>{report}</pre>
        </details>
      )}
    </div>
  );
};

// ------------------------------------------------------------------ live status

/** How much of the live reasoning the single line keeps. */
const THINK_TAIL_CHARS = 140;

/** The blinking dots at the head of the thinking line. */
const THINKING_KEYFRAMES =
  '@keyframes kairos-think-blink{0%,100%{opacity:.2}50%{opacity:1}}';

/**
 * Motion for the streaming transcript, in one block so the whole thread
 * shares it:
 *  - `kairos-row-in` — a step row or a reply block fades in on MOUNT only.
 *    React keeps the element across re-renders (stable keys), so a block that
 *    is still accumulating text does not re-animate; a newly appeared one does.
 *  - `kairos-cursor-blink` — the typewriter cursor at the tail of a streaming
 *    answer.
 */
const MOTION_KEYFRAMES =
  '@keyframes kairos-row-in{from{opacity:0;transform:translateY(4px)}to{opacity:1;transform:none}}'
  + '@keyframes kairos-cursor-blink{0%,100%{opacity:1}50%{opacity:0}}';

/**
 * The tail of the model's live reasoning, or null when the agent is not in a
 * thinking phase.
 *
 * Source: the in-flight ``stream.chunk`` bubble — the only reasoning text the
 * UI actually receives. The provider counts hidden reasoning but does not
 * stream it (`reasoning_content` is tallied, never yielded — see
 * kairos/llm/providers/openai_provider.py), so what is available to show is
 * the ``<think>`` block the Coder is asked to write into its own reply. While
 * that block is open the body has not started: that is the thinking phase, and
 * its last ~140 characters are what the single-line row shows.
 */
function liveThinkingTail(messages: Message[]): string | null {
  const last = messages[messages.length - 1];
  if (!last) return null;
  // Only while a stream is in flight. Once it is finalized (topic renamed to
  // stream.complete) or a tool call / reply lands after it, the phase is over.
  if ((last.topic || '').toLowerCase() !== 'stream.chunk') return null;
  const raw = stringifyContent(last.content);
  const open = raw.match(/<think>/i);
  if (!open || open.index === undefined) return null;
  if (/<\/think>/i.test(raw)) return null;   // the answer is starting
  const thinking = raw.slice(open.index + open[0].length).replace(/\s+/g, ' ').trim();
  if (!thinking) return null;
  return thinking.slice(-THINK_TAIL_CHARS);
}

/**
 * The three blinking dots that mark "live". Shared by the status-bar thinking
 * line and the in-transcript inline thinking row (``testid`` differs per site,
 * so tests can tell the two apart).
 */
const BlinkDots: React.FC<{ testid?: string }> = ({ testid }) => {
  const tokens = useThemeTokens();
  return (
    <span aria-hidden data-testid={testid || 'thinking-dots'}
          style={{ display: 'inline-flex', gap: 3, flexShrink: 0 }}>
      {[0, 1, 2].map((i) => (
        <span key={i} style={{
          width: 3, height: 3, borderRadius: '50%',
          background: tokens.labelTertiary,
          animation: 'kairos-think-blink 1.2s ease-in-out infinite',
          animationDelay: `${i * 0.2}s`,
        }} />
      ))}
    </span>
  );
};

/**
 * The live reasoning as ONE line: a blinking "thinking" marker and the tail of
 * the stream, clipped on the left so new text slides in from the right (a
 * terminal status line, not a paragraph). It is muted and small on purpose —
 * supporting information that must not compete with the answer.
 */
const ThinkingLine: React.FC<{ text: string; prefix?: string }> = ({ text, prefix }) => {
  const tokens = useThemeTokens();
  const t = useT();
  return (
    <div
      data-testid="thinking-line"
      style={{ display: 'flex', alignItems: 'center', gap: 8,
               fontSize: 12, minWidth: 0,
               // Status-bar chrome: this row lives OUTSIDE the scroll
               // container (so it can never cover thread content), and the
               // hairline top border is what separates it from the thread.
               paddingTop: 7, paddingBottom: 7,
               borderTop: `1px solid ${tokens.border}`,
               color: tokens.labelTertiary }}
    >
      <BlinkDots />
      <span style={{ flexShrink: 0 }}>{t('loop.agentStatus.thinking')}</span>
      {prefix ? (
        // "turn 3/8" — the run's position in the tool loop, stable while the
        // reasoning tail slides. Number-aligned so second-by-second updates
        // don't jitter the line.
        <span data-testid="thinking-line-turn"
              style={{ flexShrink: 0, fontVariantNumeric: 'tabular-nums' }}>
          {prefix}
        </span>
      ) : null}
      <span
        data-testid="thinking-line-text"
        style={{
          display: 'flex', justifyContent: 'flex-end', overflow: 'hidden',
          whiteSpace: 'nowrap', minWidth: 0, flex: 1, opacity: 0.9,
          fontFamily: MONO_STACK, fontSize: 12,
        }}
      >
        <span style={{ whiteSpace: 'nowrap' }}>{text}</span>
      </span>
    </div>
  );
};

const LiveStatusRow: React.FC<{ messages: Message[] }> = ({ messages }) => {
  const tokens = useThemeTokens();
  const t = useT();
  const live = useChatStore((s) => s.liveStatus);
  const activeTaskId = useChatStore((s) => s.activeTaskId);
  const taskStatus = useChatStore((s) => s.taskStatus);
  const progress = useChatStore((s) => s.taskProgress);
  const activityAt = useChatStore((s) => s.liveActivityAt);
  const streamTail = useMemo(() => liveThinkingTail(messages), [messages]);

  // A durable task earns a status row even when the last `agent.*` event has
  // aged out. A tool-only turn can run for minutes while `liveStatus` sits
  // null (nothing is streaming), and then the screen showed nothing at all —
  // indistinguishable from a hung app, which is exactly the question a long
  // task raises. `taskProgress` is already on the wire; this is where it
  // finally gets read.
  const tracking = !!activeTaskId
    && (taskStatus === 'running' || taskStatus === 'queued')
    && progress.steps > 0;
  // D-3: the very first progress frame of a turn can already name an in-flight
  // model call while `steps` is still 0. `tracking` alone (steps > 0) would
  // hide the row exactly while the user waits on the first token, so an
  // in-flight `progress.live` earns a row on its own.
  const visible = !!live || !!progress.live || tracking;

  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    if (!visible) return;
    // One tick a second: the row's whole value is showing that the silence
    // is being counted, so a frozen number would defeat it. Mounted only
    // while something is actually running.
    const id = window.setInterval(() => setNow(Date.now()), 1000);
    return () => window.clearInterval(id);
  }, [visible]);

  if (!visible) return null;
  // Thinking phase with reasoning to show: one rolling line instead of the
  // generic status row. The preferred source is the `agent.thinking` tail the
  // backend now streams onto ``liveStatus.text``; the `<think>`-block heuristic
  // stays as the fallback for providers that only expose reasoning inside the
  // reply body. Every other state (tool running, no reasoning yet, the turn
  // over) falls through to the row below.
  if (live && live.kind === 'thinking') {
    const fromThinking = (live.text || '').replace(/\s+/g, ' ').trim();
    const tail = fromThinking
      ? fromThinking.slice(-THINK_TAIL_CHARS)
      : streamTail;
    if (tail) {
      // The run's position in the tool loop rides along with the reasoning
      // tail — the one stable number while the text keeps sliding.
      const prefix = live.turn !== undefined
        ? (live.totalTurns !== undefined
          ? t('chat.status.turnOf', { turn: live.turn, total: live.totalTurns })
          : t('chat.status.turnOnly', { turn: live.turn }))
        : undefined;
      return <ThinkingLine text={tail} prefix={prefix} />;
    }
  }

  // "Silent for N" is measured off the last event the socket delivered, not
  // the last progress tick: progress is throttled, so it would report a
  // pause that has already ended.
  const silentFor = activityAt ? Math.max(0, Math.floor((now - activityAt) / 1000)) : 0;
  const facts: string[] = [];
  // The run's tool-loop position ("第 3/8 轮") from agent.progress / tool.call
  // metadata. Shown regardless of lane: the plain chat lane has no step count
  // at all, so this is its only quantitative progress signal.
  if (live?.turn !== undefined) {
    facts.push(live.totalTurns !== undefined
      ? t('chat.status.turnOf', { turn: live.turn, total: live.totalTurns })
      : t('chat.status.turnOnly', { turn: live.turn }));
  }
  if (tracking) {
    // What it is waiting on, before what it already did. "第 31 步" alone is
    // the same sentence for a healthy turn and for a provider that has been
    // silent for eleven minutes — this is the half that distinguishes them.
    const call = progress.live;
    if (call && call.phase !== 'streaming') {
      const waited = Math.round(
        (call.phase_s || 0)
        + Math.max(0, (now - (progress.live_at || now)) / 1000),
      );
      facts.push(t('chat.status.waitingModel', {
        model: call.model || call.provider || 'model',
        time: shortDuration(waited),
      }));
    }
    facts.push(t('chat.status.taskProgress', {
      steps: progress.steps,
      tool: progress.last_tool ? toolLabel(progress.last_tool, t) : '—',
    }));
    // The backend's `elapsed_s` is stamped at its last progress write, so add
    // the silence since then: otherwise the clock freezes exactly while the
    // user is wondering whether anything is still happening.
    const elapsed = progress.elapsed_s + silentFor;
    if (elapsed > 0) {
      facts.push(t('chat.status.taskElapsed', { time: shortDuration(elapsed) }));
    }
  }
  if (silentFor >= SILENT_HINT_S) {
    facts.push(t('chat.status.taskSilent', { s: silentFor }));
  }
  // The limit is the server's stream-stall value (fallback 120s), not a
  // hardcoded conclusion. The hint below therefore reports only how long the
  // row has been silent — never "after 120s the task pauses" as a fixed fact.
  const slow = silentFor >= getRuntimeThresholds().stream_stall_s;

  return (
    <div
      data-testid="live-status"
      style={{ paddingTop: 7, paddingBottom: 9,
               // Status-bar chrome, same contract as the ThinkingLine row:
               // this strip sits outside the scroller, so the hairline is the
               // separator from the thread and nothing can slide underneath.
               borderTop: `1px solid ${tokens.border}` }}
    >
      <div
        style={{ display: 'flex', alignItems: 'center', gap: 8,
                 fontSize: 12, color: tokens.labelTertiary }}
      >
        <LoadingOutlined spin style={{ fontSize: 12 }} />
        <span>
          {live?.kind === 'tool'
            ? t('chat.status.tool', { tool: live.detail || 'tool' })
            : t('chat.status.thinking')}
        </span>
      </div>
      {facts.length > 0 && (
        <div
          data-testid="live-status-detail"
          style={{
            marginInlineStart: 20, marginTop: 2, fontSize: 11,
            color: slow ? tokens.warning : tokens.labelTertiary,
            fontVariantNumeric: 'tabular-nums',
          }}
        >
          {facts.join(' · ')}
        </div>
      )}
      {slow && (
        <div
          data-testid="live-status-slow-hint"
          style={{ marginInlineStart: 20, marginTop: 2, fontSize: 11, color: tokens.labelTertiary }}
        >
          {t('chat.status.taskSilent', { s: silentFor })}
        </div>
      )}
    </div>
  );
};

// ------------------------------------------------------------------ bubbles

const MessageBubble: React.FC<{ message: Message; mdStyle: MarkdownStyle }> = ({
  message, mdStyle,
}) => {
  const sender = (message.sender || '').toLowerCase();
  const topic = (message.topic || '').toLowerCase();
  if (sender === 'user' || sender === 'human') return <UserBubble message={message} />;
  if (topic === 'agent.thinking') {
    return <ThinkingBubble message={message} />;
  }
  // A failed / interrupted turn is a first-class, durable notice — never a
  // normal reply. Must be checked before isReply(), because the sender is an
  // agent lane and would otherwise be rendered as a successful answer.
  if (topic === 'task.failure') return <TaskFailureBubble message={message} />;
  if (topic.startsWith('tool.')) return <ToolBubble message={message} />;
  if (sender.includes('reviewer') || topic.includes('review')) {
    return <ReviewerBubble message={message} />;
  }
  if (isReply(message)) return <AssistantBubble message={message} mdStyle={mdStyle} />;
  return <SystemBubble message={message} />;
};

/**
 * The user's prompt, right-aligned in a translucent capsule.
 *
 * This deliberately reverses the earlier "terminal echo" layout (`›` + flat
 * full-width row, both sides flush left). That layout assumed a short exchange
 * you read top to bottom; it does not survive a real turn, where 60 steps of
 * agent prose sit between two prompts. With both sides flush left there is no
 * cue for "this part is mine", and the eye has to re-read the first line of
 * every block to work out who is speaking.
 *
 * Alignment now carries the role, so there is no glyph and no role name
 * printed: the answer stays flush left at full width, the prompt is capped at
 * 78% and pushed to the right edge.
 */
const UserBubble: React.FC<{ message: Message }> = ({ message }) => {
  const tokens = useThemeTokens();
  return (
    <div
      data-testid="user-prompt"
      style={{
        display: 'flex',
        // The one thing this row must do: sit against the right edge. The
        // thread itself stays a single 768px column, so "right" means the
        // column's right edge, not the window's.
        justifyContent: 'flex-end',
        margin: '18px 0 10px', minWidth: 0,
      }}
    >
      <div style={{
        // Not `flex: 1`: a narrow prompt should be a narrow capsule, not a
        // full-width band with the text stranded at its start.
        maxWidth: '78%', minWidth: 0,
        padding: '9px 14px', borderRadius: 14,
        background: tokens.userBubble,
        border: `1px solid ${tokens.border}`,
        fontSize: 13.5, lineHeight: 1.65, fontWeight: 500,
        color: tokens.labelPrimary,
        whiteSpace: 'pre-wrap', wordBreak: 'break-word',
      }}>
        {stringifyContent(message.content)}
      </div>
    </div>
  );
};

function splitThinking(text: string): { thinking: string; body: string } {
  if (!text) return { thinking: '', body: text };
  const closed = text.match(/<think>([\s\S]*?)<\/think>/i);
  if (closed) {
    return { thinking: (closed[1] || '').trim(),
             body: text.replace(closed[0], '').trim() };
  }
  // An OPEN <think> — still streaming. Everything so far is reasoning and the
  // body has not started, so nothing belongs in the answer yet. Without this
  // the raw "<think>…" text rendered as the reply and competed with it; the
  // single-line live row is where streaming reasoning belongs.
  const open = text.match(/<think>([\s\S]*)$/i);
  if (open) return { thinking: (open[1] || '').trim(), body: '' };
  return { thinking: '', body: text };
}

/**
 * The answer.
 *
 * Rendering rules (the streaming upgrade):
 *  1. The body is split into markdown BLOCKS (parseBlocks) and each block
 *     renders keyed and fading in on mount — the "逐条浮现" effect. A block
 *     that is still accumulating stream text keeps its key, so React updates
 *     it in place without replaying the animation; the moment a new block
 *     starts it mounts and fades in.
 *  2. A fenced code block is NOT rendered on the timeline: it folds into a
 *     collapsed "查看代码 · N 行" entry (ReplyCodeFold). The reply reads as
 *     prose, and the code is one click away for whoever needs it.
 *  3. While the stream is inside an open ``<think>`` block the body has not
 *     started — the transcript used to sit blank here. The reasoning tail now
 *     renders as one muted inline line (with the blinking dots) in place, so
 *     the first millisecond of the turn is already visible.
 *  4. A blinking cursor rides the tail of the last block while the stream is
 *     in flight; it disappears when the reply settles.
 *
 * No bubble, no avatar row, no card border: the answer is the transcript's
 * body text, full width, at reading size. The thread deliberately never
 * prints a role name — a permanent test guards that.
 */
const AssistantBubble: React.FC<{
  message: Message;
  mdStyle: MarkdownStyle;
}> = ({ message, mdStyle }) => {
  const tokens = useThemeTokens();
  const t = useT();
  const raw = stringifyContent(message.content);
  const { thinking, body } = splitThinking(raw);
  const meta = message.metadata || {};
  const streaming = (message.topic || '').toLowerCase() === 'stream.chunk';
  // Thinking phase of a LIVE stream: the <think> block is open, no answer yet.
  const thinkingNow = streaming && !!thinking && !body;
  const blocks = useMemo(() => parseBlocks(body), [body, streaming]);

  return (
    <div data-testid="assistant-bubble"
         style={{ marginTop: 4, marginBottom: 2, minWidth: 0 }}>
      {thinkingNow ? (
        <div data-testid="inline-thinking"
             style={{ display: 'flex', alignItems: 'center', gap: 8,
                      fontSize: 12, color: tokens.labelTertiary,
                      margin: '6px 0', minWidth: 0 }}>
          <BlinkDots testid="inline-thinking-dots" />
          <span style={{ flexShrink: 0 }}>
            {t('chat.status.thinking')}
          </span>
          <span style={{
            flex: 1, minWidth: 0, overflow: 'hidden', whiteSpace: 'nowrap',
            textAlign: 'end', opacity: 0.9, fontFamily: MONO_STACK,
          }}>
            {thinking.replace(/\s+/g, ' ').trim().slice(-THINK_TAIL_CHARS)}
          </span>
        </div>
      ) : thinking ? (
        <details
          data-testid="think-block"
          style={{ marginBottom: 8 }}
        >
          <summary style={{ cursor: 'pointer', fontSize: 12,
                            color: tokens.labelTertiary, userSelect: 'none' }}>
            {t('chat.thread.thinking')}
          </summary>
          <div style={{ fontSize: 12, color: tokens.labelSecondary,
                        lineHeight: 1.65, marginTop: 4, paddingInlineStart: 10,
                        borderInlineStart: `2px solid ${tokens.border}`,
                        whiteSpace: 'pre-wrap', wordBreak: 'break-word' }}>
            {thinking}
          </div>
        </details>
      ) : null}
      <div style={{ fontSize: 14, color: tokens.labelPrimary, lineHeight: 1.75,
                    wordBreak: 'break-word' }}>
        {blocks.map((b, idx) => b.kind === 'code' ? (
          <ReplyCodeFold key={idx} lines={b.lines} lang={b.meta} mdStyle={mdStyle} />
        ) : (
          <div key={idx} style={{ minWidth: 0,
                                  animation: 'kairos-row-in .3s ease both' }}>
            {renderBlock(b, mdStyle)}
          </div>
        ))}
        {streaming && body && (
          <span aria-hidden data-testid="stream-cursor"
                style={{ display: 'inline-block', width: 7, height: 14,
                         marginInlineStart: 4, verticalAlign: '-2px',
                         borderRadius: 1,
                         background: tokens.coderAccent ?? tokens.brand,
                         animation: 'kairos-cursor-blink .9s steps(1) infinite' }} />
        )}
      </div>
      {/* Files this turn produced. Present the moment the reply lands (the
          chat page writes the POST response's `artifacts` onto the message)
          and again after a refresh (the persisted message carries
          `metadata.artifacts`). Renders nothing when there are none, and
          silently ignores a missing or malformed array. */}
      <ChatArtifacts artifacts={meta.artifacts} outcome={meta.outcome} />
    </div>
  );
};

/**
 * One fenced code block of a reply, folded off the timeline.
 *
 * The reply body reads as 概括说明 — the agent's answer in prose. The code it
 * quotes is supporting evidence, not the message: it renders behind a collapsed
 * entry so the timeline stays readable, and the full body is one click away.
 */
const ReplyCodeFold: React.FC<{
  lines: string[];
  lang?: string | number;
  mdStyle: MarkdownStyle;
}> = ({ lines, lang, mdStyle }) => {
  const tokens = useThemeTokens();
  const t = useT();
  return (
    <details
      data-testid="reply-code-fold"
      style={{
        margin: '8px 0',
        border: `1px solid ${tokens.border}`,
        borderRadius: 10,
        background: tokens.toolBubble,
        padding: '6px 10px',
        animation: 'kairos-row-in .3s ease both',
      }}
    >
      <summary style={{
        cursor: 'pointer', fontSize: 12,
        color: tokens.labelSecondary, userSelect: 'none',
        display: 'flex', alignItems: 'center', gap: 6,
        listStyle: 'none',
      }}>
        <CodeOutlined style={{ fontSize: 12, color: tokens.labelTertiary }} />
        <span>{t('chat.thread.viewCode', { n: lines.length })}</span>
        {lang ? (
          <span style={{
            marginInlineStart: 'auto', fontSize: 10.5,
            fontFamily: MONO_STACK, color: tokens.labelTertiary,
          }}>
            {lang}
          </span>
        ) : null}
      </summary>
      <pre style={{
        fontFamily: MONO_STACK, fontSize: 12, lineHeight: 1.55,
        background: mdStyle.codeBackground, color: mdStyle.codeColor,
        border: `1px solid ${mdStyle.border}`,
        borderRadius: 8, padding: '10px 12px',
        margin: '8px 0 2px', overflowX: 'auto',
        whiteSpace: 'pre',
      }}>
        <code>{lines.join('\n')}</code>
      </pre>
    </details>
  );
};

const ThinkingBubble: React.FC<{ message: Message }> = ({ message }) => {
  const t = useT();
  return (
    <RoleBubble
      icon={<BulbOutlined />}
      roleLabel={t('chat.thread.thinkingRole')}
      accent="#a78bfa"
      content={stringifyContent(message.content)}
      summary={t('chat.thread.thinking')}
      collapsed
    />
  );
};

const ReviewerBubble: React.FC<{ message: Message }> = ({ message }) => {
  const tokens = useThemeTokens();
  const t = useT();
  const content = stringifyContent(message.content);
  const meta = message.metadata || {};
  const score = typeof meta.score === 'number' ? meta.score : null;
  const approve = typeof meta.approve === 'boolean' ? meta.approve : null;
  return (
    <RoleBubble
      icon={<AuditOutlined />}
      accent={tokens.reviewerAccent}
      content={content}
      extra={
        (score !== null || approve !== null) ? (
          <div style={{ display: 'flex', gap: 8, marginTop: 10, flexWrap: 'wrap' }}>
            {score !== null && (
              <Tag color={score >= 80 ? 'green' : score >= 50 ? 'orange' : 'red'}>
                {t('chat.thread.score', { n: score })}
              </Tag>
            )}
            {approve !== null && (
              <Tag color={approve ? 'green' : 'red'}>
                {approve ? t('chat.thread.approved') : t('chat.thread.changesRequested')}
              </Tag>
            )}
          </div>
        ) : null
      }
    />
  );
};

const ToolBubble: React.FC<{ message: Message }> = ({ message }) => {
  const tokens = useThemeTokens();
  const t = useT();
  const meta = message.metadata || {};
  const tool = String(meta.tool || meta.name || 'tool');
  const isResult = (message.topic || '').toLowerCase() === 'tool.result';
  const body = stringifyContent(message.content);
  return (
    <RoleBubble
      icon={<ToolOutlined />}
      roleLabel={isResult
        ? t('chat.thread.toolResultRole', { tool })
        : t('chat.thread.toolLabel', { tool })}
      accent={tokens.labelTertiary}
      content={body}
      meta={message.topic}
      mono
      summary={isResult
        ? t('chat.thread.expandResult', { n: body.length })
        : undefined}
      collapsed={isResult}
    />
  );
};

const SystemBubble: React.FC<{ message: Message }> = ({ message }) => {
  const tokens = useThemeTokens();
  return (
    <div style={{ textAlign: 'center', color: tokens.labelTertiary,
                  fontSize: 12, margin: '12px 0' }}>
      {stringifyContent(message.content)}
    </div>
  );
};

/**
 * A failed / interrupted task, rendered in the thread so it survives a refresh
 * and cannot be mistaken for a finished answer. Codex-style: one line for the
 * state, one for WHY, one for what happens next. All text comes from i18n keys
 * chosen by the pure `taskFailureNotice` helper; `detail` is the provider's
 * own (already trimmed) error string.
 */
const TaskFailureBubble: React.FC<{ message: Message }> = ({ message }) => {
  const tokens = useThemeTokens();
  const t = useT();
  const meta = (message.metadata || {}) as Record<string, unknown>;
  const reasonKey = typeof meta.reasonKey === 'string' && meta.reasonKey
    ? meta.reasonKey : 'chat.page.taskFailInterrupted';
  const detail = typeof meta.detail === 'string' ? meta.detail.trim() : '';
  const retryPending = meta.retryPending === true;
  const retryLeft = typeof meta.retryLeft === 'number' ? meta.retryLeft : null;
  const nextKey = retryPending
    ? 'chat.page.taskFailNextRetry'
    : 'chat.page.taskFailNextManual';

  return (
    <div data-testid="task-failure-bubble" data-reason={reasonKey}
         style={{ display: 'flex', gap: 8, alignItems: 'flex-start',
                  margin: '10px 0 4px', minWidth: 0 }}>
      <span style={{ flexShrink: 0, color: tokens.danger, lineHeight: '21px',
                     display: 'inline-flex', alignItems: 'center' }}>
        <ExclamationCircleOutlined />
      </span>
      <div style={{ flex: 1, minWidth: 0, fontSize: 13, lineHeight: 1.6 }}>
        <div style={{ color: tokens.danger, fontWeight: 600 }}>
          {t(reasonKey)}
        </div>
        {detail ? (
          <div data-testid="task-failure-detail" style={{
            marginTop: 4, paddingInlineStart: 9,
            borderInlineStart: `2px solid ${tokens.danger}`,
            color: tokens.labelSecondary, fontSize: 12,
            fontFamily: MONO_STACK,
            whiteSpace: 'pre-wrap', wordBreak: 'break-word',
          }}>
            {t('chat.page.taskFailDetail', { detail })}
          </div>
        ) : null}
        <div data-testid="task-failure-next" style={{
          marginTop: 5, color: tokens.labelTertiary, fontSize: 12,
        }}>
          {retryPending && retryLeft !== null
            ? t(nextKey, { n: retryLeft })
            : t(nextKey)}
        </div>
      </div>
    </div>
  );
};

const RoleBubble: React.FC<{
  icon: React.ReactNode;
  /**
   * Optional by design: a reply is identified by its mark and its chrome, not
   * by a name printed above it. Step rows keep a label, because there the
   * question "which step is this" has a real answer.
   */
  roleLabel?: string;
  accent: string;
  content: string;
  meta?: string;
  extra?: React.ReactNode;
  mono?: boolean;
  summary?: string;
  collapsed?: boolean;
}> = ({ icon, roleLabel, accent, content, meta, extra, mono, summary, collapsed }) => {
  const tokens = useThemeTokens();
  // Flat, like everything else in the transcript: a glyph and an indented
  // body. The bordered role card made a tool result look like a separate
  // message from the agent; here it is clearly a sub-line of the run.
  const body = (
    <div style={{
      paddingInlineStart: 9,
      borderInlineStart: `2px solid ${tokens.border}`,
      fontSize: 12.5, lineHeight: 1.6,
      color: tokens.labelSecondary,
      fontFamily: mono ? MONO_STACK : undefined,
      whiteSpace: 'pre-wrap', wordBreak: 'break-word',
    }}>
      {content}
    </div>
  );
  return (
    <div style={{ display: 'flex', gap: 8, marginBottom: 7, minWidth: 0 }}>
      <div style={{
        width: 16, height: 20, color: accent,
        display: 'flex', alignItems: 'center', justifyContent: 'center',
        fontSize: 12, flexShrink: 0,
      }}>
        {icon}
      </div>
      <div style={{ flex: 1, minWidth: 0 }}>
        {(roleLabel || meta) && (
          <div style={{ display: 'flex', alignItems: 'center', gap: 6,
                        marginBottom: 1 }}>
            {roleLabel && <span style={{ fontSize: 12, fontWeight: 600,
                           color: tokens.labelPrimary }}>{roleLabel}</span>}
            {meta && <span style={{ fontSize: 11.5, color: tokens.labelTertiary,
                                    fontFamily: MONO_STACK }}>
                       {meta}
                     </span>}
          </div>
        )}
        {summary ? (
          <details data-testid="collapsible-body" open={!collapsed} style={{ margin: 0 }}>
            <summary style={{ cursor: 'pointer', fontSize: 11.5,
                              color: tokens.labelTertiary, userSelect: 'none' }}>
              {summary}
            </summary>
            <div style={{ marginTop: 5 }}>{body}</div>
          </details>
        ) : body}
        {extra}
      </div>
    </div>
  );
};

/** `HH:MM` off a second-resolution epoch stamp; '' when the stamp is absent. */
function clockOf(ts: number | undefined): string {
  if (!ts || ts <= 0) return '';
  const d = new Date(ts * 1000);
  return `${String(d.getHours()).padStart(2, '0')}:${String(d.getMinutes()).padStart(2, '0')}`;
}

function stringifyContent(c: Message['content']): string {
  if (typeof c === 'string') return c.replace(/^\s+/, '');
  if (c == null) return '';
  try { return JSON.stringify(c, null, 2); } catch { return String(c); }
}

