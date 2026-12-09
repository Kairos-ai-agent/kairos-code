/**
 * Layout contract for the bottom-left sidebar footer.
 *
 * R43 rewrote it after the user showed the reference design: the rail's
 * bottom-left is ONE row that opens a menu, plus the background picker — the
 * same shape as the reference's left column. Before that it was a grid of
 * icon-over-label cells, then a tall list of rows, and in both versions the
 * bottom-left was the busiest part of the window.
 *
 * What the tests pin:
 *   - the rail's bottom-left holds five icons and NOTHING else: the
 *     destinations are not on the rail any more, and the old 53-design
 *     catalogue is gone — appearance is the five rooms, on the dock;
 *   - one click opens a panel that has every destination, grouped, with the
 *     current route marked — nothing is hidden behind a disclosure;
 *   - the panel is laid out as the reference is: a section label with a
 *     hairline, then a three-column grid of icon tiles.
 */
import React from 'react';
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, within, fireEvent, waitFor } from '@testing-library/react';
import { ConfigProvider } from 'antd';
import { MemoryRouter } from 'react-router-dom';

vi.mock('../api/client', () => ({
  default: {
    get: vi.fn(() => Promise.resolve({ data: {} })),
    post: vi.fn(() => Promise.resolve({ data: {} })),
  },
  connectWebSocket: vi.fn(),
}));

import { SidebarFooter } from '../components/ChatSidebar';
import { useThemeStore } from '../stores/themeStore';

const DESTINATIONS = [
  'footer-run', 'footer-history', 'footer-chat', 'footer-tasks',
  'footer-artifacts', 'footer-tools', 'footer-marketplace', 'footer-trace',
  'footer-today', 'footer-projects', 'footer-dashboard',
  'footer-voice', 'footer-weixin', 'footer-settings',
];

const renderFooter = (route = '/run') => render(
  <ConfigProvider>
    <MemoryRouter initialEntries={[route]}>
      <SidebarFooter />
    </MemoryRouter>
  </ConfigProvider>,
);

/** Open the menu — the panel is rendered only once it is asked for. */
const openMenu = async () => {
  fireEvent.click(screen.getByTestId('footer-menu'));
  await screen.findByTestId('footer-menu-panel');
};

describe('SidebarFooter layout', () => {
  beforeEach(() => {
    localStorage.clear();
  });

  it('keeps the rail bottom-left to ONE row', () => {
    renderFooter();
    expect(screen.getByTestId('footer-menu')).toBeInTheDocument();
    expect(screen.getByTestId('footer-bg')).toBeInTheDocument();
    // The old 53-design catalogue is gone; appearance is now the five rooms,
    // and it lives on the dock (one click from the canvas), not here.
    expect(screen.queryByTestId('footer-design')).toBeNull();
    expect(screen.queryByTestId('footer-theme')).toBeNull();
    // The destinations are NOT on the rail either — that was the whole
    // point of the reference design: the bottom-left is one quiet row.
    for (const id of DESTINATIONS) {
      expect(screen.queryByTestId(id), `${id} is still on the rail`).toBeNull();
    }
  });

  it('seats the rail controls in a glass dock, five icons wide', () => {
    renderFooter();
    const dock = screen.getByTestId('sidebar-dock');
    // The bar is the dock component itself: icons only, no captions. That is
    // the reference's sixth interaction — a floating glass bar whose hovered
    // glyph grows and whose neighbours follow.
    expect(dock.className).toContain('kc-dock');
    expect(dock.className).toContain('is-rail');
    const buttons = dock.querySelectorAll('button');
    const ids = Array.from(buttons).map((b) => b.getAttribute('data-testid'));
    expect(ids).toEqual([
      'footer-menu', 'dock-command', 'dock-appearance', 'footer-bg', 'dock-settings',
    ]);
    // Every glyph carries its name as a floating tip instead of a caption, so
    // the bar stays icon-only without becoming a guessing game.
    for (const b of Array.from(buttons)) {
      expect(b.querySelector('.kc-dock-tip')?.textContent).toBeTruthy();
      expect(b.getAttribute('aria-label')).toBeTruthy();
    }
    // The magnification is written per item; with nothing hovered every glyph
    // sits at 1, so the bar has no permanent "focused" item.
    expect((buttons[0] as HTMLElement).style.getPropertyValue('--kc-dock-scale')).toBe('1');
  });

  it('opens a panel with every destination in it', async () => {
    renderFooter();
    await openMenu();
    for (const id of DESTINATIONS) {
      expect(screen.getByTestId(id), `missing ${id}`).toBeInTheDocument();
    }
    // The legacy Loop Review page is deliberately not advertised in chat.
    expect(screen.queryByTestId('footer-loop')).toBeNull();
    // Four groups: 导航 / 扩展 / 系统 / 偏好.
    expect(screen.getAllByTestId('footer-group-label')).toHaveLength(4);
    // The old footer hid six entries behind a disclosure; there is no such
    // control any more, so every entry is reachable in one click.
    expect(screen.queryByTestId('footer-advanced')).toBeNull();
    expect(screen.queryByTestId('footer-advanced-group')).toBeNull();
  });

  it('lays every group out as one column of rows', async () => {
    renderFooter();
    await openMenu();
    const groups = screen.getAllByTestId('footer-group-rows');
    expect(groups.length).toBe(4);
    // One definition for every group, or the capsule edges stop lining up.
    const direction = groups[0].style.flexDirection;
    for (const group of groups) {
      expect(group.style.flexDirection).toBe(direction);
    }
    // A single column, not a grid: the reference menu is a vertical stack in
    // which the current entry wears a glass capsule. A grid of equal squares
    // could not say "you are here" without a second, competing highlight.
    expect(direction).toBe('column');
    expect(groups[0].style.gridTemplateColumns).toBe('');
  });

  it('gives every entry a row: glyph, name, current marker', async () => {
    renderFooter();
    await openMenu();
    for (const id of DESTINATIONS) {
      const row = screen.getByTestId(id);
      expect(row.style.flexDirection, `${id} must be a row`).toBe('row');
      const label = within(row).getByText(/.+/);
      expect(label.style.whiteSpace, `${id} may not wrap`).toBe('nowrap');
      expect(label.style.textOverflow, `${id} has no ellipsis guard`).toBe('ellipsis');
      // The marker exists on every row and is widened only when current, so
      // the label never reflows when the route changes.
      expect(row.querySelector('.kc-menu-row-dot')).not.toBeNull();
    }
  });

  it('marks the current route, and only that one', async () => {
    renderFooter('/run');
    await openMenu();
    expect(screen.getByTestId('footer-run').getAttribute('aria-current')).toBe('page');
    for (const id of DESTINATIONS.filter((d) => d !== 'footer-run')) {
      expect(screen.getByTestId(id).getAttribute('aria-current'),
             `${id} must not claim to be current`).toBeNull();
    }
  });

  it('keeps a child route lit (trace with a project selected)', async () => {
    renderFooter('/trace/proj-1');
    await openMenu();
    expect(screen.getByTestId('footer-trace').getAttribute('aria-current')).toBe('page');
    expect(screen.getByTestId('footer-chat').getAttribute('aria-current')).toBeNull();
  });

  it('lights the marketplace route', async () => {
    renderFooter('/marketplace');
    await openMenu();
    expect(screen.getByTestId('footer-marketplace').getAttribute('aria-current'))
      .toBe('page');
  });

  it('closes the menu when a destination is picked', async () => {
    renderFooter('/run');
    await openMenu();
    fireEvent.click(screen.getByTestId('footer-run'));
    await waitFor(() => {
      expect(screen.queryByTestId('footer-menu-panel')).toBeNull();
    });
  });


  it('picks a room from the dock, no drawer involved', async () => {
    renderFooter();
    fireEvent.click(screen.getByTestId('dock-appearance'));
    const panel = await screen.findByTestId('footer-appearance-panel');
    // All five rooms are one click from the canvas.
    for (const id of ['terracotta', 'mist', 'rose', 'olive', 'ink']) {
      expect(within(panel).getByTestId(`palette-${id}`)).toBeInTheDocument();
    }
    fireEvent.click(within(panel).getByTestId('palette-mist'));
    expect(useThemeStore.getState().paletteId).toBe('mist');
  });
});
