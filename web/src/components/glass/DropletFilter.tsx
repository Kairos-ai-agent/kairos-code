/**
 * DropletFilter — one glass capsule that splits into its options.
 *
 * Closed it is a single pill showing the current value and its count. Click it
 * and the options pour out of it, staggered so the motion reads as one body of
 * liquid separating rather than five chips fading in. Choosing an option runs
 * the reverse: the chosen pill stays, the rest shrink back into the capsule.
 *
 * `RollingNumber` is separate because "the number changed" is a different
 * statement from "the list changed" — a count that re-renders with the whole
 * row is unreadable at a glance, one that rolls is not.
 */
import React, { useCallback, useEffect, useRef, useState } from 'react';

export interface DropletOption {
  value: string;
  label: string;
  count?: number;
}

export interface DropletFilterProps {
  options: DropletOption[];
  value: string;
  onChange: (value: string) => void;
  /** Accessible name for the group, e.g. "categories". */
  label?: string;
  testId?: string;
}

const SETTLE_MS = 200;

export const RollingNumber: React.FC<{ value: number }> = ({ value }) => {
  const previous = useRef(value);
  const [outgoing, setOutgoing] = useState<number | null>(null);

  useEffect(() => {
    if (previous.current === value) return;
    setOutgoing(previous.current);
    previous.current = value;
    const id = window.setTimeout(() => setOutgoing(null), 300);
    return () => window.clearTimeout(id);
  }, [value]);

  return (
    <span className="kc-roll" data-testid="rolling-number" aria-live="off">
      {outgoing !== null && (
        <span className="kc-roll-out" aria-hidden="true">{outgoing}</span>
      )}
      <span className="kc-roll-in" key={value}>{value}</span>
    </span>
  );
};

const DropletFilter: React.FC<DropletFilterProps> = ({
  options, value, onChange, label, testId,
}) => {
  const [expanded, setExpanded] = useState(false);
  const [closing, setClosing] = useState(false);
  const [chosen, setChosen] = useState<string | null>(null);
  const timer = useRef<number | null>(null);

  const current = options.find((o) => o.value === value) ?? options[0];

  useEffect(() => () => {
    if (timer.current !== null) window.clearTimeout(timer.current);
  }, []);

  const pick = useCallback((next: string) => {
    if (next === value) {
      setExpanded(false);
      return;
    }
    setChosen(next);
    setClosing(true);
    onChange(next);
    if (timer.current !== null) window.clearTimeout(timer.current);
    timer.current = window.setTimeout(() => {
      setExpanded(false);
      setClosing(false);
      setChosen(null);
    }, SETTLE_MS);
  }, [onChange, value]);

  if (!current) return null;

  return (
    <div
      className={`kc-drop${closing ? ' is-closing' : ''}`}
      data-testid={testId ?? 'droplet-filter'}
      role="group"
      aria-label={label}
    >
      {!expanded && (
        <button
          type="button"
          className="kc-drop-pill is-current"
          data-testid="droplet-trigger"
          aria-expanded={false}
          onClick={() => setExpanded(true)}
        >
          <span>{current.label}</span>
          {current.count !== undefined && (
            <span style={{ opacity: 0.62 }}>
              <RollingNumber value={current.count} />
            </span>
          )}
        </button>
      )}

      {expanded && options.map((option, i) => (
        <button
          key={option.value}
          type="button"
          className={
            `kc-drop-pill kc-drop-option`
            + (option.value === value ? ' is-current' : '')
            + (option.value === chosen ? ' is-chosen' : '')
          }
          data-testid={`droplet-option-${option.value}`}
          aria-pressed={option.value === value}
          style={{ animationDelay: `${i * 26}ms` }}
          onClick={() => pick(option.value)}
        >
          <span>{option.label}</span>
          {option.count !== undefined && (
            <span style={{ opacity: 0.62 }}>
              <RollingNumber value={option.count} />
            </span>
          )}
        </button>
      ))}
    </div>
  );
};

export default DropletFilter;
