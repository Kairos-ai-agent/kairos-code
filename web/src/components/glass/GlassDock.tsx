/**
 * GlassDock — the floating icon bar at the bottom of a focus surface.
 *
 * Icons only, no captions: the bar is an index, not a menu. Hovering an item
 * grows it *and its immediate neighbours*, with the growth falling off by
 * distance — that is what makes the bar read as a physical magnifier sliding
 * along it rather than three independent buttons scaling up.
 *
 * The scale is written as a per-item CSS variable. Layout is never touched, so
 * the bar does not reflow and the icons grow over each other instead of
 * pushing each other aside.
 */
import React, { useState } from 'react';
import { useT } from '../../i18n';

export interface GlassDockItem {
  key: string;
  icon: React.ReactNode;
  label: string;
}

export interface GlassDockProps {
  items: GlassDockItem[];
  activeKey: string | null;
  onSelect: (key: string) => void;
  testId?: string;
}

/** Falloff over the two neighbours on each side (distance 0,1,2,3+). */
const SCALE = [1.42, 1.2, 1.06, 1];
const LIFT = [6, 3, 1, 0];

const GlassDock: React.FC<GlassDockProps> = ({
  items, activeKey, onSelect, testId,
}) => {
  const [hover, setHover] = useState<number | null>(null);
  const t = useT();

  return (
    <div
      className="kc-dock"
      data-testid={testId ?? 'glass-dock'}
      role="toolbar"
      aria-label={t('glass.dock.modules')}
      onMouseLeave={() => setHover(null)}
    >
      {items.map((item, i) => {
        const distance = hover === null ? 3 : Math.abs(i - hover);
        const scale = SCALE[Math.min(distance, SCALE.length - 1)];
        const lift = LIFT[Math.min(distance, LIFT.length - 1)];
        const active = item.key === activeKey;
        return (
          <button
            key={item.key}
            type="button"
            className={`kc-dock-item${active ? ' is-active' : ''}`}
            data-testid={`dock-item-${item.key}`}
            aria-current={active ? 'true' : undefined}
            aria-label={item.label}
            onMouseEnter={() => setHover(i)}
            onFocus={() => setHover(i)}
            onBlur={() => setHover(null)}
            onClick={() => onSelect(item.key)}
            style={{
              '--kc-dock-scale': scale,
              '--kc-dock-lift': `${lift}px`,
            } as React.CSSProperties}
          >
            <span aria-hidden="true" style={{ display: 'grid', placeItems: 'center', fontSize: 18 }}>
              {item.icon}
            </span>
            <span className="kc-dock-dot" aria-hidden="true" />
            <span className="kc-dock-tip" role="tooltip">{item.label}</span>
          </button>
        );
      })}
    </div>
  );
};

export default GlassDock;
