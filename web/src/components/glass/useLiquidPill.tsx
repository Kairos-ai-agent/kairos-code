/**
 * useLiquidPill — one highlight element that travels between menu rows.
 *
 * Why a hook instead of a component: the rows it highlights are not uniform.
 * In the sidebar they are project rows with their own hover, pin and rename
 * behaviour; wrapping them in a "NavItem" abstraction would mean rebuilding
 * all of that. So the hook only asks two things of the caller:
 *
 *   1. the scrolling container carries `ref={trackRef}` and `position: relative`;
 *   2. every row carries `data-liquid-key` and the `kc-liquid-row` class.
 *
 * Measurement is viewport-rect subtraction rather than `offsetTop`: the rows
 * live in a scroll container, and `offsetTop` is relative to whichever ancestor
 * happens to be positioned — which changes the moment a wrapper is added.
 * Rect subtraction answers the question we actually have ("how far is this row
 * from the container's top edge?") regardless of the DOM shape.
 *
 * Re-measured on: selection change, `layoutKey` change (list reorder, pin,
 * collapse), container resize, and window resize. Not on scroll — the pill is
 * inside the scrolled content, so it scrolls with the rows by construction.
 */
import React, { useCallback, useEffect, useLayoutEffect, useRef, useState } from 'react';

export interface LiquidPillRect {
  top: number;
  height: number;
}

interface LiquidPill {
  /** Attach to the positioned container that holds the rows. */
  trackRef: React.RefObject<HTMLDivElement>;
  /** Render inside that container, before the rows. */
  pill: React.ReactNode;
}

const STILL = 460;

export function useLiquidPill(
  activeKey: string | null,
  layoutKey: string = '',
): LiquidPill {
  const trackRef = useRef<HTMLDivElement>(null);
  const [rect, setRect] = useState<LiquidPillRect | null>(null);
  const [moving, setMoving] = useState(false);
  const measured = useRef(false);
  const lastKey = useRef<string | null>(null);
  const timer = useRef<number | null>(null);

  const measure = useCallback(() => {
    const track = trackRef.current;
    if (!track) return;
    if (!activeKey) {
      setRect(null);
      lastKey.current = null;
      return;
    }
    // `querySelector` with an attribute selector would need CSS.escape for ids
    // that contain quotes or brackets (project ids are uuids today, but the
    // row key is whatever the caller passes). A manual scan is boringly
    // correct and the list is at most a few dozen rows.
    const row = Array.from(track.querySelectorAll<HTMLElement>('[data-liquid-key]'))
      .find((el) => el.getAttribute('data-liquid-key') === activeKey);
    if (!row) {
      setRect(null);
      return;
    }
    const trackBox = track.getBoundingClientRect();
    const rowBox = row.getBoundingClientRect();
    // No zero-height bail-out: a collapsed rail (width 0) and jsdom both
    // report an empty box, and the right answer there is a zero-height pill,
    // not a stale one parked at a position the row no longer occupies. The
    // ResizeObserver re-measures the moment the rail gets a real height.
    setRect({ top: rowBox.top - trackBox.top, height: rowBox.height });

    // The stretch only plays when the pill *moves*, never on first paint or on
    // a re-measure caused by the list reflowing under a still selection.
    if (measured.current && lastKey.current !== activeKey) {
      setMoving(true);
      if (timer.current !== null) window.clearTimeout(timer.current);
      timer.current = window.setTimeout(() => setMoving(false), STILL);
    }
    measured.current = true;
    lastKey.current = activeKey;
  }, [activeKey]);

  useLayoutEffect(() => {
    measure();
  }, [measure, layoutKey]);

  useEffect(() => {
    if (typeof ResizeObserver === 'undefined') return;
    const track = trackRef.current;
    if (!track) return;
    const ro = new ResizeObserver(() => measure());
    ro.observe(track);
    return () => ro.disconnect();
  }, [measure]);

  useEffect(() => {
    window.addEventListener('resize', measure);
    return () => window.removeEventListener('resize', measure);
  }, [measure]);

  useEffect(() => () => {
    if (timer.current !== null) window.clearTimeout(timer.current);
  }, []);

  const pill = rect ? (
    <div
      className={`kc-liquid-pill${moving ? ' is-moving' : ''}`}
      data-testid="liquid-pill"
      aria-hidden="true"
      style={{ top: rect.top, height: rect.height, insetInline: 0 }}
    />
  ) : null;

  return { trackRef, pill };
}
