/**
 * SpotlightCard — a glass card that catches the light where the cursor is.
 *
 * Two effects, one event handler:
 *
 *   - a soft radial spot that follows the pointer (`.kc-spot-light`);
 *   - a 1px rim that only lights up on the side nearest the pointer
 *     (`.kc-spot::after`, masked to the border ring in CSS);
 *   - an optional ~4° tilt, which is what sells the pane as a physical sheet
 *     rather than a rectangle with a gradient on it.
 *
 * The light is written as CSS custom properties instead of React state: a
 * mousemove that triggers a re-render of the whole dashboard is a jank
 * factory, and these values are only ever consumed by paint.
 *
 * Tilt is skipped entirely under `prefers-reduced-motion`. The spotlight is
 * kept — it is a highlight, not motion — but the geometry stays flat.
 */
import React, { useCallback, useRef } from 'react';

export interface SpotlightCardProps {
  children: React.ReactNode;
  /** Max tilt in degrees. 0 disables the tilt but keeps the light. */
  tilt?: number;
  /**
   * Paint the spotlight here (default). Turn it off when the child paints its
   * own fill: an overlay *under* an opaque card is invisible, and an overlay
   * *over* it washes out the card's text. In that case the child renders
   * `.kc-spot-light` itself, between its background and its content.
   */
  light?: boolean;
  className?: string;
  style?: React.CSSProperties;
  testId?: string;
  onClick?: () => void;
}

const prefersReducedMotion = (): boolean => {
  if (typeof window === 'undefined' || !window.matchMedia) return false;
  return window.matchMedia('(prefers-reduced-motion: reduce)').matches;
};

const SpotlightCard: React.FC<SpotlightCardProps> = ({
  children,
  tilt = 4,
  light = true,
  className,
  style,
  testId,
  onClick,
}) => {
  const ref = useRef<HTMLDivElement>(null);

  const onMove = useCallback((e: React.MouseEvent<HTMLDivElement>) => {
    const el = ref.current;
    if (!el) return;
    const box = el.getBoundingClientRect();
    if (box.width === 0 || box.height === 0) return;
    const x = e.clientX - box.left;
    const y = e.clientY - box.top;
    el.style.setProperty('--kc-mx', `${x}px`);
    el.style.setProperty('--kc-my', `${y}px`);
    if (tilt <= 0 || prefersReducedMotion()) return;
    // Normalised to [-0.5, 0.5] from the centre; the sign is inverted so the
    // corner under the cursor tips *towards* the viewer.
    const nx = x / box.width - 0.5;
    const ny = y / box.height - 0.5;
    el.style.setProperty('--kc-rx', `${(-ny * tilt).toFixed(2)}deg`);
    el.style.setProperty('--kc-ry', `${(nx * tilt).toFixed(2)}deg`);
  }, [tilt]);

  const onLeave = useCallback(() => {
    const el = ref.current;
    if (!el) return;
    el.style.setProperty('--kc-mx', '50%');
    el.style.setProperty('--kc-my', '50%');
    el.style.setProperty('--kc-rx', '0deg');
    el.style.setProperty('--kc-ry', '0deg');
  }, []);

  return (
    <div
      ref={ref}
      className={`kc-spot${className ? ` ${className}` : ''}`}
      style={style}
      data-testid={testId}
      onMouseMove={onMove}
      onMouseLeave={onLeave}
      onClick={onClick}
    >
      <span className="kc-spot-light" aria-hidden="true" hidden={!light} />
      {children}
    </div>
  );
};

export default SpotlightCard;
