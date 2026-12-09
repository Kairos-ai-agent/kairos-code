/**
 * The shallow delivery review is a pure classification: no I/O, no locale,
 * no store. These tests pin the two states and, more importantly, the lie we
 * must not tell — a timed-out or empty turn is never a delivery.
 */
import { describe, it, expect } from 'vitest';

import {
  reviewArtifacts, reviewedCount, canReviewDelivery,
  type ReviewedArtifact,
} from '../lib/deliveryReview';
import type { ChatArtifact } from '../utils/artifacts';

const file = (path: string, size: number): ChatArtifact => ({
  path, name: path.split('/').pop() || path, size, mime: 'text/plain',
});

describe('reviewArtifacts', () => {
  it('marks non-empty files present and zero-byte files empty', () => {
    const out = reviewArtifacts([file('a.md', 2048), file('b.txt', 0)]);
    expect(out.map((a) => a.review)).toEqual(['present', 'empty']);
    // The original fields survive — the row still renders name/size/preview.
    expect(out[0].path).toBe('a.md');
    expect(out[0].size).toBe(2048);
  });

  it('treats a missing or non-finite size as empty, never as present', () => {
    const out = reviewArtifacts([
      { path: 'x', name: 'x', size: undefined as unknown as number, mime: '' },
      { path: 'y', name: 'y', size: NaN, mime: '' },
    ]);
    expect(out.map((a) => a.review)).toEqual(['empty', 'empty']);
  });

  it('counts only present files for the checked numerator', () => {
    const out: ReviewedArtifact[] = reviewArtifacts([
      file('a', 10), file('b', 0), file('c', 30),
    ]);
    expect(reviewedCount(out)).toBe(2);
    expect(reviewedCount([])).toBe(0);
  });
});

describe('canReviewDelivery', () => {
  it('allows ok and legacy/missing outcomes', () => {
    expect(canReviewDelivery('ok')).toBe(true);
    expect(canReviewDelivery(undefined)).toBe(true);
    expect(canReviewDelivery(null)).toBe(true);
    expect(canReviewDelivery('')).toBe(true);
  });

  it('refuses turns that timed out or answered nothing', () => {
    expect(canReviewDelivery('timeout')).toBe(false);
    expect(canReviewDelivery('empty_reply')).toBe(false);
    expect(canReviewDelivery('failed')).toBe(false);
  });
});
