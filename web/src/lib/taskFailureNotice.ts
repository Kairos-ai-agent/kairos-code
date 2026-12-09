/**
 * Turn a terminal chat-task event into the failure notice shown in the reply
 * page. Pure function: no store, no I/O, no translation — the caller maps the
 * returned `reasonKey` through i18n.
 *
 * Why this exists: the backend already publishes `error`, `failure_kind`,
 * `failure_action` and `retry_left` on `chat.task.paused` / `.failed`, but the
 * reply page used to drop all of them (a paused turn only unlocked the
 * composer; a failed turn only flashed a toast). The user saw "it just
 * stopped" with no cause. This module is the single place that decides what a
 * failure means, so the bubble and its tests share one source of truth.
 */

export type TaskFailureKind = 'paused' | 'failed';

export interface TaskFailureNotice {
  kind: TaskFailureKind;
  /** i18n key under chat.page.* — "connection dropped", "needs your action", … */
  reasonKey: string;
  /** Raw provider error (already trimmed by the backend), for the detail line. */
  detail: string;
  /** True when a retry timer is armed; drives the "retrying shortly" wording. */
  retryPending: boolean;
  /** Number of retries still available, when the backend supplied it. */
  retryLeft: number | null;
}

const str = (v: unknown): string => (typeof v === 'string' ? v : '');
const numOrNull = (v: unknown): number | null =>
  typeof v === 'number' && Number.isFinite(v) ? v : null;

/**
 * Derive the notice from a terminal task event's metadata + status.
 * Returns null when the event must NOT produce a failure bubble:
 *   - a succeeded / cancelled / running task,
 *   - a user-initiated pause (`reason=user`), which is intentional,
 *   - a restart pause that is already being auto-resumed (transient bookkeeping),
 *   - a paused event with no error signal at all (nothing to report).
 */
export function taskFailureNotice(
  topic: string,
  status: string,
  meta: Record<string, unknown>,
): TaskFailureNotice | null {
  const failed = topic.endsWith('.failed') || status === 'failed';
  const paused = topic.endsWith('.paused') || status === 'paused';
  if (!failed && !paused) return null;

  const reason = str(meta.reason);
  const action = str(meta.failure_action);
  const detail = str(meta.error).trim();
  const retryLeft = numOrNull(meta.retry_left);
  const retryPending = retryLeft !== null && retryLeft > 0;

  if (failed) {
    return {
      kind: 'failed',
      // A bad key / model / URL needs a human; retrying blindly burns calls.
      reasonKey: action === 'manual'
        ? 'chat.page.taskFailManual'
        : 'chat.page.taskFailInterrupted',
      detail,
      retryPending: false,
      retryLeft,
    };
  }

  // paused: only surface a genuine failure, not an intentional user pause.
  if (reason === 'user') return null;
  // A restart pause that is being auto-resumed is normal bookkeeping, not a
  // failure the user needs to read about; it resolves in the next frame.
  if (reason === 'restart' && retryPending) return null;
  // No error signal and no retry context → nothing meaningful to show.
  if (!detail && !reason) return null;

  const kind = str(meta.failure_kind);
  let reasonKey: string;
  if (action === 'manual') {
    reasonKey = 'chat.page.taskFailManual';
  } else if (kind === 'timeout' || reason === 'timeout' || reason === 'idle') {
    reasonKey = retryPending
      ? 'chat.page.taskFailStalledRetry'
      : 'chat.page.taskFailStalled';
  } else if (kind === 'rate_limit') {
    reasonKey = retryPending
      ? 'chat.page.taskFailRateLimitedRetry'
      : 'chat.page.taskFailRateLimited';
  } else {
    // network / server / unknown transport drop
    reasonKey = retryPending
      ? 'chat.page.taskFailNetworkRetry'
      : 'chat.page.taskFailNetwork';
  }

  return { kind: 'paused', reasonKey, detail, retryPending, retryLeft };
}
