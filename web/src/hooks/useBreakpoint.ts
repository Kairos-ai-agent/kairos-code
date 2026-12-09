/**
 * useBreakpoint — the viewport width, bucketed into the shell's three forms.
 *
 * The shell used to hardcode every width (sidebar 280, workbench 360 + 44 rail),
 * so the content column was whatever was left: 800px at 1440, 384px at 1024 and
 * 128px at 768. This hook is the single place that turns a viewport width into
 * the numbers `AppLayout` needs, so no component has to re-derive them.
 *
 * It listens to `resize` (throttled to one read per animation frame) instead of
 * a media-query listener, because the shell needs the *width*, not just which
 * side of a threshold it is on: the workbench changes width at xl too.
 */
import { useEffect, useState } from 'react';
import { BREAKPOINTS, WORKBENCH_DOCK_MIN_WIDTH } from '../styles/theme';

export type ShellSize = 'xl' | 'lg' | 'sm';

export interface Breakpoint {
  /** Current viewport width in px. */
  width: number;
  /** Bucket: 'xl' (>=1440) | 'lg' (>=1200) | 'sm' (<1200). */
  size: ShellSize;
  /** Sidebar docks in the layout flow (as opposed to floating over it). */
  sidebarDocked: boolean;
  /**
   * Workbench pushes the content instead of covering it.
   *
   * Not the same question as `size === 'xl'`: the default 1440×900 window has
   * a client width a hair under 1440, so that gate left the workbench floating
   * over the chat on a stock install — the panel covered the very reply it was
   * opened next to. What decides it is whether three columns still fit, which
   * `WORKBENCH_DOCK_MIN_WIDTH` derives from the layout constants.
   */
  workbenchPushes: boolean;
}

function bucket(width: number): ShellSize {
  if (width >= BREAKPOINTS.xl) return 'xl';
  if (width >= BREAKPOINTS.lg) return 'lg';
  return 'sm';
}

/**
 * `window` may be missing (SSR, some test environments). Falling back to the
 * `lg` bucket keeps the shell in its middle form — docked sidebar, floating
 * workbench — which is the safest rendering to assert against in jsdom.
 */
function readWidth(): number {
  if (typeof window === 'undefined') return BREAKPOINTS.lg;
  return window.innerWidth || BREAKPOINTS.lg;
}

export function useBreakpoint(): Breakpoint {
  const [width, setWidth] = useState<number>(readWidth);

  useEffect(() => {
    if (typeof window === 'undefined') return;
    let frame = 0;
    const onResize = () => {
      if (frame) return;
      frame = window.requestAnimationFrame(() => {
        frame = 0;
        setWidth(readWidth());
      });
    };
    window.addEventListener('resize', onResize);
    // A rotation / devtools resize can land between mount and the first event.
    onResize();
    return () => {
      window.removeEventListener('resize', onResize);
      if (frame) window.cancelAnimationFrame(frame);
    };
  }, []);

  const size = bucket(width);
  return {
    width,
    size,
    sidebarDocked: size !== 'sm',
    workbenchPushes: width >= WORKBENCH_DOCK_MIN_WIDTH,
  };
}
