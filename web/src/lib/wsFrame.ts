/**
 * Lightweight, hand-written shape validation for frames arriving on the
 * collaboration WebSocket (see `api/client.ts`).
 *
 * The rules are deliberately permissive. The backend uses three envelopes
 * (documented in `pages/Chat.tsx`):
 *
 *   { type: 'init',         agents, messages }
 *   { type: 'agent_update', agents }
 *   { type: 'activity',     message: { topic, sender, content, metadata, ... } }
 *
 * Only frames that are not objects, have a non-string `type`, or carry a
 * clearly malformed `message` are rejected. Everything else — including
 * unknown envelope types and extra fields — is passed through untouched, so
 * no existing legitimate frame is dropped.
 *
 * This is about *shape*, not authorisation. The server still fans every
 * project's events out to every connected client; scoping delivery per
 * session is a larger server-side change that is NOT part of this batch
 * (see the batch ③ report — it remains a residual risk).
 */

export interface WsFrame {
  type: string;
  message?: Record<string, unknown>;
  [key: string]: unknown;
}

export type WsFrameValidation =
  | { ok: true; frame: WsFrame }
  | { ok: false; reason: string };

/**
 * Validate an already-parsed value. Returns a discriminated result so the
 * caller can log the reason without inspecting exception messages.
 */
export function validateWsFrame(raw: unknown): WsFrameValidation {
  if (raw === null || typeof raw !== 'object' || Array.isArray(raw)) {
    return { ok: false, reason: 'frame is not a plain object' };
  }

  const frame = raw as Record<string, unknown>;
  if (typeof frame.type !== 'string') {
    return { ok: false, reason: 'frame.type is not a string' };
  }

  // `init` / `agent_update` carry `agents` / `messages` instead of a
  // `message`, so only validate `message` when the field is present.
  if ('message' in frame) {
    const message = frame.message;
    if (message === null || typeof message !== 'object' || Array.isArray(message)) {
      return { ok: false, reason: 'frame.message is not an object' };
    }
    // `topic` is the dispatch key in Chat.tsx. A non-string, non-nullish
    // value is a malformed frame; `null`/missing is tolerated because the
    // consumer already falls back to an empty topic.
    const topic = (message as Record<string, unknown>).topic;
    if (topic != null && typeof topic !== 'string') {
      return { ok: false, reason: 'frame.message.topic is not a string' };
    }
  }

  return { ok: true, frame: frame as WsFrame };
}

/** Parse a raw WebSocket text frame. Never throws. */
export function parseWsFrame(data: unknown): WsFrameValidation {
  if (typeof data !== 'string') {
    return { ok: false, reason: 'frame payload is not text' };
  }
  let parsed: unknown;
  try {
    parsed = JSON.parse(data);
  } catch {
    return { ok: false, reason: 'frame is not valid JSON' };
  }
  return validateWsFrame(parsed);
}
