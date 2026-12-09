/**
 * deliveryReview — turn the artifacts a turn produced into a reviewable
 * delivery, without inventing facts the frontend cannot know.
 *
 * The backend sends `{path, name, size, mime}` per file and an `outcome`
 * (`ok` / `timeout` / `empty_reply`) for the turn. It does NOT send the
 * declared-deliverables checklist or the result of `missing_deliverables()`
 * to the chat message — those stay inside the durable task lane. So what a
 * chat bubble can honestly claim is a *shallow* review:
 *
 *   - `present`   a real, non-empty file we can preview / download / open.
 *   - `empty`     a zero-byte file — worth flagging, not worth failing. Some
 *                 formats are legitimately empty placeholders, so the UI asks
 *                 the user to confirm instead of calling it a failure.
 *
 * Deliberately NOT computed here: content correctness, contract coverage,
 * "计划 N 项" (no deliverables array on the message). Anything that would
 * need a file read or a backend field is out of scope for this module.
 */
import type { ChatArtifact } from '../utils/artifacts';

export type ArtifactReview = 'present' | 'empty';

export interface ReviewedArtifact extends ChatArtifact {
  review: ArtifactReview;
}

/** Size at or below this is treated as empty. Zero is the only honest threshold. */
const EMPTY_BYTES = 0;

/**
 * Classify each artifact. Pure — no I/O, no locale, no store. The component
 * renders straight from this; tests pin the two states without a DOM.
 */
export function reviewArtifacts(items: ChatArtifact[]): ReviewedArtifact[] {
  return items.map((a) => ({
    ...a,
    review: (Number(a.size) || 0) <= EMPTY_BYTES ? 'empty' : 'present',
  }));
}

/**
 * Whether a turn may show a delivery review at all.
 *
 * A turn that timed out or answered nothing is NOT a delivery: showing a
 * "已交付 N 项" card under it would package unfinished work as done. Only
 * `ok` (and the legacy/missing value, treated as ok for old history) qualifies.
 */
export function canReviewDelivery(outcome: unknown): boolean {
  if (outcome === undefined || outcome === null || outcome === '') return true;
  return outcome === 'ok';
}

/** Count of nonempty files — the honest "核对 M/N" numerator. */
export function reviewedCount(items: ReviewedArtifact[]): number {
  return items.reduce((n, a) => n + (a.review === 'present' ? 1 : 0), 0);
}
