import axios from 'axios';
import { parseWsFrame } from '../lib/wsFrame';

const api = axios.create({
  baseURL: '/api',
  timeout: 120000,
});

export default api;

// ---- P1: durable chat tasks -----------------------------------------------
// Types only here — the Chat page deliberately keeps using `api.get/post`
// directly (as every other call site does), so the existing WS/HTTP mocks
// keep working and no new transport code is introduced.
export type ChatTaskStatus =
  | '' | 'queued' | 'running' | 'paused' | 'resumed'
  | 'succeeded' | 'failed' | 'cancelled';

/**
 * One in-flight model call, as the backend sees it.
 *
 * `phase_s` is how long it has been in its current phase — the number that
 * separates "slow answer" from "silent provider". `chunks`/`chars` keep moving
 * while a stream is healthy even if the phase has not changed.
 */
export interface LiveCallInfo {
  provider: string;
  model: string;
  lane: string;
  kind: string;
  /** connecting | waiting_first_token | streaming | complete */
  phase: string;
  elapsed_s: number;
  phase_s: number;
  silent_s: number;
  chunks: number;
  chars: number;
}

export interface ChatTask {
  id: string;
  project_id: string;
  status: ChatTaskStatus;
  message: string;
  reply: string;
  error: string;
  steps: number;
  last_tool: string;
  reason: string;
  /** Why it stopped, finer than `reason`: "timeout" = the model went silent. */
  failure_kind?: string;
  /** retry = a later attempt may work; manual = the user must fix something. */
  failure_action?: string;
  /** Cumulative LLM spend for this task chain. Accounting only, never a cap. */
  usage?: { cost_usd: number; tokens: number; calls: number };
  /** The in-flight call reconstructed from the journal after a hard kill. */
  interrupted_call?: {
    task_id: string; provider: string; model: string; phase: string;
    wall_ts: number; elapsed_s: number; source: string;
  } | null;
  elapsed_s: number;
  parent_task_id: string;
  created_at: number;
  updated_at: number;
  resumable: boolean;
  /** A recovery timer (restart or network retry) will pick this up by itself. */
  auto_resume_pending?: boolean;
  /** Only present on the cross-project list (the composer pill). */
  project_name?: string;
  /**
   * The model call this task is waiting on (running), or was waiting on when
   * it was paused. This is the difference between "step 31" and "step 31,
   * waiting 6m for the first token".
   */
  live?: LiveCallInfo | null;
}

// WebSocket connection
// Kept as `any` on purpose: Chat.tsx (owned by the main reviewer) reads many
// untyped fields off the frame; tightening this public signature would break
// it. Frames are still shape-checked in ws.onmessage before broadcast.
type WsListener = (data: any) => void;
let ws: WebSocket | null = null;
let wsListeners: WsListener[] = [];
let wsStateListeners: ((state: 'connecting' | 'open' | 'closed') => void)[] = [];
let wsRetryCount = 0;
const WS_MAX_RETRIES = 20;
const WS_BASE_DELAY = 3000;

function setState(s: 'connecting' | 'open' | 'closed') {
  wsStateListeners.forEach((l) => l(s));
}

export function connectWebSocket(): WebSocket {
  if (ws && (ws.readyState === WebSocket.OPEN || ws.readyState === WebSocket.CONNECTING)) {
    return ws;
  }

  const protocol = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
  ws = new WebSocket(`${protocol}//${window.location.host}/ws/collaboration`);
  setState('connecting');

  ws.onopen = () => { wsRetryCount = 0; setState('open'); };

  ws.onmessage = (event) => {
    const result = parseWsFrame(event.data);
    if (!result.ok) {
      // Drop malformed / hostile frames instead of broadcasting raw `any`
      // into every listener (and from there into the chat store).
      console.debug('[kairos][ws] dropped frame:', result.reason);
      return;
    }
    wsListeners.forEach((listener) => listener(result.frame));
  };

  ws.onclose = () => {
    setState('closed');
    if (wsRetryCount < WS_MAX_RETRIES) {
      const delay = Math.min(WS_BASE_DELAY * Math.pow(1.5, wsRetryCount), 30000);
      wsRetryCount++;
      setTimeout(connectWebSocket, delay);
    }
  };

  return ws;
}

export function onWebSocketMessage(listener: WsListener) {
  wsListeners.push(listener);
  return () => {
    wsListeners = wsListeners.filter((l) => l !== listener);
  };
}

export function onWebSocketState(listener: (s: 'connecting' | 'open' | 'closed') => void) {
  wsStateListeners.push(listener);
  return () => {
    wsStateListeners = wsStateListeners.filter((l) => l !== listener);
  };
}

export const revertFile = (projectId: string, sha: string, path: string) =>
  api.post(`/projects/${projectId}/checkpoint/revert_file`, { sha, path });

// ---------------------------------------------------------------------------
// Voice mode
//
// The synthesis engine lives on the server (Microsoft Edge's neural voices, no
// key needed). The browser's own voices are the fallback, so a reply is still
// spoken when the server has no engine or no network.
// ---------------------------------------------------------------------------

export interface VoiceOption {
  name: string;
  locale: string;
  gender: string;
  friendly: string;
}

export interface VoiceList {
  engine: 'edge' | 'mock';
  source: 'live' | 'bundled';
  count: number;
  voices: VoiceOption[];
}

export interface VoiceStatus {
  engine: 'edge' | 'mock';
  available: boolean;
  online: boolean;
  voice_count: number;
  voices_source: string;
  detail: string;
}

export interface SpeakOptions {
  voice?: string;
  /** Percent. 0 is the engine's own default. */
  rate?: number;
  /** Hertz. 0 is the engine's own default. */
  pitch?: number;
  volume?: number;
  max_chars?: number;
}

export const getVoiceStatus = async (): Promise<VoiceStatus> =>
  (await api.get('/voice/status')).data;

export const getVoices = async (locale?: string): Promise<VoiceList> =>
  (await api.get('/voice/voices', { params: locale ? { locale } : undefined })).data;

/** The spoken form of a reply — used by the browser-voice fallback path. */
export const distillForSpeech = async (
  text: string,
  maxChars?: number,
): Promise<{ spoken: string; original_chars: number; spoken_chars: number }> =>
  (await api.post('/voice/distill', { text, max_chars: maxChars })).data;

/**
 * Synthesize `text` server-side.
 *
 * Resolves to `null` when there is nothing speakable (HTTP 204) and to a Blob
 * plus the engine that produced it otherwise, so the caller can tell a real
 * engine from the silent placeholder and fall back to the browser's voices.
 */
export const synthesizeSpeech = async (
  text: string,
  opts: SpeakOptions = {},
): Promise<{ blob: Blob; engine: string; spokenChars: number } | null> => {
  const resp = await api.post(
    '/voice/speak',
    {
      text,
      voice: opts.voice ?? '',
      rate: opts.rate ?? 0,
      pitch: opts.pitch ?? 0,
      volume: opts.volume ?? 0,
      max_chars: opts.max_chars,
    },
    { responseType: 'blob', validateStatus: (s) => s === 200 || s === 204 },
  );
  if (resp.status === 204) return null;
  return {
    blob: resp.data as Blob,
    engine: String(resp.headers['x-voice-engine'] ?? ''),
    spokenChars: Number(resp.headers['x-spoken-chars'] ?? 0),
  };
};

// ---------------------------------------------------------------------------
// Bots (IM connectors: WeChat and friends)
// ---------------------------------------------------------------------------
// These are the calls the *operator* of a connector makes: manage accounts,
// see which conversation maps to which workspace, and inspect the reply
// queue. The connector itself lives outside this app (it holds a WeChat
// login), and talks to the signed /api/im/{account}/... endpoints directly.
export interface ImAccount {
  account_id: string;
  name: string;
  enabled: boolean;
  created_at: number;
  pending: number;
  conversations: number;
}

export interface ImBinding {
  account_id: string;
  chat_id: string;
  project_id: string;
  updated_at: number;
}

/** A pairing: the click-to-scan way to connect a chat client.
 *
 * The UI only ever *reads* one of these. The pairing's secret goes to whoever
 * claimed the code (the connector on this machine), and the account's real
 * secret is handed over in the same handshake, so neither is ever typed,
 * copied, or displayed here.
 */
export interface ImPairing {
  pairing_id: string;
  status: 'waiting' | 'claimed' | 'qr' | 'scanned' | 'bound' | 'expired';
  expires_at: number;
  account_id: string;
  display_name: string;
  has_qr: boolean;
  expired: boolean;
}

export async function createImPairing(): Promise<ImPairing> {
  return (await api.post('/im/pairings')).data;
}

export async function getImPairing(pairingId: string): Promise<ImPairing> {
  return (await api.get(`/im/pairings/${pairingId}`)).data;
}

export async function cancelImPairing(pairingId: string): Promise<void> {
  await api.delete(`/im/pairings/${pairingId}`);
}

/** The QR is served as an image, so the panel can point an <img> at it. */
export function imPairingQrUrl(pairingId: string): string {
  const origin = typeof window === 'undefined' ? '' : window.location.origin;
  return `${origin}/api/im/pairings/${pairingId}/qr.png`;
}

export async function listImAccounts(): Promise<{ accounts: ImAccount[] }> {
  const r = await api.get('/im/accounts');
  return r.data;
}

export async function upsertImAccount(body: {
  account_id: string;
  name?: string;
  secret?: string;
  enabled?: boolean;
}): Promise<{ ok: boolean }> {
  const r = await api.post('/im/accounts', body);
  return r.data;
}

export async function deleteImAccount(accountId: string): Promise<any> {
  const r = await api.delete(`/im/accounts/${encodeURIComponent(accountId)}`);
  return r.data;
}

export async function listImBindings(
  accountId?: string,
): Promise<{ bindings: ImBinding[] }> {
  const r = await api.get('/im/bindings', {
    params: accountId ? { account_id: accountId } : {},
  });
  return r.data;
}

export async function deleteImBinding(
  accountId: string,
  chatId: string,
): Promise<any> {
  const r = await api.delete(
    `/im/bindings/${encodeURIComponent(accountId)}/${encodeURIComponent(chatId)}`,
  );
  return r.data;
}

// ---------------------------------------------------------------------------
// WeChat (official ClawBot / iLink channel)
// ---------------------------------------------------------------------------
// This is the *native* WeChat channel, not a connector that lives outside the
// app: `POST /api/weixin/login/start` opens a real scan-login against WeChat's
// iLink gateway, and the server holds the bot token. The UI only ever sees the
// QR (as a PNG the server renders) and the desensitized account list — the
// token is never sent to the browser.

/** A bound WeChat account. `id`/`account_id` are the same value; there is no
 *  `token` field here by design. */
export interface WeixinAccount {
  id: string;
  account_id?: string;
  name: string;
  user_id: string;
  status: string; // online | offline | error
  online?: boolean;
  enabled?: boolean;
  /** True while the server's long-poll loop for this account is running. */
  running?: boolean;
  last_error?: string;
  created_at?: number;
}

/** The login QR plus the id to poll `login/status` with. The id comes from the
 *  `X-Weixin-Qrcode` response header, so one GET gets both the image and the
 *  handle — the panel never has to call `login/start` first. */
export interface WeixinQr {
  blob: Blob;
  qrcode: string;
}

/** The login session's public state. Never contains the token. */
export interface WeixinLoginState {
  qrcode: string | null;
  qrcode_url: string | null;
  status: string;
  connected: boolean;
  already_connected?: boolean;
  account_id?: string | null;
  user_id?: string | null;
  error?: string;
  expired?: boolean;
  need_verifycode?: boolean;
}

export async function weixinQrPng(qrcode?: string): Promise<WeixinQr> {
  const r = await api.get('/weixin/login/qr.png', {
    params: qrcode ? { qrcode } : {},
    responseType: 'blob',
  });
  return {
    blob: r.data as Blob,
    qrcode: String(r.headers['x-weixin-qrcode'] || qrcode || ''),
  };
}

export async function weixinLoginStatus(
  qrcode: string,
  verifyCode?: string,
): Promise<WeixinLoginState> {
  const r = await api.get('/weixin/login/status', {
    params: { qrcode, ...(verifyCode ? { verify_code: verifyCode } : {}) },
  });
  return r.data;
}

export async function listWeixinAccounts(): Promise<{ accounts: WeixinAccount[] }> {
  const r = await api.get('/weixin/accounts');
  return r.data;
}

export async function deleteWeixinAccount(accountId: string): Promise<any> {
  const r = await api.delete(`/weixin/accounts/${encodeURIComponent(accountId)}`);
  return r.data;
}
