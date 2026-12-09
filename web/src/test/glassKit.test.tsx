/**
 * glassKit — the six interactions from the glass design pass.
 *
 * These are behaviour tests, not snapshots: a pill that renders but never
 * moves, a dock that renders but does not magnify, a palette that opens but
 * ignores Enter — all of those would pass a "does it render" test and fail the
 * user. Each case therefore asserts the *effect* (a CSS variable, a navigation,
 * a closed panel), not just the presence of an element.
 */
import React from 'react';
import { describe, expect, it, vi, afterEach } from 'vitest';
import { fireEvent, render, screen, act } from '@testing-library/react';
import { MemoryRouter, Route, Routes, useLocation } from 'react-router-dom';

import SpotlightCard from '../components/glass/SpotlightCard';
import GlassDock from '../components/glass/GlassDock';
import ZoomModules from '../components/glass/ZoomModules';
import DropletFilter, { RollingNumber } from '../components/glass/DropletFilter';
import CommandPalette from '../components/CommandPalette';

const rect = (width: number, height: number) => ({
  left: 0, top: 0, width, height, right: width, bottom: height, x: 0, y: 0,
  toJSON: () => ({}),
});

afterEach(() => {
  vi.useRealTimers();
});

describe('SpotlightCard — the light follows the cursor', () => {
  it('writes the pointer position and tilt into CSS variables', () => {
    render(<SpotlightCard testId="spot"><div>card</div></SpotlightCard>);
    const el = screen.getByTestId('spot');
    // jsdom has no layout: give the card a real box so the handler has
    // something to normalise against.
    el.getBoundingClientRect = () => rect(200, 100) as DOMRect;

    fireEvent.mouseMove(el, { clientX: 50, clientY: 25 });

    expect(el.style.getPropertyValue('--kc-mx')).toBe('50px');
    expect(el.style.getPropertyValue('--kc-my')).toBe('25px');
    // Top-left quadrant: the pane tips towards the viewer on both axes.
    expect(el.style.getPropertyValue('--kc-rx')).toBe('1.00deg');
    expect(el.style.getPropertyValue('--kc-ry')).toBe('-1.00deg');
  });

  it('recentres the light and flattens the tilt when the cursor leaves', () => {
    render(<SpotlightCard testId="spot"><div>card</div></SpotlightCard>);
    const el = screen.getByTestId('spot');
    el.getBoundingClientRect = () => rect(200, 100) as DOMRect;
    fireEvent.mouseMove(el, { clientX: 180, clientY: 90 });
    fireEvent.mouseOut(el);

    expect(el.style.getPropertyValue('--kc-mx')).toBe('50%');
    expect(el.style.getPropertyValue('--kc-my')).toBe('50%');
    expect(el.style.getPropertyValue('--kc-rx')).toBe('0deg');
    expect(el.style.getPropertyValue('--kc-ry')).toBe('0deg');
  });
});

describe('GlassDock — current and adjacent icons magnify', () => {
  const items = [
    { key: 'a', icon: <span>a</span>, label: 'Alpha' },
    { key: 'b', icon: <span>b</span>, label: 'Bravo' },
    { key: 'c', icon: <span>c</span>, label: 'Charlie' },
    { key: 'd', icon: <span>d</span>, label: 'Delta' },
  ];

  it('scales the hovered icon and its neighbours, and only them', () => {
    render(<GlassDock items={items} activeKey="a" onSelect={() => {}} />);
    const a = screen.getByTestId('dock-item-a');
    const b = screen.getByTestId('dock-item-b');
    const d = screen.getByTestId('dock-item-d');

    fireEvent.mouseOver(a);
    expect(a.style.getPropertyValue('--kc-dock-scale')).toBe('1.42');
    expect(b.style.getPropertyValue('--kc-dock-scale')).toBe('1.2');
    expect(d.style.getPropertyValue('--kc-dock-scale')).toBe('1');
  });

  it('reports the selected item and marks it as current', () => {
    const onSelect = vi.fn();
    render(<GlassDock items={items} activeKey="b" onSelect={onSelect} />);
    expect(screen.getByTestId('dock-item-b').getAttribute('aria-current')).toBe('true');
    fireEvent.click(screen.getByTestId('dock-item-c'));
    expect(onSelect).toHaveBeenCalledWith('c');
  });
});

describe('ZoomModules — a module opens where it stands', () => {
  const modules = [
    { key: 'one', title: 'One', icon: <span>1</span>, summary: 'first', detail: 'detail one' },
    { key: 'two', title: 'Two', icon: <span>2</span>, summary: 'second', detail: 'detail two' },
  ];

  it('opens a panel, dims the grid and shows the dock', () => {
    render(<ZoomModules modules={modules} testId="grid" />);
    expect(screen.queryByTestId('zoom-panel')).not.toBeInTheDocument();

    fireEvent.click(screen.getByTestId('zoom-tile-one'));

    expect(screen.getByTestId('zoom-panel')).toHaveTextContent('detail one');
    expect(screen.getByTestId('grid').className).toContain('is-dimmed');
    expect(screen.getByTestId('zoom-dock')).toBeInTheDocument();
    expect(screen.getByTestId('dock-item-one').getAttribute('aria-current')).toBe('true');
  });

  it('switches modules from the dock', () => {
    render(<ZoomModules modules={modules} testId="grid" />);
    fireEvent.click(screen.getByTestId('zoom-tile-one'));
    fireEvent.click(screen.getByTestId('dock-item-two'));

    expect(screen.getByTestId('zoom-panel')).toHaveTextContent('detail two');
    expect(screen.getByTestId('dock-item-two').getAttribute('aria-current')).toBe('true');
  });

  it('collapses on Escape after the flight back', () => {
    vi.useFakeTimers();
    render(<ZoomModules modules={modules} testId="grid" />);
    fireEvent.click(screen.getByTestId('zoom-tile-one'));

    act(() => { fireEvent.keyDown(window, { key: 'Escape' }); });
    // Still mounted mid-flight — the panel has to be able to animate home.
    expect(screen.getByTestId('zoom-panel')).toBeInTheDocument();

    act(() => { vi.advanceTimersByTime(500); });
    expect(screen.queryByTestId('zoom-panel')).not.toBeInTheDocument();
    expect(screen.queryByTestId('zoom-dock')).not.toBeInTheDocument();
    expect(screen.getByTestId('grid').className).not.toContain('is-dimmed');
  });
});

describe('DropletFilter — one capsule splits into its options', () => {
  const options = [
    { value: 'all', label: 'All', count: 12 },
    { value: 'docs', label: 'Docs', count: 5 },
    { value: 'test', label: 'Test', count: 7 },
  ];

  it('shows the current option and its count while collapsed', () => {
    render(<DropletFilter options={options} value="docs" onChange={() => {}} />);
    const trigger = screen.getByTestId('droplet-trigger');
    expect(trigger).toHaveTextContent('Docs');
    expect(trigger).toHaveTextContent('5');
    expect(screen.queryByTestId('droplet-option-all')).not.toBeInTheDocument();
  });

  it('splits into every option when clicked and merges back after a pick', () => {
    vi.useFakeTimers();
    const onChange = vi.fn();
    render(<DropletFilter options={options} value="all" onChange={onChange} />);

    fireEvent.click(screen.getByTestId('droplet-trigger'));
    expect(screen.getByTestId('droplet-option-all')).toBeInTheDocument();
    expect(screen.getByTestId('droplet-option-docs')).toBeInTheDocument();
    expect(screen.getByTestId('droplet-option-test')).toBeInTheDocument();

    fireEvent.click(screen.getByTestId('droplet-option-test'));
    expect(onChange).toHaveBeenCalledWith('test');

    act(() => { vi.advanceTimersByTime(250); });
    expect(screen.queryByTestId('droplet-option-docs')).not.toBeInTheDocument();
    expect(screen.getByTestId('droplet-trigger')).toBeInTheDocument();
  });
});

describe('RollingNumber — a count changes without repainting the row', () => {
  it('keeps the outgoing digit during the roll and drops it afterwards', () => {
    vi.useFakeTimers();
    const { rerender } = render(<RollingNumber value={7} />);
    expect(screen.getByTestId('rolling-number')).toHaveTextContent('7');

    rerender(<RollingNumber value={9} />);
    expect(screen.getByTestId('rolling-number')).toHaveTextContent('7');
    expect(screen.getByTestId('rolling-number')).toHaveTextContent('9');

    act(() => { vi.advanceTimersByTime(350); });
    expect(screen.getByTestId('rolling-number')).toHaveTextContent('9');
    expect(screen.getByTestId('rolling-number').textContent).toBe('9');
  });
});

describe('CommandPalette — one doorway over pages, projects and actions', () => {
  const LocationProbe = () => {
    const loc = useLocation();
    return <div data-testid="location">{loc.pathname}</div>;
  };

  const renderApp = (initial = '/') => render(
    <MemoryRouter initialEntries={[initial]}>
      <CommandPalette />
      <Routes>
        <Route path="*" element={<LocationProbe />} />
      </Routes>
    </MemoryRouter>,
  );

  it('opens on Ctrl+K and closes on Escape', () => {
    renderApp();
    expect(screen.queryByTestId('command-palette')).not.toBeInTheDocument();

    fireEvent.keyDown(window, { key: 'k', ctrlKey: true });
    expect(screen.getByTestId('command-palette')).toBeInTheDocument();

    fireEvent.keyDown(screen.getByTestId('cmd-input'), { key: 'Escape' });
    expect(screen.queryByTestId('command-palette')).not.toBeInTheDocument();
  });

  it('filters live and highlights the matched span', () => {
    renderApp();
    fireEvent.keyDown(window, { key: 'k', metaKey: true });
    const input = screen.getByTestId('cmd-input');

    // Derive the probe from the rendered label so the assertion does not
    // depend on which language the test environment resolved to.
    const label = screen.getByTestId('cmd-row-action-settings').textContent ?? '';
    const probe = label.slice(0, 2);
    expect(probe.length).toBe(2);

    fireEvent.change(input, { target: { value: probe } });
    const row = screen.getByTestId('cmd-row-action-settings');
    expect(row.querySelector('mark')?.textContent).toBe(probe);
    // Pages no longer match.
    expect(screen.queryByTestId('cmd-row-page-chat')).not.toBeInTheDocument();
  });

  it('reports "no matches" instead of an empty pane', () => {
    renderApp();
    fireEvent.keyDown(window, { key: 'k', ctrlKey: true });
    fireEvent.change(screen.getByTestId('cmd-input'), { target: { value: 'zzzz' } });
    expect(screen.getByTestId('cmd-empty')).toBeInTheDocument();
  });

  it('navigates on Enter, using the arrow keys to choose', () => {
    renderApp();
    fireEvent.keyDown(window, { key: 'k', ctrlKey: true });
    const input = screen.getByTestId('cmd-input');

    fireEvent.change(input, { target: { value: 'today' } });
    fireEvent.keyDown(input, { key: 'Enter' });

    expect(screen.getByTestId('location').textContent).toBe('/today');
    expect(screen.queryByTestId('command-palette')).not.toBeInTheDocument();
  });
});
