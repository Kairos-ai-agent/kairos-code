/**
 * One definition of "this bubble came from the agent".
 *
 * The chat thread receives the same reply over several paths: the WebSocket
 * (``agent.chat``, published by whichever lane answered — the Coder or the
 * general/skeleton lane), the REST response of ``POST /chat``, a streamed
 * ``stream.chunk`` bubble, and, after a refresh, the same rows again from the
 * DB. Every one of those paths has to ask "is this already on screen?" and
 * each of them used to carry its own copy of the test — copies that drifted.
 *
 * The drift is what produced the "agent answers twice" report: the predicate
 * recognised ``coder`` / ``reviewer`` / ``agent`` but NOT ``skeleton``, the
 * sender the general lane publishes under (``"<project>.skeleton"``). A routed
 * question answered on the general lane therefore failed every dedupe check
 * and got one bubble from the WebSocket plus a second, identical one from the
 * REST response.
 *
 * Declaring it once keeps the lanes in step: adding a lane (or renaming one)
 * is a one-line change here instead of a hunt through three files.
 */

/// Lane words that make a sender "the agent". Matched as a whole sender or as
/// the lane part of a bus id (``"63bebf36.coder"``, ``"p1.skeleton"``).
const AGENT_LANE_WORDS = [
  'agent', 'assistant', 'coder', 'reviewer', 'skeleton',
] as const;

/** True when ``sender`` is the agent's side of the conversation, not the user's. */
export function isAgentSender(sender: unknown): boolean {
  const s = String(sender ?? '').trim().toLowerCase();
  if (!s || s === 'user') return false;
  return AGENT_LANE_WORDS.some(
    (w) => s === w || s.endsWith(`.${w}`) || s.includes(w),
  );
}

function textOf(content: unknown): string {
  return typeof content === 'string' ? content.trim() : '';
}

/**
 * True when two bubbles are the same agent reply.
 *
 * Content must match exactly (trimmed) and both sides must be the agent: the
 * user can type the same sentence as the model and those are two different
 * bubbles.
 */
export function isSameAgentReply(
  a: { sender?: unknown; content?: unknown },
  b: { sender?: unknown; content?: unknown },
): boolean {
  const ta = textOf(a?.content);
  if (!ta || ta !== textOf(b?.content)) return false;
  return isAgentSender(a?.sender) && isAgentSender(b?.sender);
}

/**
 * True when an existing bubble already shows ``reply``.
 *
 * ``contains`` relaxes the match for stream bubbles only: a turn that called
 * tools streams text from every turn into ONE bubble, so the final reply is a
 * suffix of what is already on screen rather than an exact match. Appending a
 * second copy then reads as "the agent answered twice". Containment is never
 * applied to ordinary bubbles — two genuinely identical answers minutes apart
 * must both survive.
 */
export function agentReplyAlreadyShown(
  messages: readonly { sender?: unknown; content?: unknown; topic?: string;
                       msg_type?: string; timestamp?: number }[],
  reply: string,
  sender?: string,
  opts: { windowS?: number } = {},
): boolean {
  const text = textOf(reply);
  if (!text) return false;
  const now = Date.now() / 1000;
  const windowS = opts.windowS ?? 120;
  for (const m of messages) {
    if (!isAgentSender(m?.sender)) continue;
    const mc = textOf(m?.content);
    if (!mc) continue;
    if (mc === text) return true;
    const isStream = m?.topic === 'stream.chunk'
      || m?.topic === 'stream.complete'
      || m?.msg_type === 'stream';
    if (!isStream) continue;
    // Only a bubble from this turn: a stale stream bubble from an earlier
    // turn is not evidence that today's answer is already on screen.
    if (Math.abs((m?.timestamp || 0) - now) > windowS) continue;
    // ``endsWith``, not ``includes``: the final reply is the tail of what a
    // streaming turn wrote, and a looser match would swallow a genuine later
    // answer that merely quotes an earlier one.
    if (mc.endsWith(text)) return true;
  }
  return false;
}
