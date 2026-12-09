/**
 * ZoomModules — a dashboard grid where a module grows where it stands.
 *
 * The interaction: click a module, it flies from its own tile to a centred
 * panel; the grid behind it defocuses; a dock of thumbnails appears at the
 * bottom; picking a thumbnail swaps the panel; closing flies it back to the
 * tile it came from.
 *
 * Implementation notes that matter:
 *
 *   - The flight is a transition on `left/top/width/height` of a fixed panel,
 *     not a transform scale. Scaling would stretch the tile's text and then
 *     snap it to a re-laid-out copy on arrival; animating the box means the
 *     content is correct at every frame of the flight.
 *   - Origin is measured at click time, so scrolling between opening and
 *     closing still returns the panel to the *current* tile position.
 *   - The panel lives in a portal: any ancestor with a transform (the shell
 *     has several) would otherwise become the containing block for
 *     `position: fixed` and the geometry would be wrong.
 *   - Switching thumbnails deliberately does NOT replay the flight. The panel
 *     is already where the eye is; re-flying it to a new tile would make every
 *     switch a two-beat animation for no information gain.
 */
import React, { useCallback, useEffect, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import { CloseOutlined } from '@ant-design/icons';

import GlassDock from './GlassDock';
import SpotlightCard from './SpotlightCard';
import { useT } from '../../i18n';

export interface ZoomModule {
  key: string;
  title: string;
  icon: React.ReactNode;
  /** Shown in the grid tile. */
  summary: React.ReactNode;
  /** Shown in the expanded panel. */
  detail: React.ReactNode;
  /**
   * Tile tone. One dark tile in a grid of light panes is the anchor the
   * composition needs — without it the eye has no fixed point and the grid
   * reads as four equal slabs of the same material.
   */
  tone?: 'light' | 'dark';
}

export interface ZoomModulesProps {
  modules: ZoomModule[];
  testId?: string;
}

interface Box {
  left: number;
  top: number;
  width: number;
  height: number;
}

type Phase = 'closed' | 'opening' | 'open' | 'closing';

const FLIGHT_MS = 400;

function targetBox(): Box {
  const vw = typeof window === 'undefined' ? 1280 : window.innerWidth;
  const vh = typeof window === 'undefined' ? 800 : window.innerHeight;
  const width = Math.min(900, Math.max(320, vw - 96));
  const height = Math.min(640, Math.max(280, vh - 176));
  return {
    left: (vw - width) / 2,
    top: Math.max(20, (vh - height) / 2 - 14),
    width,
    height,
  };
}

const ZoomModules: React.FC<ZoomModulesProps> = ({ modules, testId }) => {
  const t = useT();
  const [openKey, setOpenKey] = useState<string | null>(null);
  const [phase, setPhase] = useState<Phase>('closed');
  const [box, setBox] = useState<Box | null>(null);
  const tiles = useRef(new Map<string, HTMLButtonElement>());
  const trigger = useRef<string | null>(null);
  const timers = useRef<number[]>([]);

  const clearTimers = useCallback(() => {
    timers.current.forEach((id) => window.clearTimeout(id));
    timers.current = [];
  }, []);

  const boxOf = useCallback((key: string): Box | null => {
    const el = tiles.current.get(key);
    if (!el) return null;
    const r = el.getBoundingClientRect();
    if (r.width === 0 || r.height === 0) return null;
    return { left: r.left, top: r.top, width: r.width, height: r.height };
  }, []);

  const open = useCallback((key: string) => {
    clearTimers();
    const origin = boxOf(key) ?? targetBox();
    trigger.current = key;
    setBox(origin);
    setOpenKey(key);
    setPhase('opening');
    // Two frames: the first lets the panel mount at the tile's box, the second
    // starts the transition to the target. One frame is not enough when React
    // commits the mount in the same paint as the style change.
    requestAnimationFrame(() => {
      requestAnimationFrame(() => {
        setBox(targetBox());
        setPhase('open');
      });
    });
  }, [boxOf, clearTimers]);

  const close = useCallback(() => {
    if (!openKey) return;
    const origin = boxOf(openKey) ?? targetBox();
    setPhase('closing');
    setBox(origin);
    clearTimers();
    timers.current.push(window.setTimeout(() => {
      setOpenKey(null);
      setPhase('closed');
      setBox(null);
      const el = trigger.current ? tiles.current.get(trigger.current) : null;
      el?.focus();
    }, FLIGHT_MS));
  }, [boxOf, clearTimers, openKey]);

  const switchTo = useCallback((key: string) => {
    if (key === openKey) return;
    if (phase === 'closing' || phase === 'closed') {
      open(key);
      return;
    }
    setOpenKey(key);
  }, [open, openKey, phase]);

  useEffect(() => {
    if (!openKey) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') {
        e.preventDefault();
        close();
      }
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [openKey, close]);

  useEffect(() => {
    if (!openKey) return;
    const onResize = () => {
      if (phase === 'open') setBox(targetBox());
    };
    window.addEventListener('resize', onResize);
    return () => window.removeEventListener('resize', onResize);
  }, [openKey, phase]);

  // While the panel owns the screen the page behind it must not scroll.
  useEffect(() => {
    if (!openKey) return;
    const previous = document.body.style.overflow;
    document.body.style.overflow = 'hidden';
    return () => { document.body.style.overflow = previous; };
  }, [openKey]);

  useEffect(() => clearTimers, [clearTimers]);

  const current = openKey ? modules.find((m) => m.key === openKey) ?? null : null;
  const dimmed = openKey !== null && phase !== 'closed';

  return (
    <>
      <div
        className={`kc-zoom-grid${dimmed ? ' is-dimmed' : ''}`}
        data-testid={testId ?? 'zoom-grid'}
        style={{
          display: 'grid',
          gap: 16,
          gridTemplateColumns: 'repeat(auto-fit, minmax(240px, 1fr))',
        }}
      >
        {modules.map((m) => (
          <SpotlightCard key={m.key} tilt={3} light={false}>
            <button
              type="button"
              className={`kc-zoom-tile${m.tone === 'dark' ? ' is-dark' : ''}`}
              data-testid={`zoom-tile-${m.key}`}
              ref={(el) => {
                if (el) tiles.current.set(m.key, el);
                else tiles.current.delete(m.key);
              }}
              onClick={() => open(m.key)}
              aria-haspopup="dialog"
            >
              {/* The light belongs *inside* the tile: above its fill, below its
                  text. Rendered by the wrapper it would sit under the fill and
                  be invisible. */}
              <span className="kc-spot-light" aria-hidden="true" />
              <span className="kc-zoom-tile-icon" aria-hidden="true">{m.icon}</span>
              <span className="kc-zoom-tile-title">{m.title}</span>
              <span className="kc-zoom-tile-summary">{m.summary}</span>
            </button>
          </SpotlightCard>
        ))}
      </div>

      {current && box && createPortal(
        <>
          <div
            className="kc-zoom-scrim"
            data-testid="zoom-scrim"
            onClick={close}
          />
          <div
            className="kc-zoom-panel"
            data-testid="zoom-panel"
            role="dialog"
            aria-modal="true"
            aria-label={current.title}
            style={{
              left: box.left,
              top: box.top,
              width: box.width,
              height: box.height,
              willChange: phase === 'open' ? undefined : 'left, top, width, height',
            }}
          >
            <div className="kc-zoom-panel-head">
              <span style={{ display: 'grid', placeItems: 'center', fontSize: 18 }}
                    aria-hidden="true">
                {current.icon}
              </span>
              <span style={{ flex: 1, minWidth: 0, fontSize: 16, fontWeight: 650 }}>
                {current.title}
              </span>
              <button
                type="button"
                className="kc-zoom-close"
                data-testid="zoom-close"
                onClick={close}
                aria-label={t('common.close')}
              >
                <CloseOutlined />
              </button>
            </div>
            <div className="kc-zoom-panel-body" key={current.key}>
              {current.detail}
            </div>
          </div>
          <GlassDock
            items={modules.map((m) => ({ key: m.key, icon: m.icon, label: m.title }))}
            activeKey={openKey}
            onSelect={switchTo}
            testId="zoom-dock"
          />
        </>,
        document.body,
      )}
    </>
  );
};

export default ZoomModules;
