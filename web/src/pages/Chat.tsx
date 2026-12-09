import { formatError } from '../utils/formatError';
/**
 * Chat — the default landing page (replaces the old "Loop" tab).
 *
 * Two visual modes:
 *   1. Empty (no session yet): a centered hero with the composer
 *      and a couple of starter suggestions.
 *   2. Active (session selected or running): the thread on top,
 *      composer pinned to the bottom, and a topbar showing
 *      session title + round + score.
 *
 * On submit, we:
 *   1. POST /api/projects/{pid}/start with the requirement.
 *      The backend creates a new session_id, persists rounds as
 *      they land, and the WebSocket pushes messages into the chat
 *      store.
 *   2. The thread re-fetches /sessions and /sessions/{sid}/rounds
 *      on WebSocket "round.completed" events.
 *
 * On session select (sidebar click), we load the persisted rounds
 * for that session and let the WebSocket continue pushing new ones.
 */
import React, { useEffect, useState, useCallback, useRef } from 'react';
import axios from 'axios';
import { useNavigate, useParams } from 'react-router-dom';
import { Button, Tooltip, message as antMessage, App as AntdApp } from 'antd';
import { BranchesOutlined } from '@ant-design/icons';

import { useChatStore } from '../stores/chatStore';
import type { LiveCallInfo } from '../stores/chatStore';
import { useSettingsStore } from '../stores/settingsStore';
import { speak } from '../lib/voicePlayback';
import { useThemeTokens } from '../hooks/useThemeTokens';
import { useT } from '../i18n';
import { toolLabel } from '../lib/toolLabels';
import ChatThread from '../components/ChatThread';
import BackgroundTasksPill, { columnLiftFor }
  from '../components/BackgroundTasksPill';
import ChatComposer, { ChatAttachment } from '../components/ChatComposer';
import { classifyIntent } from '../utils/intent';
import { keepIfSame } from '../utils/equal';
import { normalizeArtifacts } from '../utils/artifacts';
import { taskFailureNotice } from '../lib/taskFailureNotice';
import { knownSlashCommand, type SlashCommand } from '../utils/slash';
import { isForeignProjectMessage } from '../utils/projectScope';
import { maybeRefreshProjectsForActivity } from '../utils/projectSync';
import { getRuntimeThresholds, loadRuntimeThresholds } from '../utils/duration';
import type { ChatTask, ChatTaskStatus } from '../api/client';
import { isAgentSender, isSameAgentReply, agentReplyAlreadyShown }
  from '../utils/agentBubble';
import api, { onWebSocketMessage, onWebSocketState } from '../api/client';
import type { Message, LoopSession, SessionRound } from '../types';

// R38.6.3: removed STARTER_SUGGESTIONS — 4 hardcoded Chinese
// starter chips (重构 / 测试 / 文档 / Bug) referenced files
// (server.py, teams.py) that have nothing to do with the
// user's actual project. Cluttering the empty chat without
// adding value. The composer placeholder is enough.

/**
 * R41 — the loop's terminal state, declared once.
 *
 * Every one of these topics ends the run: the loop task returns right after
 * publishing it (or, for `loop.ended`, *because* it returned). `loop.approved`
 * is deliberately NOT here — that is the *plan* approval decision, and an
 * approved plan means the loop carries on (it is not a terminal event, even
 * though an earlier version treated it as one). A rejected plan, by contrast,
 * does end the run, so `loop.rejected` stays.
 *
 * Listing them in one place is the point: "clear every running flag" and
 * "which events close a run" cannot drift apart, and a mid-run topic can never
 * be mistaken for the end of one.
 */
const LOOP_TERMINAL_TOPICS = new Set([
  // Published by the orchestrator's task-done callback — the one place that
  // runs after the loop has actually finished, on every path (approved,
  // crashed, or cancelled with Stop).
  'loop.ended',
  'loop.completed', 'loop.finished', 'loop.error',
  'loop.rejected', 'loop.plan_timeout',
  'loop.cost_cap', 'loop.time_cap', 'loop.infra_streak',
  'loop.no_progress', 'loop.stagnation', 'loop.safety_cap',
]);

/** Topics published from inside a live run (start of a round / of the run). */
const LOOP_START_TOPICS = new Set([
  'loop.started', 'loop.coder_started', 'loop.plan_started',
]);

/**
 * R42 — one chat turn's guard rails.
 *
 * The reported "agent 一直卡在正在思考" was NOT a loop: the browser's POST
 * timed out while uvicorn kept the handler alive. That orphaned handler then
 * published one late `tool.result`, which flipped the status row back to
 * "thinking", and no terminal event ever followed. Three numbers keep that
 * from happening again:
 *  - the POST waits as long as the server's whole-turn deadline (R3), so a
 *    slow but healthy turn is not abandoned halfway;
 *  - any failed POST cancels the server-side turn AND mutes its late events;
 *  - a status row with no activity for the live-stall budget retires itself
 *    (now derived from the server's silence_guard_s, fallback 150s).
 *
 * P1 changed the shape of this problem: a chat turn is now a durable task,
 * so there is no long-lived POST to abandon. The remaining guards serve the
 * legacy synchronous lane (IM clients / older builds); the task lane uses
 * server-side, progress-based stall detection instead of a wall clock.
 */
/**
 * P1: submitting a durable task is a short "CREATE" call — it must never
 * inherit the whole-turn timeout. The turn itself runs server-side with no
 * socket attached, so a long job cannot be cut in half by a browser timeout.
 */
const TASK_POST_TIMEOUT_MS = 15_000;
/** How long late WebSocket events from a cancelled turn are ignored. */
const ORPHAN_SUPPRESS_MS = 120_000;
/** How often the idle watchdog checks the status row. */
const LIVE_WATCHDOG_TICK_MS = 5_000;

/** Historical fixed budget, kept only as the documented fallback. The live
 *  value comes from the server's ``silence_guard_s`` (stream_stall_s + 30);
 *  when /status is unreachable the runtime thresholds fall back to exactly
 *  this number, so behaviour is unchanged offline. */
const FALLBACK_LIVE_STALL_MS = 150_000;
const liveStallMs = (): number => {
  const guard = getRuntimeThresholds().silence_guard_s;
  return guard > 0 ? guard * 1000 : FALLBACK_LIVE_STALL_MS;
};

/** Pure predicate behind the idle watchdog, exported for regression tests. */
export function isLiveStatusStalled(
  liveStatus: unknown, activityAt: number, now: number,
): boolean {
  return Boolean(liveStatus) && now - activityAt >= liveStallMs();
}

/**
 * Cancel a turn the browser has given up on (or that has gone silent).
 *
 * Uvicorn does not cancel a handler when its client disconnects, so the
 * model call keeps running and keeps publishing `thinking` / `tool.result`
 * events. `/chat/abort` cancels the registered handler task for real; the
 * suppression window stops any in-flight event from resurrecting the row.
 * Both calls are idempotent and fire-and-forget.
 */
export function cancelOrphanTurn(
  suppressUntilRef: React.MutableRefObject<number>,
): void {
  const st = useChatStore.getState();
  const pid = st.currentProject?.id;
  suppressUntilRef.current = Date.now() + ORPHAN_SUPPRESS_MS;
  st.setLiveStatus(null);
  if (pid) {
    api.post(`/projects/${pid}/chat/abort`).catch(() => {});
    api.post(`/projects/${pid}/stop`).catch(() => {});
  }
}

type LoopState = {
  running: boolean; round: number; last_score: number;
  last_approve: boolean; session_id?: string;
};

/**
 * Fold one GET /loop response into the loop state.
 *
 * The running flag has exactly two authoritative writers: a start event
 * (true) and a terminal event (false). The response only seeds it — and never
 * for a session a terminal event has already closed.
 */
export function mergeLoopState(
  prev: LoopState | null,
  data: any,
  ev: 'started' | 'ended' | null,
  endedSessions: Set<string>,
): LoopState | null {
  if (!data) return null;
  const sessionId = data.session_id || prev?.session_id;
  const closed = !!sessionId && endedSessions.has(sessionId);
  const running = (ev === 'ended' || closed)
    ? false
    : ev === 'started'
      ? true
      : !!data.running;
  return {
    running,
    round: Number(data.round ?? prev?.round ?? 0),
    last_score: Number(data.last_score ?? prev?.last_score ?? 0),
    last_approve: !!(data.last_approve ?? prev?.last_approve),
    session_id: sessionId,
  };
}

const Chat: React.FC = () => {
  const tokens = useThemeTokens();
  const t = useT();
  // The watchdog interval must not be rebuilt on every render (a changing
  // translate function would reset its clock forever). Keep the latest t in
  // a ref and let the interval be created exactly once.
  const tRef = useRef(t);
  tRef.current = t;
  const navigate = useNavigate();
  const { sessionId } = useParams<{ sessionId?: string }>();
  const { message: msgApi } = AntdApp.useApp();

  // D-5/D-6: pull the server's real stall thresholds + build fingerprint once.
  // Purely best-effort and non-blocking: a missing/old backend leaves the
  // historical constants in place (see utils/duration.ts).
  useEffect(() => { void loadRuntimeThresholds(); }, []);

  const currentProject = useChatStore((s) => s.currentProject);
  const currentSessionId = useChatStore((s) => s.currentSessionId);
  const setCurrentSessionId = useChatStore((s) => s.setCurrentSessionId);
  const currentMessages = useChatStore((s) => s.currentMessages);
  const setCurrentMessages = useChatStore((s) => s.setCurrentMessages);
  const appendMessage = useChatStore((s) => s.appendMessage);
  const updateMessage = useChatStore((s) => s.updateMessage);
  // Slash commands the backend will actually run: the composer offers them and
  // submit routes them. An empty list means no completion and no interception,
  // which is the old behaviour.
  const [slashCommands, setSlashCommands] = useState<SlashCommand[]>([]);
  useEffect(() => {
    if (!currentProject) {
      setSlashCommands([]);
      return;
    }
    let alive = true;
    api.get<{ commands: SlashCommand[] }>(`/borrowed/${currentProject.id}/slash`)
      .then((r) => { if (alive) setSlashCommands(r.data?.commands || []); })
      .catch(() => { if (alive) setSlashCommands([]); });
    return () => { alive = false; };
  }, [currentProject]);
  const appendStreamChunk = useChatStore((s) => s.appendStreamChunk);
  const finalizeStream = useChatStore((s) => s.finalizeStream);
  const setSessions = useChatStore((s) => s.setSessions);
  // P1: durable task state is persisted in the store (survives a refresh),
  // unlike `busy` / `liveStatus` which are deliberately transient. It is read
  // with getState() where it matters (event handlers, focus effects) rather
  // than subscribed here, because no pixel of this page renders it directly —
  // the pill above the composer renders the cross-project list instead.

  const [busy, setBusy] = useState(false);
  // P1 follow-up: tasks that keep working while the user looks elsewhere.
  // Cross-project on purpose — a task survives a project switch, so the header
  // pill is the only place it can still be seen (and cancelled).
  const [bgTasks, setBgTasks] = useState<ChatTask[]>([]);
  // The task panel opens downward, straight over the composer. Rather than
  // flipping it upward (which covered the tail of the reply being read), the
  // whole column above the composer lifts by exactly the panel's measured
  // height, so the panel lands in the space that was freed and the text box
  // never moves or gets covered. Closed → the column returns to rest.
  const [pillPanel, setPillPanel] = useState<{ open: boolean; height: number }>(
    { open: false, height: 0 });
  // Stable on purpose: the pill reads this through a ref, but a new identity
  // per render is still a dependency churn waiting to become a loop.
  const onPillOpenChange = useCallback((open: boolean, height: number) => {
    setPillPanel((prev) => (
      prev.open === open && prev.height === height ? prev : { open, height }
    ));
  }, []);
  // The in-flight turn's abort handle. The send button turns into a stop
  // button while ``busy``; pressing it aborts the POST (the backend's handler
  // is cancelled with the connection, which kills the LLM call it is waiting
  // on) and asks the backend to stop a background loop if one was started.
  const abortRef = useRef<AbortController | null>(null);
  // After a stop, the backend may still emit a few in-flight thinking /
  // progress events while its cancellation propagates. Without this window
  // each one flips the status row back to "thinking" — the exact "stopped
  // but still thinking" lock the user reported. A new submit clears it.
  const suppressWsStatusUntilRef = useRef<number>(0);
  // `busy` is cleared only by a terminal `chat.task.*` frame (or a /chat
  // response) -- nothing else owns it. A frame that never arrives therefore
  // freezes the composer: grey input, spinning send button, no error, and a
  // backend that finished minutes ago. The idle watchdog below reconciles it
  // against the server; this ref is how that timer (created once) reads the
  // current value without re-subscribing.
  const busyRef = useRef(false);
  useEffect(() => { busyRef.current = busy; }, [busy]);
  const [loopState, setLoopState] = useState<LoopState | null>(null);
  // The loop runs in the background and takes no screen: no view switch, no
  // banner, no header badge. `loopState` is kept only so the composer can
  // still stop a live run through its normal Stop action — it is never
  // rendered as loop chrome.
  //
  // `endedSessionsRef` holds the sessions whose run we have seen end. A
  // GET /loop response may only *seed* the running flag; once a terminal event
  // has closed a session, no later refetch may resurrect it. The old code
  // applied every refetch verbatim — and since `loop.completed` is published
  // from *inside* the still-unwinding loop task, the refetch it triggered read
  // `running: true`, nothing followed it, and "运行中" sat on screen for good
  // next to the final "评分 100".
  const endedSessionsRef = useRef<Set<string>>(new Set());
  const [planState, setPlanState] = useState<{
    pending: boolean; text: string; decision: string | null;
    round: number;
  } | null>(null);
  const [askState, setAskState] = useState<{
    pending: boolean; question: string; context: string; round: number;
  } | null>(null);
  const [wsState, setWsState] = useState<'connecting' | 'open' | 'closed'>('closed');
  // component state is captured at render time and goes stale by the
  // time a chat reply returns, which used to render the single-turn
  // reply twice (once from the WS `agent.chat` event, once from the
  // REST response append below).
  // Last (project, session) whose history we hydrated. The loop
  // lifecycle handler loads history directly and then navigates,
  // which re-triggers the effect below — without this guard the
  // same session's rounds are fetched twice in a row.
  const lastLoadedRef = useRef('');

  // ----- Helpers -----
  // Load one session's full history from the backend and rehydrate
  // the chat thread with Message-like bubbles.
  // R38.6.4 #3: convert a backend chat-message (from
  // /api/projects/{id}/chat-messages) into the in-store Message shape.
  // We preserve all the fields the chat thread needs (id, sender,
  // topic, content, timestamp, metadata) so the bubble can be
  // rendered identically to a live WS message.
  const toMsgFromBackend = (m: any): Message => ({
    id: m.id,
    sender: m.sender,
    receiver: m.receiver || '',
    topic: m.topic || '',
    content: m.content ?? '',
    msg_type: m.msg_type || 'text',
    timestamp: m.timestamp || 0,
    metadata: m.metadata || {},
  });

  // Load every chat message of a project from the DB, paging backwards
  // with the keyset cursor until the history is exhausted.
  //
  // R38.6.5: this used to be a single ``limit=200`` request with no
  // topic filter. On any project that has streamed a reply, the newest
  // 200 rows of the ``messages`` table are ~all ``stream.chunk``
  // deltas, so the request came back with zero real chat bubbles and
  // the thread looked empty even though the DB held the whole
  // conversation. ``chat_only`` keeps just the conversation topics.
  const fetchAllChatMessages = useCallback(async (pid: string): Promise<Message[]> => {
    const PAGE = 500;
    const MAX_PAGES = 40;  // 20k bubbles — far beyond real usage
    const out: Message[] = [];
    let beforeTs = 0;
    let beforeId = '';
    for (let page = 0; page < MAX_PAGES; page += 1) {
      const params: Record<string, unknown> = { limit: PAGE, chat_only: true };
      if (beforeTs) {
        params.before_ts = beforeTs;
        params.before_id = beforeId;
      }
      const r = await api.get<{ messages: any[] }>(
        `/projects/${pid}/chat-messages`, { params });
      const batch = r.data.messages || [];
      if (!batch.length) break;
      for (const m of batch) out.push(toMsgFromBackend(m));
      const last = batch[batch.length - 1];
      const nextTs = last?.timestamp || 0;
      const nextId = last?.id || '';
      // A cursor that does not advance would page forever.
      if (batch.length < PAGE || (nextTs === beforeTs && nextId === beforeId)) {
        break;
      }
      beforeTs = nextTs;
      beforeId = nextId;
    }
    return out;
  }, []);

  // Merge the DB history with the thread this browser already has.
  //
  // R38.6.5: the DB only started persisting the user's own messages
  // now, so anything sent earlier (plus the optimistic bubble for a
  // message still in flight) exists only in the local store. The DB is
  // authoritative for the agent side, the local store fills in the
  // user side.
  //
  // Dedupe by id first (agent rows carry the same bus id in both
  // copies). User rows need content matching too: the optimistic
  // bubble has a locally generated id (``user-<ms>``) while its
  // persisted twin has a bus id, so collapse a local user bubble when
  // a DB copy with the same text within 5s exists — and only then, so
  // two genuinely identical messages sent minutes apart both survive.
  const mergeHistory = (dbMsgs: Message[], localMsgs: Message[]): Message[] => {
    const seenIds = new Set<string>();
    const textOf = (m: Message) =>
      (typeof m.content === 'string' ? m.content : JSON.stringify(m.content ?? '')).trim().slice(0, 200);
    const isUser = (m: Message) => (m.sender || '') === 'user';
    const out: Message[] = [];
    const dbUser: { text: string; ts: number }[] = [];
    // The agent side is de-duplicated the same way. The REST fallback bubble
    // (``chat-reply-<ms>``, sender 'coder') has its own local id, so id
    // matching alone never caught its persisted twin — the thread showed the
    // same answer twice after any refresh / project switch.
    const dbAgent: { text: string; ts: number }[] = [];
    for (const m of dbMsgs) {
      if (!m || !m.id || seenIds.has(m.id)) continue;
      seenIds.add(m.id);
      if (isUser(m)) dbUser.push({ text: textOf(m), ts: m.timestamp || 0 });
      else if (isAgentSender(m.sender)) {
        dbAgent.push({ text: textOf(m), ts: m.timestamp || 0 });
      }
      out.push(m);
    }
    for (const m of localMsgs) {
      if (!m || !m.id || seenIds.has(m.id)) continue;
      const text = textOf(m);
      const ts = m.timestamp || 0;
      if (isUser(m)) {
        if (dbUser.some((d) => d.text === text && Math.abs(d.ts - ts) <= 5)) continue;
      } else if (isAgentSender(m.sender) && text
                 && dbAgent.some((d) => d.text === text
                                        && Math.abs(d.ts - ts) <= 10)) {
        continue;
      }
      seenIds.add(m.id);
      out.push(m);
    }
    out.sort((a, b) => (a.timestamp || 0) - (b.timestamp || 0));
    return out;
  };

  // Rehydrate the chat thread for a project, optionally scoped to one
  // session's loop rounds. R38.6.5: ``sid`` may be null — the middle
  // panel then shows the project's whole conversation instead of an
  // empty thread when no session is selected.
  const loadHistory = useCallback(async (pid: string, sid: string | null) => {
    lastLoadedRef.current = `${pid}:${sid || ''}`;
    const msgs: Message[] = [];
    // Rounds carry the Coder summary + Reviewer verdict for each loop turn
    // — the loop half of the conversation. The id includes the round's own
    // session: one project can hold several sessions whose round numbers
    // repeat, and a collision there makes mergeHistory silently drop the
    // second copy.
    const pushRounds = (rounds: SessionRound[], fallbackScope: string) => {
      for (const rd of rounds) {
        const scope = rd.session_id || fallbackScope;
        if (rd.coder_summary) {
          msgs.push({
            id: `${scope}-${rd.round}-coder`,
            sender: 'coder',
            receiver: 'user',
            topic: 'coder.summary',
            content: rd.coder_summary,
            msg_type: 'text',
            timestamp: rd.created_at,
            metadata: { round: rd.round },
          });
        }
        if (rd.review_summary || rd.score) {
          msgs.push({
            id: `${scope}-${rd.round}-reviewer`,
            sender: 'reviewer',
            receiver: 'coder',
            topic: 'reviewer.summary',
            content: rd.review_summary,
            msg_type: 'text',
            timestamp: rd.created_at,
            metadata: {
              round: rd.round,
              score: rd.score,
              approve: !!rd.approve,
            },
          });
        }
      }
    };
    if (sid) {
      try {
        const r = await api.get<{ rounds: SessionRound[] }>(
          `/projects/${pid}/sessions/${sid}/rounds`);
        pushRounds(r.data.rounds || [], sid);
      } catch {
        /* no rounds yet / offline — chat messages below still load */
      }
    } else {
      // R40: with no session selected the thread must still show the loop
      // history. It used to arrive only through the session route above,
      // so once the page stopped auto-opening the newest session (that
      // yanked the user out of whatever they were reading) every round
      // silently disappeared: a project holding 6268 rows showed the 2
      // bubbles that happened to sit under a chat topic.
      try {
        const r = await api.get<{ rounds: SessionRound[] }>(
          `/projects/${pid}/rounds`);
        pushRounds(r.data.rounds || [], 'project');
      } catch {
        /* no rounds yet / offline */
      }
    }
    let dbMsgs: Message[] = [];
    try {
      dbMsgs = await fetchAllChatMessages(pid);
    } catch {
      /* offline / endpoint down — fall through to the local thread */
    }
    const st = useChatStore.getState();
    const localMsgs = st.currentProject?.id === pid
      ? st.currentMessages
      : (st.messagesByProject[pid] || []);
    const merged = mergeHistory(msgs.concat(dbMsgs), localMsgs);
    // R38.6.4: never wipe a thread we failed to reload (backend down)
    // — the local store is then the only copy the user can still see.
    if (merged.length) setCurrentMessages(merged);
  }, [fetchAllChatMessages, setCurrentMessages]);

  // ----- WebSocket plumbing -----
  //
  // The backend sends three envelope types:
  //   { type: "init", agents, messages }       — sent on connect
  //   { type: "agent_update", agents }        — agent state refresh
  //   { type: "activity", message }           — agent activity event
  //
  // Activity events carry a `message` whose own `topic` field is the
  // actual event name (e.g. "loop.coder_started", "agent.response",
  // "tool.call"). The Loop.tsx page is the reference for the full
  // topic vocabulary.
  useEffect(() => {
    const offMsg = onWebSocketMessage((data) => {
      const envType = (data.type || '').toString();

      // ----- init / agent_update -----
      if (envType === 'init' || envType === 'agent_update') {
        return;  // nothing chat-specific to do; legacy Loop uses these
      }

      if (envType !== 'activity' || !data.message) {
        return;  // unknown envelope; ignore
      }

      // ----- activity: dispatch on the inner topic -----
      const msg = data.message;
      const topic = (msg.topic || '').toString();

      // A project this client has never seen — a WeChat / IM conversation
      // creates one server-side the moment someone messages the bot — is
      // announced here before any browser knows about it. Re-read the project
      // list so the sidebar can show it while the app is open, instead of
      // waiting for the user to reload. The shell (AppLayout) listens for the
      // same thing; the throttle in `utils/projectSync` is shared, so the two
      // listeners together still cost at most one GET /projects per second,
      // and a failed read silently keeps the list it already has.
      //
      // Deliberately BEFORE the project-isolation return below: a foreign
      // project's event is exactly the one that must not be dropped here.
      maybeRefreshProjectsForActivity(msg);

      // The background-task pill is now scoped to the open project, so a
      // foreign project's task frame must NOT refresh it — that was the
      // "other chat's task shows up here" leak. Its own frames still pass the
      // isolation return below. Refresh only for a task belonging to this
      // project (a frame with no project id is legacy; let it through so the
      // pill can still repair its count from the polled source).
      if (topic.startsWith('chat.task.')) {
        const framePid = (msg.metadata as Record<string, unknown> | undefined)
          ?.project_id;
        if (!framePid || framePid === currentProject?.id) {
          refreshBgTasksRef.current();
        }
      }

      // Project isolation (the "回答串到不同的聊天界面" bug). The backend
      // fans EVERY project's activity out to every connected client, so
      // without this check another project's reply was appended into the
      // thread on screen — and snapshotted into it on the next project switch.
      // Resolve the event's project from `metadata.project_id` (authoritative
      // when present) or, failing that, the sender's "<project>.lane" prefix,
      // and drop it when it provably belongs to a project that is not the one
      // open. This guards EVERY path below — the live-status chain, the
      // stream/append bubbles and the loop lifecycle — so a foreign project's
      // streamed tokens can't leak into the current bubble either.
      //
      // A message with no project signal at all (projectId → '') is left alone:
      // the local short-form senders ("coder", "orchestrator", "user") carry no
      // project, and guessing would break the ordinary single-project flow.
      //
      // Dropped rather than buffered into messagesByProject[other]: when the
      // user switches to that project, loadHistory() refetches its whole thread
      // from the backend (the authoritative store) anyway, so a live buffer
      // would only duplicate what the refetch already delivers — while growing
      // localStorage for projects the user is not even looking at.
      if (isForeignProjectMessage(msg, currentProject?.id ?? null)) {
        return;
      }

      // R38.6.3: filter out the per-turn "Turn X/Y: reasoning..."
      // chatter. It's a status message for the Coder's tool loop,
      // not a chat bubble — surfacing it in the chat thread
      // clutters the conversation with progress noise. The Workbench
      // progress display subscribes to ``agent.progress`` for the
      // same data. Here we just don't add it to the chat.
      // R38.8: keep the live status row in sync with what the agent is doing.
      // `agent.progress` is still not rendered as a message — it is per-turn
      // chatter — but it is exactly the signal the status row needs.
      //
      // `agent.thinking` now carries the model's hidden-reasoning TAIL (the
      // backend publishes it throttled while a thinking model works), so it
      // feeds the single rolling line instead of becoming a bubble per chunk.
      const thinkingMeta = (msg.metadata || {}) as Record<string, unknown>;
      const thinkingText = topic === 'agent.thinking'
        ? String(msg.content ?? '') : '';
      // Post-stop suppression: in-flight events from a turn the user just
      // stopped must not resurrect the "thinking" row (see the ref above).
      const wsStatusSuppressed =
        Date.now() < suppressWsStatusUntilRef.current;
      if (wsStatusSuppressed && (topic === 'agent.progress'
          || topic === 'agent.thinking' || topic === 'tool.call'
          || topic === 'tool.result')) {
        return;  // keep the message out of the status row only
      }
      // R42: a live event is activity and resets the idle watchdog clock.
      // Deliberately AFTER the suppression check: an orphaned turn's late
      // events must not keep re-stamping themselves as "alive".
      useChatStore.getState().noteLiveActivity();

      // ----- P1: durable task lifecycle -----
      // These events drive the task pill and the composer lock. They are
      // status, not conversation: never rendered as bubbles, never counted
      // as the agent's reply. A paused task stays bound so "continue" is
      // available; only a truly terminal status unlocks the composer.
      if (topic.startsWith('chat.task.')) {
        const meta = (msg.metadata || {}) as Record<string, any>;
        const st = useChatStore.getState();
        const taskId = String(meta.task_id || '');
        const status = String(meta.status || '') as ChatTaskStatus;
        if (taskId && (!st.activeTaskId || st.activeTaskId === taskId)) {
          if (topic.endsWith('.progress')) {
            const rows = Array.isArray(meta.live) ? meta.live : [];
            st.setActiveTask(taskId, 'running', {
              steps: Number(meta.steps || 0),
              last_tool: String(meta.last_tool || ''),
              elapsed_s: Number(meta.elapsed_s || 0),
              // One row: the status line has room for one sentence about what
              // it is waiting on, and the backend already trims it to one.
              live: rows.length ? (rows[0] as LiveCallInfo) : null,
            });
          } else if (status) {
            st.setActiveTask(taskId, status, {
              reason: String(meta.reason || ''),
              // A paused/completed task has nothing in flight as far as this
              // row is concerned; the task pill owns the post-mortem.
              live: null,
            });
          }
        }
        const terminal = status === 'succeeded' || status === 'failed'
          || status === 'cancelled' || status === 'paused';
        if (terminal) {
          setBusy(false);
          st.setLiveStatus(null);
          // A failed / interrupted turn must leave a trace IN THE THREAD, not
          // just update the task pill or flash a toast that vanishes. The
          // backend already publishes error / failure_kind / retry_left here;
          // render them as a durable, Codex-style failure notice so the user
          // can see WHY the review stopped and what happens next. Dedupe on a
          // fixed id: a task can emit several terminal frames on a retry chain.
          const notice = taskFailureNotice(topic, status, meta);
          if (notice) {
            const fresh = useChatStore.getState();
            const noticeId = `task-failure-${taskId || Date.now()}`;
            const already = fresh.currentMessages.some((m) => m.id === noticeId);
            if (!already) {
              fresh.appendMessage({
                id: noticeId,
                sender: `${meta.project_id || 'system'}.coder`,
                receiver: 'user',
                topic: 'task.failure',
                content: '',
                msg_type: 'status',
                timestamp: Date.now() / 1000,
                metadata: {
                  mode: 'task',
                  taskId,
                  reasonKey: notice.reasonKey,
                  detail: notice.detail,
                  retryPending: notice.retryPending,
                  retryLeft: notice.retryLeft,
                  failureKind: typeof meta.failure_kind === 'string'
                    ? meta.failure_kind : '',
                },
              });
            }
          }
          if (status === 'succeeded') {
            // The Coder already publishes `agent.chat` over the bus. The
            // terminal event carries the reply too, so a dropped/late WS
            // frame can never leave the thread without the answer.
            const reply = String(meta.reply || '').trim();
            const arts = meta.artifacts;
            const fresh = useChatStore.getState();
            const shown = [...fresh.currentMessages].reverse().find((m) =>
              isSameAgentReply(m, { sender: 'coder', content: reply }));
            if (reply && !shown) {
              fresh.appendMessage({
                id: `task-reply-${taskId || Date.now()}`,
                sender: 'coder',
                receiver: 'user',
                topic: 'agent.chat_reply',
                content: reply,
                msg_type: 'text',
                timestamp: Date.now() / 1000,
                metadata: { mode: 'task', artifacts: arts || [] },
              });
            } else if (shown) {
              // The streamed bubble is already on screen — pin the turn's
              // artifacts onto it so the cards render, without a second copy.
              const existing = normalizeArtifacts(shown.metadata?.artifacts);
              const incoming = normalizeArtifacts(arts);
              if (!existing.length && incoming.length) {
                fresh.updateMessage(shown.id, {
                  metadata: { ...(shown.metadata || {}), artifacts: incoming },
                });
              }
            }
          } else if (status === 'failed') {
            msgApi.error(String(meta.error || msg.content
                                 || t('chat.page.submitFailed')));
          }
        }
        return;
      }
      if (topic === 'agent.progress') {
        // The progress frame carries {turn, total_turns} (1-based). It is the
        // only answer to "how far into the tool loop is this run?" — without
        // it a long task reads as an unbounded "thinking…".
        const pm = (msg.metadata || {}) as Record<string, unknown>;
        const progTurn = typeof pm.turn === 'number' ? pm.turn : undefined;
        const progTotal = typeof pm.total_turns === 'number'
          ? pm.total_turns : undefined;
        useChatStore.getState().setLiveStatus({
          kind: 'thinking',
          ...(progTurn !== undefined ? { turn: progTurn } : {}),
          ...(progTotal !== undefined ? { totalTurns: progTotal } : {}),
        });
      } else if (topic === 'agent.thinking') {
        // `thinking_done` is the closing hint: the answer is about to start, so
        // drop the stale tail (and let the process step below carry it). Any
        // other hint is the live text for the rolling line. Either way the
        // run's turn counter rides along — the thinking row keeps showing
        // "turn 3/8" while the reasoning tail slides.
        const prevLive = useChatStore.getState().liveStatus;
        useChatStore.getState().setLiveStatus(
          thinkingMeta.thinking_done === true
            ? { kind: 'thinking', turn: prevLive?.turn,
                totalTurns: prevLive?.totalTurns }
            : { kind: 'thinking', text: thinkingText || undefined,
                turn: prevLive?.turn, totalTurns: prevLive?.totalTurns });
      } else if (topic === 'tool.call') {
        const md = (msg.metadata || {}) as Record<string, unknown>;
        const name = md.tool || md.name || '';
        const prevLive = useChatStore.getState().liveStatus;
        // tool.call carries the same 1-based turn; prefer its own stamp and
        // keep the run total announced by the progress frame.
        const callTurn = typeof md.turn === 'number' ? md.turn : prevLive?.turn;
        useChatStore.getState().setLiveStatus({
          kind: 'tool',
          detail: name ? toolLabel(String(name), t) : undefined,
          ...(callTurn !== undefined ? { turn: callTurn } : {}),
          ...(prevLive?.totalTurns !== undefined
            ? { totalTurns: prevLive.totalTurns } : {}),
        });
      } else if (topic === 'tool.result') {
        const prevLive = useChatStore.getState().liveStatus;
        useChatStore.getState().setLiveStatus({
          kind: 'thinking',
          ...(prevLive?.turn !== undefined ? { turn: prevLive.turn } : {}),
          ...(prevLive?.totalTurns !== undefined
            ? { totalTurns: prevLive.totalTurns } : {}),
        });
      } else if (topic === 'stream.chunk') {
        // R38.6: collapse per-token chunks into ONE bubble per sender. This
        // has to happen here, in the live status chain: the topic filter
        // further down returns early for anything it does not list, so the
        // older copy of this branch after the filter never runs (dead code).
        const chunkContent = typeof msg.content === 'string'
          ? msg.content
          : JSON.stringify(msg.content || '');
        appendStreamChunk(
          msg.sender || 'agent',
          chunkContent,
          {
            topic,
            receiver: msg.receiver || '',
            metadata: msg.metadata || {},
            timestamp: msg.timestamp || Date.now() / 1000,
          },
        );
        // The answer is starting, so the reasoning is over: drop the tail the
        // rolling line was showing (it would otherwise keep sliding while the
        // reply streamed). The run's turn counter rides along.
        const prevLive = useChatStore.getState().liveStatus;
        if (prevLive?.text) {
          useChatStore.getState().setLiveStatus({
            kind: 'thinking',
            ...(prevLive.turn !== undefined ? { turn: prevLive.turn } : {}),
            ...(prevLive.totalTurns !== undefined
              ? { totalTurns: prevLive.totalTurns } : {}),
          });
        }
        return;
      } else if (topic === 'agent.response' || topic === 'task.result'
                 || topic === 'task.error' || topic === 'agent.chat') {
        useChatStore.getState().setLiveStatus(null);
      }
      if (topic === 'agent.progress') return;
      // A mid-stream reasoning hint belongs to the live rolling line only.
      // Publishing one bubble per throttled hint would bury the reply in
      // thinking tails; the closing hint (thinking_done) still lands below as
      // one process step.
      if (topic === 'agent.thinking' && thinkingMeta.transient === true) return;
      const content = (msg.content ?? '').toString();
      const isTurnProgress = /^Turn \d+\/\d+:\s*reasoning/i.test(content);

      // R38.6.3: skip ``agent.response`` and ``task.result`` here.
      // Both events carry the same final text that the
      // ``stream.chunk`` events already streamed into a single
      // bubble. Without this filter the user sees the same
      // response 3 times (stream.chunk bubble + agent.response
      // bubble + task.result bubble). Terminal events for these
      // topics are handled below (line ~217) — ``finalizeStream``
      // closes the stream bubble. We don't append them.
      if (topic === 'agent.response' || topic === 'task.result') {
        // fall through to the lifecycle handlers below
      } else if (topic === 'agent.thinking' && !isTurnProgress) {
        // (handled below)
      } else if (topic === 'agent.chat' || topic === 'tool.call'
          || topic === 'tool.result' || topic === 'task.error') {
        // (handled below)
      } else if (topic.startsWith('loop.')) {
        // Loop lifecycle (loop.coder_started, loop.completed, …) is handled by
        // the block further down: it switches the URL to the new session and
        // refreshes the topbar/sidebar. It never renders a bubble.
        // NOTE: without this branch the early return below swallowed every
        // loop.* event, which made that whole block dead code.
      } else {
        return;  // unknown topic — don't render a bubble
      }

      // User-visible chat bubbles: any agent activity that's worth
      // showing in the thread. Topics we surface:
      //   agent.thinking  — Coder started a new turn
      //   agent.chat       — generic agent chat (e.g. reviewer ask)
      //   tool.call        — tool invocation
      //   tool.result      — tool returned
      //   task.error       — agent hit an error
      //   stream.chunk     — streaming text delta (collapse into one bubble)
      //   agent.response / task.result are SKIPPED here — they're
      //   just terminal markers for the same content already shown
      //   via stream.chunk. They get their ``finalizeStream`` call
      //   below.
      if ((topic === 'agent.thinking' && !isTurnProgress)
          || topic === 'agent.chat' || topic === 'tool.call'
          || topic === 'tool.result' || topic === 'task.error') {
        // Dedupe: for single-turn chat the REST response is appended
        // by handleSubmit as well (topic agent.chat_reply). If that
        // bubble already landed with the same content, don't append
        // the WS copy — show the reply exactly once.
        //
        // R38.6.4: the previous window (15s) was too tight. The Coder
        // sometimes publishes the WS event before the REST response
        // comes back, and vice versa, with enough delay that the
        // timestamp comparison could miss. We now dedupe on content
        // match alone (no timestamp) — the content is unique enough
        // (a multi-sentence LLM reply) that a same-content match
        // within a 60s window is almost certainly the same reply
        // arriving via two paths.
        if (topic === 'agent.chat' || topic === 'agent.chat_reply') {
          const wsContent = typeof msg.content === 'string'
                              ? msg.content.trim() : '';
          if (wsContent) {
            // The sender test lives in utils/agentBubble: it knows EVERY lane
            // the backend publishes under — including ``skeleton``, the
            // general lane's sender. The inline copy here used to miss it, so
            // a routed question answered on the general lane rendered the WS
            // bubble and then the identical REST bubble ("回复两次").
            const dup = agentReplyAlreadyShown(
              useChatStore.getState().currentMessages, wsContent, msg.sender);
            if (dup) {
              // Already on screen. Close any open stream bubble for this
              // sender so the *next* turn's chunks start a fresh bubble
              // instead of appending to this one (which would read as the
              // same answer arriving twice).
              finalizeStream(msg.sender || 'agent');
              return;
            }
          }
        }
        appendMessage({
          id: msg.id || `ws-${Date.now()}-${Math.random().toString(16).slice(2)}`,
          sender: msg.sender || 'agent',
          receiver: msg.receiver || '',
          topic,
          content: msg.content ?? '',
          msg_type: msg.msg_type || 'text',
          timestamp: msg.timestamp || Date.now() / 1000,
          metadata: msg.metadata || {},
        });
        // A reply is the end of a turn: close the stream bubble (if this turn
        // streamed one) so the next turn's chunks start a fresh bubble instead
        // of appending to this one.
        if (topic === 'agent.chat' || topic === 'agent.chat_reply') {
          finalizeStream(msg.sender || 'agent');
        }
        return;
      }

      // Terminal events for the streaming bubble. We don't need to
      // do anything visual (the stream bubble already has the full
      // text), but we call finalizeStream so a new stream.chunk
      // (next turn) starts a fresh bubble instead of appending to
      // the now-finalized one.
      //
      // R38.6.4: also surface a task-completion toast. Previously
      // the user only saw the result by scrolling the chat; if
      // they had switched tabs or were in another part of the app
      // the agent's finish was silent. Now: task.result → "Done"
      // success toast, task.error → "Failed" error toast. The
      // toast text is short so it doesn't drown out the chat
      // content (the bubble carries the actual output).
      if (topic === 'agent.response' || topic === 'task.result' || topic === 'task.error') {
        finalizeStream(msg.sender || 'agent');
        if (topic === 'task.result') {
          // R38.6.4: stricter error detection. The earlier loose
          // regex ``/error|fail|exception|traceback/i`` fired on
          // benign LLM text like "I checked the error logs" or
          // "no exceptions were raised". We now require an obvious
          // error signal: a top-of-message Error / Exception
          // prefix, or an explicit "failed" / "traceback" keyword
          // (LLMs rarely write "failed" except in error context),
          // or a stack-frame line.
          const trimmed = content.trim();
          const isErr = (
            /^\s*(Error|Exception|Fatal|TypeError|ValueError|KeyError|AttributeError|ImportError|RuntimeError)\s*[:(]/i.test(trimmed)
            || /\btraceback\b/i.test(trimmed)
            || /\b(stack trace|stacktrace)\b/i.test(trimmed)
            || /\b(failed|FAIL)\b(?!\s+to\b)/i.test(trimmed)
          );
          if (isErr) {
            msgApi.error(t('chat.page.taskFailed'));
          } else {
            msgApi.success(t('chat.page.taskDone'));
          }
        } else if (topic === 'task.error') {
          msgApi.error(t('chat.page.taskError', { detail: content.slice(0, 120) }));
        }
      }

      // Loop lifecycle. The topics that matter are declared at module level:
      // a start topic says the run is live, a terminal topic says it is over.
      if (LOOP_START_TOPICS.has(topic) || LOOP_TERMINAL_TOPICS.has(topic)
          || topic === 'loop.approved') {
        const ended = LOOP_TERMINAL_TOPICS.has(topic);
        const started = LOOP_START_TOPICS.has(topic);
        const wsSid = msg.metadata?.session_id;
        if (ended && wsSid) endedSessionsRef.current.add(wsSid);
        if (ended) {
          // Explicit terminal state, applied synchronously — the one thing the
          // previous version never did. The loop task is still unwinding when
          // it publishes a terminal topic, so the refetch below (and anything
          // else that reads GET /loop) reports `running: true`; with no event
          // after it, that stale `true` was what kept "运行中" on screen next to
          // the final score. Clearing here means the badge comes off the moment
          // the run ends — approved, crashed, or stopped.
          setLoopState((prev) => (prev && prev.running
            ? { ...prev, running: false } : prev));
        }
        // The run stays in the background: nothing here navigates, so the
        // thread the user is reading is never replaced by the fresh session
        // (the sidebar lists it, and the loop page has its own tab).
        if (currentProject) {
          api.get<{ sessions: LoopSession[] }>(`/projects/${currentProject.id}/sessions`)
            .then((r) => setSessions(r.data.sessions || []))
            .catch(() => {});
          api.get(`/projects/${currentProject.id}/loop`)
            .then((r) => setLoopState((prev) => mergeLoopState(
              prev, r.data, ended ? 'ended' : started ? 'started' : null,
              endedSessionsRef.current,
            )))
            .catch(() => {
              // The fetch is best-effort: round/score stay as they were, and
              // because a terminal event already cleared the flag above there
              // is no state to guess at.
            });
          // Pull the thread in only when the turn is over, so its replies
          // land where the user is looking. Mid-run refreshes would race
          // the WebSocket and buy nothing — the run is deliberately hidden.
          if (ended || topic === 'loop.approved') {
            loadHistory(currentProject.id, sessionId ?? null);
          }
        }
        // Plan / Ask state — the orchestrator doesn't publish these
        // over WS, so the polling effect below picks them up.
        return;
      }

      // All other topics (loop.* details, precheck.*, regression.*,
      // cost_cap, safety_cap, etc.) are surfaced by the session
      // list / topbar / Trace page — we don't render them in the
      // thread itself.
    });
    const offState = onWebSocketState((s) => setWsState(s));
    return () => { offMsg(); offState(); };
  }, [currentProject, sessionId, navigate, t,
     setCurrentMessages, appendMessage, setCurrentSessionId, setSessions,
     loadHistory]);

  useEffect(() => {
    if (!currentProject) return;
    // Seed only: a session a terminal event already closed stays closed.
    api.get(`/projects/${currentProject.id}/loop`)
      .then((r) => setLoopState((prev) => mergeLoopState(
        prev, r.data, null, endedSessionsRef.current)))
      .catch(() => setLoopState(null));
  }, [currentProject]);

  // Poll for pending plan / ask every 2s when a project is selected.
  // Cheaper than wiring a dedicated WS topic for these — the loop
  // is short-lived and the calls are tiny.
  useEffect(() => {
    if (!currentProject) {
      setPlanState(null);
      setAskState(null);
      return;
    }
    const tick = () => {
      api.get<{ pending: boolean; text: string; decision: string | null;
                round: number }>(`/projects/${currentProject.id}/plan`)
        .then((r) => setPlanState((prev) => keepIfSame(prev, r.data || null)))
        .catch(() => {});
      api.get<{ pending: boolean; question: string; context: string;
                round: number }>(`/projects/${currentProject.id}/ask`)
        .then((r) => setAskState((prev) => keepIfSame(prev, r.data || null)))
        .catch(() => {});
    };
    tick();
    const id = window.setInterval(tick, 2000);
    return () => window.clearInterval(id);
  }, [currentProject]);

  // R42 — idle watchdog. `liveStatus` is purely event-driven: when the
  // server stops emitting (hung provider, cancelled handler, lost socket),
  // nothing ever clears the row and "正在思考…" sits there forever. Any
  // inbound activity re-stamps liveActivityAt (see the WS handler); after a
  // long silence we retire the row, cancel the turn server-side and leave a
  // note in the thread so it never looks like a successful answer.
  useEffect(() => {
    const id = window.setInterval(() => {
      const st = useChatStore.getState();
      const now = Date.now();
      const silentFor = now - (st.liveActivityAt || 0);
      const stallMs = liveStallMs();
      const stalled = isLiveStatusStalled(st.liveStatus, st.liveActivityAt, now);
      // A composer held by `busy` with **no** status row is the case this
      // watchdog used to walk straight past: `liveStatus` is null, so the
      // stall test is false and nothing else ever releases `busy`. That is
      // precisely the state left behind when the terminal `chat.task.*` frame
      // is missed (socket reconnecting while the task ended, or a window
      // opened after it finished): the input box stays disabled with a
      // spinner while the server has been idle for minutes -- "又卡住了".
      // Same silence budget as a stale row, because both mean "nothing has
      // spoken for this long, so ask the server instead of guessing".
      const orphanBusy = busyRef.current && !st.liveStatus
        && silentFor >= stallMs;
      if (!stalled && !orphanBusy) {
        return;
      }
      // P1: the server owns stall detection for durable tasks. A client wall
      // clock must NOT cancel a healthy long job — that was the original bug.
      // Retire only the local status row, then re-read the authoritative task
      // state; this also repairs a turn whose terminal frame was lost while
      // the socket was reconnecting.
      const pid = st.currentProject?.id;
      if (st.activeTaskId && pid) {
        api.get(`/projects/${pid}/chat/tasks/${st.activeTaskId}`)
          .then(({ data }) => {
            const status = data?.task?.status as ChatTaskStatus | undefined;
            const stillLive = status === 'running' || status === 'queued';
            const fresh = useChatStore.getState();
            if (status && !stillLive) {
              // The server is the authority and it says the task is over. Drop
              // the binding as well as the lock, or the progress view would
              // outlive the task it describes.
              fresh.setTaskStatus(status);
              fresh.setLiveStatus(null);
              fresh.clearActiveTask();
              setBusy(false);
              return;
            }
            // Still running server-side: what went missing was the frames, not
            // the task. Keep the lock and restart the silence clock so this
            // check runs once per budget instead of once per tick.
            fresh.noteLiveActivity();
            setBusy(true);
          })
          .catch(() => {
            // A dead backend must not silently unlock the composer (the turn
            // may still be running), but it must not be polled every tick
            // either.
            useChatStore.getState().noteLiveActivity();
          });
        return;
      }
      cancelOrphanTurn(suppressWsStatusUntilRef);
      abortRef.current?.abort();
      abortRef.current = null;
      setBusy(false);
      st.appendMessage({
        id: `stalled-${Date.now()}`,
        sender: 'user',
        receiver: 'agent',
        topic: 'user.stop',
        content: tRef.current('chat.page.stoppedNote'),
        msg_type: 'text',
        timestamp: Date.now() / 1000,
        metadata: { source: 'live_status_watchdog' },
      });
    }, LIVE_WATCHDOG_TICK_MS);
    return () => window.clearInterval(id);
  }, []);

  useEffect(() => {
    if (!currentProject) return;
    const pid = currentProject.id;
    const key = `${pid}:${sessionId || ''}`;
    if (lastLoadedRef.current === key) return;
    // R38.6.5: load with OR without a session. Without one the panel
    // shows the project's whole chat history instead of an empty
    // thread (the old code just reset the guard and left it blank).
    loadHistory(pid, sessionId || null);
  }, [currentProject, sessionId, loadHistory]);

  // P1: restore the task that was active before a refresh / backend restart.
  // Its row lives in SQLite; only the in-process asyncio.Task is gone. The
  // backend parks such rows as `paused`, so the pill can offer "continue"
  // with the completed steps already in the checkpoint.
  useEffect(() => {
    if (!currentProject) return;
    let alive = true;
    api.get(`/projects/${currentProject.id}/chat/tasks?active_only=true&limit=5`)
      .then(({ data }) => {
        if (!alive) return;
        const t = (data?.tasks || [])[0] as ChatTask | undefined;
        if (!t?.id) return;
        const st = useChatStore.getState();
        st.setActiveTask(t.id, t.status, {
          steps: t.steps, last_tool: t.last_tool, reason: t.reason,
        });
        if (t.status === 'running' || t.status === 'queued') setBusy(true);
      })
      .catch(() => {});
    return () => { alive = false; };
  }, [currentProject?.id]);

  // P1 follow-up — source of the task pill above the composer.
  //
  // Event-driven first: every `chat.task.*` frame refreshes it, so the count
  // moves the instant a task starts, pauses or dies. The slow poll exists only
  // to repair a frame lost to a reconnect, and it does not tick at all while
  // nothing is running — an idle tab stays silent.
  const refreshBgTasks = useCallback(async () => {
    try {
      const { data } = await api.get<{ tasks: ChatTask[] }>(
        '/chat/tasks?limit=20');
      // The endpoint spans ALL projects, but this pill sits inside one
      // conversation: showing a foreign chat's task here is a state leak
      // (the user cannot act on it without jumping projects). Scope it to the
      // open project. A task in another project remains reachable by opening
      // that project — nothing is lost, just no longer cross-displayed.
      // failed is included: a task that died mid-run is work the user has to
      // be able to reach ("continue"). It is bounded server-side (recent rows
      // only), so the list cannot grow without limit.
      const pid = useChatStore.getState().currentProject?.id || '';
      const rows = (data?.tasks || []).filter(
        (x) => (!pid || x.project_id === pid)
          && (x.status === 'queued' || x.status === 'running'
            || x.status === 'paused' || x.status === 'failed'));
      setBgTasks(rows);
    } catch {
      // An indicator may never turn into an error dialog: a failed poll just
      // leaves the last known count on screen until the next event.
    }
  }, []);
  const refreshBgTasksRef = useRef<() => void>(() => {});
  useEffect(() => {
    refreshBgTasksRef.current = () => { void refreshBgTasks(); };
  }, [refreshBgTasks]);

  useEffect(() => { void refreshBgTasks(); }, [refreshBgTasks]);
  // Poll only while something can still change by itself: a live task, or a
  // paused one whose recovery timer is still due. Polling on "the list is not
  // empty" would keep hitting the API forever for a single failed row, which
  // is now a permanent (if recent) entry rather than a transient one.
  const bgNeedsPolling = bgTasks.some((x) =>
    x.status === 'queued' || x.status === 'running' || x.auto_resume_pending);
  useEffect(() => {
    if (!bgNeedsPolling) return;
    const id = window.setInterval(() => { void refreshBgTasks(); }, 6000);
    return () => window.clearInterval(id);
  }, [bgNeedsPolling, refreshBgTasks]);

  // "Remove" in the pill means STOP, not hide: a task you cannot see but that
  // keeps spending tokens is the worst of both worlds. A failed cancel keeps
  // the row (and the count) honest instead of pretending it is gone.
  const cancelBackgroundTask = useCallback(async (task: ChatTask) => {
    try {
      await api.post(
        `/projects/${task.project_id}/chat/tasks/${task.id}/cancel`);
    } catch (e: any) {
      msgApi.error(e?.response?.data?.detail || t('chat.page.taskCancelFailed'));
      return;
    }
    setBgTasks((prev) => prev.filter((x) => x.id !== task.id));
    const st = useChatStore.getState();
    if (st.activeTaskId === task.id) {
      st.setTaskStatus('cancelled');
      setBusy(false);
    }
  }, [t]);

  // "Continue" in the pill. It is the only resume entry point left, so it has
  // to work for a task of *another* project too — the task id and project id
  // both come from the row, never from whatever session is on screen.
  const resumeBackgroundTask = useCallback(async (task: ChatTask) => {
    try {
      const r = await api.post<{ task?: ChatTask; resumed?: boolean }>(
        `/projects/${task.project_id}/chat/tasks/${task.id}/resume`);
      const next = r.data?.task;
      const st = useChatStore.getState();
      st.setActiveTask(next?.id || task.id, next?.status || 'queued');
      setBusy(true);
      void refreshBgTasks();
    } catch (e: any) {
      msgApi.error(e?.response?.data?.detail || t('chat.page.taskResumeFailed'));
    }
  }, [t, refreshBgTasks]);

  // R38.6.4 / R40: keep the session list fresh (the sidebar and the
  // background strip read it) but do **not** auto-open the newest one.
  //
  // Every loop run creates a session, so "open the most recent session"
  // made the agent's own transcript the landing page: open the app and
  // you are reading the task's reply thread, not your project thread.
  // That is the same complaint as the loop stealing the view mid-read —
  // just on a page load instead of on an event. Nothing here navigates;
  // a session opens only when the user picks it (sidebar, or the strip's
  // "查看" link).
  useEffect(() => {
    if (!currentProject || sessionId) return;
    const projectId = currentProject.id;
    api.get<{ sessions: LoopSession[] }>(`/projects/${projectId}/sessions`)
      .then((r) => setSessions((r.data && r.data.sessions) || []))
      .catch(() => { /* offline / first paint — sidebar will retry */ });
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [currentProject?.id, sessionId]);

  // ----- Actions -----
  //
  // R38.6: the manual ``runAsTask`` toggle is gone. The composer
  // (ChatComposer) auto-classifies intent via utils/intent.ts and
  // we route accordingly:
  //   - intent='task'  → POST /start (full Coder ↔ Reviewer loop)
  //   - intent='chat'  → POST /chat  (single-turn reply)
  //   - askState.pending always wins (answer the reviewer's question).
  // -------------------------------------------------------------------------
  // Voice mode: speak new replies.
  //
  // The thread is watched rather than a single call site, because a reply
  // arrives one of two ways — streamed over the WebSocket, or appended from the
  // REST response — and both end up as messages here. A streamed reply is only
  // finished once it stops changing, so we wait for the text to sit still
  // before reading it: otherwise the first token gets read out and the rest
  // arrives over the top of it.
  // -------------------------------------------------------------------------
  const voiceMode = useSettingsStore((s) => s.voice.voiceMode);
  const voice = useSettingsStore((s) => s.voice);
  const spokenRef = useRef<string>('');
  useEffect(() => {
    if (!voiceMode) return;
    const last = currentMessages[currentMessages.length - 1];
    if (!last) return;
    if ((last.sender || '').toLowerCase() === 'user') return;
    const content = typeof last.content === 'string' ? last.content.trim() : '';
    if (!content || content === spokenRef.current) return;
    const timer = window.setTimeout(() => {
      spokenRef.current = content;
      void speak(content, {
        voice: voice.ttsVoice, rate: voice.rate, pitch: voice.pitch,
        volume: voice.volume, engine: voice.engine,
      });
    }, 900);
    return () => window.clearTimeout(timer);
  }, [currentMessages, voiceMode, voice.ttsVoice, voice.rate, voice.pitch,
      voice.volume, voice.engine]);

  const handleSubmit = async (text: string, attachments: ChatAttachment[] = []) => {
    if (!currentProject) {
      msgApi.warning(t('chat.page.pickProjectFirst'));
      return;
    }
    setBusy(true);
    // A fresh abort handle per turn; the stop button uses it to cancel the
    // in-flight POST instead of waiting out the model's timeout ladder.
    const controller = new AbortController();
    abortRef.current = controller;
    // A new turn also lifts the post-stop WS suppression (see handleStop).
    suppressWsStatusUntilRef.current = 0;
    // R38.8: the status row lights up the moment the user sends, so a slow
    // first token doesn't look like nothing happened. The WebSocket events
    // (and, for a chat turn, `agent.chat`) clear it again.
    useChatStore.getState().setLiveStatus({ kind: 'thinking' });
    try {
      // Optimistic: render the user's bubble immediately. R38.7: the id is
      // kept so the server-echoed message (text + [附件] block) can replace
      // the optimistic content once the request lands.
      const bubbleId = `user-${Date.now()}`;
      const relPaths = attachments.map((a) => a.rel_path);
      appendMessage({
        id: bubbleId,
        sender: 'user',
        receiver: askState?.pending ? 'reviewer' : 'agent',
        topic: askState?.pending ? 'ask.answer' : 'user.input',
        content: text || relPaths.map((x) => x.split('/').pop()).join(', '),
        msg_type: 'text',
        timestamp: Date.now() / 1000,
        metadata: relPaths.length ? { attachments: relPaths } : {},
      });
      // A slash command the backend will run goes to its own endpoint first: it
      // answers with a reply and says whether the message should still go on to
      // the agent ("/compact" has nothing for the agent to do, "/goal set …"
      // consumes the argument). Only exact command names are intercepted, so a
      // path like /etc/hosts is still an ordinary message.
      const slash = askState?.pending
        ? null
        : knownSlashCommand(text, slashCommands);
      if (slash) {
        const sr = await api.post<{ reply: string; continue_chat?: boolean }>(
          `/borrowed/${currentProject.id}/slash`, { text });
        const slashReply = (sr.data?.reply || '').trim();
        if (slashReply) {
          appendMessage({
            id: `slash-${Date.now()}`,
            sender: 'agent',
            receiver: 'user',
            topic: 'agent.chat',
            content: slashReply,
            msg_type: 'text',
            timestamp: Date.now() / 1000,
            metadata: { source: `slash_command:${slash.name}` },
          });
        }
        if (sr.data?.continue_chat === false) return;
      }
      if (askState?.pending) {
        await api.post(`/projects/${currentProject.id}/ask/answer`,
                       { answer: text });
        setAskState(null);
      } else if (classifyIntent(text) === 'task') {
        const rs = await api.post<{ message?: string }>(
          `/projects/${currentProject.id}/start`,
          { requirement: text, attachments: relPaths },
          { signal: controller.signal });
        // The server folds the attachments into the requirement; echo that
        // back into the bubble so the thread matches the persisted message.
        if (rs.data?.message && rs.data.message !== text) {
          updateMessage(bubbleId, { content: rs.data.message });
        }
      } else {
        // P1: create a durable task instead of awaiting the whole turn.
        // The HTTP call now only CREATES the task and returns immediately,
        // so no socket timeout can cut a long job in half. Progress and the
        // terminal reply arrive over the existing WebSocket channel; the
        // server retires a task only when it stops making *real* progress,
        // never because a wall clock ran out.
        const r = await api.post<{
          task?: ChatTask; accepted?: boolean; reply?: string;
          message?: string; artifacts?: unknown; outcome?: string;
        }>(
          `/projects/${currentProject.id}/chat/tasks`,
          {
            message: text,
            attachments: relPaths,
            // Read the flag straight from the store: it can be toggled from
            // the settings drawer while this submit is already in flight.
            voice_mode: useSettingsStore.getState().voice.voiceMode,
          },
          { signal: controller.signal, timeout: TASK_POST_TIMEOUT_MS });
        const task = r.data?.task;
        if (task?.id) {
          useChatStore.getState().setActiveTask(task.id, task.status || 'queued');
        } else {
          // Compatibility: a backend built before the task lane answers in
          // the old {reply} shape. Keep that reply visible instead of doing
          // nothing, so a mixed-version deployment degrades gracefully.
          const legacy = (r.data?.reply || '').trim();
          if (legacy) {
            appendMessage({
              id: `chat-reply-${Date.now()}`,
              sender: 'coder',
              receiver: 'user',
              topic: 'agent.chat_reply',
              content: legacy,
              msg_type: 'text',
              timestamp: Date.now() / 1000,
              metadata: {
                mode: 'chat',
                artifacts: normalizeArtifacts(r.data?.artifacts),
                // Already in the POST response — pin it so the review card
                // never packages a spent / empty turn as a delivery.
                outcome: r.data?.outcome,
              },
            });
          }
          useChatStore.getState().setLiveStatus(null);
        }
      }
    } catch (e: any) {
      // A stop the user asked for is not an error: the stop handler has
      // already unlocked the composer and put a note in the thread, so this
      // catch must stay quiet instead of popping "submit failed" on top.
      if (axios.isCancel(e) || e?.code === 'ERR_CANCELED'
          || e?.name === 'CanceledError' || e?.name === 'AbortError') {
        return;
      }
      // R42: a failed turn (a client timeout above all) produces no terminal
      // WS event either — uvicorn keeps the handler alive after the socket
      // goes away, and its late `tool.result` used to re-light "thinking"
      // with nothing left to clear it. Cancel the server-side turn, mute its
      // orphan events, and retire the status row here.
      // A failed CREATE has no server-side task to wait for: release the
      // composer immediately and forget the half-bound task id.
      const failedSt = useChatStore.getState();
      if (failedSt.activeTaskId) {
        failedSt.clearActiveTask();
        setBusy(false);
      }
      cancelOrphanTurn(suppressWsStatusUntilRef);
      // Show the REAL error from the server, not a generic
      // "Failed to submit" — the previous fallback hid useful
      // diagnostics (e.g. "Invalid API key" → user thought the
      // UI was broken, when it was actually a settings issue).
      console.error('[ChatComposer] submit failed:', e);
      const status = e?.response?.status;
      const detail = e?.response?.data?.detail;
      let msg: string;
      if (typeof detail === 'string' && detail.trim()) {
        msg = detail;
      } else if (Array.isArray(detail) && detail.length) {
        // FastAPI 422 validation errors come back as a list of
        // {loc, msg, type} objects. Pick the first msg.
        const first = detail[0];
        msg = (first?.msg && typeof first.msg === 'string')
              ? first.msg
              : JSON.stringify(detail);
      } else if (typeof detail === 'object' && detail !== null) {
        msg = JSON.stringify(detail);
      } else if (typeof e?.message === 'string' && e.message) {
        msg = e.message;
      } else {
        msg = t('chat.page.submitFailed');
      }
      if (status) {
        msg = `[${status}] ${msg}`;
      }
      // R38.6.4: actionable hint when the error looks like a
      // settings / Coder-not-ready issue. The user is more likely
      // to fix it when we point them at the next step.
      //
      // 404 needs a different hint — "Project not found" means the
      // tab's project_id is stale (e.g. backend was restarted and
      // the orchestrator's in-memory map hasn't caught up). Tell
      // the user to pick a project from the sidebar instead of
      // steering them at Settings (which wouldn't help).
      const isProjectMissing = /project not found/i.test(msg);
      const isNoCoder = /no coder/i.test(msg);
      if (isProjectMissing) {
        msg += t('chat.page.hintProjectMissing');
      } else if (isNoCoder) {
        // Don't blanket-suggest Settings — the backend's 503
        // detail now includes the real attach_errors (mcp/worktree/
        // provider init). The user needs to see those to fix it.
        // Only fall back to "open Settings" if no specific error
        // came through.
        if (!/attach errors?[: ]/i.test(msg)
            && !/mcp[: ]/i.test(msg)
            && !/worktree[: ]/i.test(msg)
            && !/provider[: ]/i.test(msg)) {
          msg += t('chat.page.hintOpenSettings');
        }
      } else if (status === 503
          || /api[_ ]?key|provider|model|not configured|unauthorized|401/i.test(msg)) {
        msg += t('chat.page.hintOpenSettings');
      }
      msgApi.error(msg);
    } finally {
      abortRef.current = null;
      // P1: the task keeps running after this short CREATE call returns. Its
      // terminal `chat.task.*` event (or an explicit stop) unlocks the
      // composer; clearing busy here would let the user send a second turn
      // on top of the first one.
      if (!useChatStore.getState().activeTaskId) setBusy(false);
    }
  };
  // The stop button's handler: cancel the in-flight POST and, if the turn
  // had already reached the background loop, stop that too (the endpoint is
  // idempotent — with no loop running it simply reports nothing to stop).
  const handleStop = () => {
    abortRef.current?.abort();
    abortRef.current = null;
    setBusy(false);
    suppressWsStatusUntilRef.current = Date.now() + 120_000;
    useChatStore.getState().setLiveStatus(null);
    appendMessage({
      id: `stopped-${Date.now()}`,
      sender: 'user',
      receiver: 'agent',
      topic: 'user.stop',
      content: t('chat.page.stoppedNote'),
      msg_type: 'text',
      timestamp: Date.now() / 1000,
      metadata: { source: 'user_stop' },
    });
    // P1: for a durable task, "stop" means PAUSE WITH A CHECKPOINT — the
    // server records what was completed so "continue" can pick it up. Only
    // the legacy synchronous lane needs /chat/abort. /stop still ends a
    // background loop if one happens to be running (idempotent, harmless).
    if (currentProject) {
      const pid = currentProject.id;
      const st = useChatStore.getState();
      if (st.activeTaskId) {
        api.post(`/projects/${pid}/chat/tasks/${st.activeTaskId}/pause`)
          .catch(() => {});
        st.setTaskStatus('paused');
      } else {
        api.post(`/projects/${pid}/chat/abort`).catch(() => {});
      }
      api.post(`/projects/${pid}/stop`).catch(() => {});
    }
  };

  // The loop is a background implementation detail. No running tag, no
  // round/score tag, no loop refresh button in this header: those were the
  // "上方显示" residue the user kept seeing. The title always names the
  // session the user opened, not the one a loop created for itself.
  const hasSession = !!sessionId || !!loopState?.running;
  const showComposer = !!currentProject;  // we always allow typing

  // How far the column above the composer slides up while the task panel is
  // open. Zero when the panel is closed — and also when there are no tasks,
  // because the pill (and with it the panel) is gone from the tree, so the
  // stale height it last reported must not keep the column lifted.
  const pillLift = columnLiftFor(
    bgTasks.length, pillPanel.open, pillPanel.height);

  return (
    <div style={{ display: 'flex', flexDirection: 'column',
                  height: '100%', minHeight: 0 }}>
      {/* Topbar */}
      <div style={{
        display: 'flex', alignItems: 'center', gap: 12,
        padding: '8px 16px',
        borderBottom: `1px solid ${tokens.border}`,
        // A thin glass strip, not a solid band: the page's own background is
        // the backdrop gradient now, and this bar sits over it.
        background: tokens.bgElevated,
        backdropFilter: 'blur(18px) saturate(160%)',
      }}>
        <div style={{
          fontWeight: 600, fontSize: 14, color: tokens.labelPrimary,
          minWidth: 0, overflow: 'hidden', textOverflow: 'ellipsis',
          whiteSpace: 'nowrap', flex: 1,
        }}>
          {sessionId
            ? t('chat.page.sessionTitle', { id: sessionId.slice(0, 8) })
            : (currentProject
                ? t('chat.page.chatWithProject', { name: currentProject.name })
                : t('chat.page.noProject'))}
        </div>
        <Tooltip title={wsState === 'open'
          ? t('chat.page.wsConnected')
          : t('chat.page.wsState', { state: wsState })}>
          <span style={{
            display: 'inline-block', width: 8, height: 8, borderRadius: '50%',
            background: wsState === 'open' ? tokens.success
                     : wsState === 'connecting' ? tokens.warning : tokens.danger,
          }} />
        </Tooltip>
        {hasSession && currentProject && sessionId && (
          <Tooltip title={t('chat.page.traceTooltip')}>
            <Button
              icon={<BranchesOutlined />}
              onClick={() => navigate(`/trace/${currentProject.id}/${sessionId}`)}
              size="small"
            >
              {t('chat.page.trace')}
            </Button>
          </Tooltip>
        )}
      </div>

      {/* Body — everything above the composer, in one layer that can lift.
          `overflow: hidden` clips that layer at the topbar's bottom edge, so a
          lift never paints over the header; the composer stays OUTSIDE this
          box so its dropdowns are not clipped by it. */}
      <div style={{
        flex: 1, minHeight: 0, overflow: 'hidden',
        display: 'flex', flexDirection: 'column',
      }}>
        <div style={{
          flex: 1, minHeight: 0,
          display: 'flex', flexDirection: 'column',
          // The lift is the panel's measured height plus its gap, so the
          // panel's bottom edge lands where the pill's bottom edge used to be
          // and the composer never moves. `none` (not `translateY(0)`) while
          // closed: a transform — even a zero one — makes this box a
          // containing block for any fixed-position descendant, and there is
          // no reason to pay that for a column that is not moving.
          transform: pillLift ? `translateY(${-pillLift}px)` : 'none',
          transition: 'transform 190ms cubic-bezier(0.22, 0.9, 0.24, 1)',
          // Promote only while it is actually moving: a permanent compositor
          // layer on a long transcript costs memory for the other 99% of the
          // time this column sits still.
          willChange: pillLift ? 'transform' : undefined,
        }}>
          {/* Thread — the slot owns the height (flex:1 minus topbar and
              composer); ChatThread fills it. It used to hard-code
              calc(100vh - 52px) here, which made the thread taller than its
              slot, so the slot's overflow:hidden clipped the tail of long
              replies where no scroll could reach them. */}
          <div style={{ flex: 1, minHeight: 0, overflow: 'hidden' }}>
            <ChatThread
              messages={currentMessages}
              emptyHint={
                !currentProject
                  ? t('chat.page.emptyNoProject')
                  : t('chat.page.emptyIdle')
              }
            />
          </div>

          {/* Plan / Ask banner — shows when the loop is waiting on the user */}
          {planState?.pending && (
            <PlanBanner
              text={planState.text}
              round={planState.round}
              onApprove={async () => {
                if (!currentProject) return;
                try {
                  await api.post(`/projects/${currentProject.id}/plan/approve`);
                  setPlanState(null);
                } catch (e: any) {
                  msgApi.error(e?.response?.data?.detail || t('chat.page.approveFailed'));
                }
              }}
              onReject={async () => {
                if (!currentProject) return;
                try {
                  await api.post(`/projects/${currentProject.id}/plan/reject`);
                  setPlanState(null);
                } catch (e: any) {
                  msgApi.error(e?.response?.data?.detail || t('chat.page.rejectFailed'));
                }
              }}
            />
          )}
          {askState?.pending && (
            <AskBanner
              question={askState.question}
              context={askState.context}
              round={askState.round}
              onAnswered={() => setAskState(null)}
            />
          )}

          {/* R41: no background strip here. It used to sit above the composer
              ("运行中，页面会自动刷新… 当前轮次 1 · 最终评分: 100") and it competed
              for the thread's own space — the loop is meant to run hidden. The
              run is listed in the sidebar (one row per session, refreshed on every
              loop event) and the 循环 page is its own tab, so nothing about it
              needs to be pinned to the chat page. */}

          {/* No status strip above the composer. It used to spell out "已完成 18 步
              最近：file_read" on a full-width band, which cost the thread a row of
              height for information the task pill already carries on demand.
              Progress, stop and continue all live in that pill now. */}

          {/* Background tasks — outside the composer, aligned to its left edge.
              Deliberately a real row in the column, not a floating overlay: an
              absolutely-positioned chip would sit on top of the last reply, and
              "I cannot read the answer because a badge is over it" is a worse
              trade than one 28px row of height that only exists while something
              is actually running. Its panel opens downward, and this row rides
              the lift above so the panel gets real space instead of overlap. */}
          {bgTasks.length > 0 && (
            <div style={{ padding: '0 16px' }}>
              <div style={{
                maxWidth: 768, margin: '0 auto',
                display: 'flex', justifyContent: 'flex-start',
                alignItems: 'center', paddingBottom: 6,
              }}>
                <BackgroundTasksPill
                  tasks={bgTasks}
                  onCancel={cancelBackgroundTask}
                  onResume={resumeBackgroundTask}
                  onOpenChange={onPillOpenChange}
                />
              </div>
            </div>
          )}
        </div>
      </div>

      {/* Composer — outside the lifting layer on purpose: it does not move when
          the task panel opens, and its own popups are not clipped by the
          body's overflow. */}
      <ChatComposer
        onSubmit={handleSubmit}
        onStop={handleStop}
        busy={busy}
        disabled={!showComposer}
        disabledHint={t('chat.page.disabledHint')}
        slashCommands={slashCommands}
      />
    </div>
  );
};

export default Chat;

// ---------------------------------------------------------------------------
// PlanBanner — shown when the Coder has produced a draft plan and the
// loop is blocked on user approval.
// ---------------------------------------------------------------------------

const PlanBanner: React.FC<{
  text: string;
  round: number;
  onApprove: () => Promise<void> | void;
  onReject: () => Promise<void> | void;
}> = ({ text, round, onApprove, onReject }) => {
  const tokens = useThemeTokens();
  const t = useT();
  const [busy, setBusy] = useState(false);
  const wrap = async (fn: () => Promise<void> | void) => {
    setBusy(true);
    try { await fn(); } finally { setBusy(false); }
  };
  return (
    <div style={{
      margin: '0 16px 8px', maxWidth: 768, marginInlineStart: 'auto', marginInlineEnd: 'auto',
      background: tokens.bgLay1, border: `1px solid ${tokens.borderStrong}`,
      borderInlineStart: `4px solid ${tokens.coderAccent}`,
      borderRadius: 12, padding: 14,
    }}>
      <div style={{
        display: 'flex', alignItems: 'center', gap: 8,
        marginBottom: 8,
      }}>
        <span style={{ fontWeight: 600, fontSize: 13,
                       color: tokens.labelPrimary }}>
          {t('chat.page.planReady', { round })}
        </span>
      </div>
      <pre style={{
        margin: 0, fontSize: 12, lineHeight: 1.5,
        color: tokens.labelSecondary, maxHeight: 160, overflow: 'auto',
        whiteSpace: 'pre-wrap', wordBreak: 'break-word',
        fontFamily: 'inherit',
      }}>
        {text}
      </pre>
      <div style={{ display: 'flex', gap: 8, marginTop: 10, justifyContent: 'flex-end' }}>
        <Button size="small" onClick={() => wrap(onReject)} loading={busy}>
          {t('chat.page.rejectAndStop')}
        </Button>
        <Button size="small" type="primary"
                style={{ background: tokens.coderAccent, border: 'none' }}
                onClick={() => wrap(onApprove)} loading={busy}>
          {t('chat.page.approveAndContinue')}
        </Button>
      </div>
    </div>
  );
};

// ---------------------------------------------------------------------------
// AskBanner — shown when the Reviewer has asked a clarifying question
// and the loop is blocked on the user's answer.
// ---------------------------------------------------------------------------

const AskBanner: React.FC<{
  question: string;
  context: string;
  round: number;
  onAnswered: () => void;
}> = ({ question, context, round, onAnswered }) => {
  const tokens = useThemeTokens();
  const t = useT();
  const [text, setText] = useState('');
  const [busy, setBusy] = useState(false);
  const submit = async () => {
    if (!text.trim()) return;
    // We need the currentProject id here; pull it from the chat store
    // so this component stays self-contained.
    const pid = useChatStore.getState().currentProject?.id;
    if (!pid) return;
    setBusy(true);
    try {
      await api.post(`/projects/${pid}/ask/answer`, { answer: text });
      onAnswered();
    } catch (e: any) {
      // surface error inline; the parent page also has its own
      // antMessage handler.
    } finally {
      setBusy(false);
    }
  };
  return (
    <div style={{
      margin: '0 16px 8px', maxWidth: 768, marginInlineStart: 'auto', marginInlineEnd: 'auto',
      background: tokens.bgLay1, border: `1px solid ${tokens.borderStrong}`,
      borderInlineStart: `4px solid ${tokens.reviewerAccent}`,
      borderRadius: 12, padding: 14,
    }}>
      <div style={{
        fontWeight: 600, fontSize: 13, color: tokens.labelPrimary,
        marginBottom: 6,
      }}>
        {t('chat.page.askHeader', { round })}
      </div>
      <div style={{ fontSize: 13, color: tokens.labelSecondary,
                    lineHeight: 1.5, marginBottom: 8 }}>
        {question}
      </div>
      {context && (
        <details style={{ marginBottom: 8, color: tokens.labelTertiary,
                          fontSize: 12 }}>
          <summary style={{ cursor: 'pointer' }}>{t('chat.page.showContext')}</summary>
          <pre style={{ whiteSpace: 'pre-wrap', marginTop: 6,
                        fontFamily: 'inherit' }}>
            {context}
          </pre>
        </details>
      )}
      <div style={{ display: 'flex', gap: 8 }}>
        <input
          value={text}
          onChange={(e) => setText(e.target.value)}
          onKeyDown={(e) => { if (e.key === 'Enter') submit(); }}
          placeholder={t('chat.page.answerPlaceholder')}
          style={{
            flex: 1, padding: '6px 10px', borderRadius: 8,
            border: `1px solid ${tokens.border}`,
            background: tokens.bgLay2, color: tokens.labelPrimary,
            fontSize: 13, outline: 'none',
          }}
          autoFocus
        />
        <Button type="primary" onClick={submit} loading={busy}
                disabled={!text.trim()}>{t('chat.page.answer')}</Button>
      </div>
    </div>
  );
};

