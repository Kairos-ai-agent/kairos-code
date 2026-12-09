/**
 * R44 rail behaviour: pinning a project, and the sessions module that is gone.
 *
 * Two user requests, both about the left rail:
 *   - a project can be PINNED to the top of the list (and unpinned back into
 *     the created_at order), with the pin order surviving a reload;
 *   - the per-project SESSIONS list is removed from the rail — a session is a
 *     loop run, not something to browse in the sidebar.
 *
 * Geometry (the flyout's width / vertical offset) is measured from the DOM and
 * cannot be exercised in jsdom, where every rect is 0×0; what is pinned here is
 * the fallback the panel uses in that case, i.e. that the panel is sized from
 * the rail constant instead of a hardcoded 320px.
 */
import React from 'react';
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, fireEvent } from '@testing-library/react';
import { ConfigProvider } from 'antd';
import { MemoryRouter } from 'react-router-dom';

import ChatSidebar from '../components/ChatSidebar';
import { useChatStore } from '../stores/chatStore';
import { LAYOUT } from '../styles/theme';
import type { Project } from '../types';

vi.mock('../api/client', () => ({
  default: {
    get: vi.fn(() => Promise.resolve({ data: {} })),
    post: vi.fn(() => Promise.resolve({ data: {} })),
    patch: vi.fn(() => Promise.resolve({ data: {} })),
    delete: vi.fn(() => Promise.resolve({ data: {} })),
  },
  connectWebSocket: vi.fn(),
}));

const PINNED_KEY = 'kairos:pinned-projects';

function makeProject(id: string, createdAt: number): Project {
  return {
    id, name: id, description: id, workspace: `/w/${id}`,
    work_dir: `/w/${id}`, status: 'active',
    task_count: 0, agent_count: 0, created_at: createdAt,
  };
}

const renderSidebar = () => render(
  <ConfigProvider>
    <MemoryRouter initialEntries={['/chat']}>
      <ChatSidebar />
    </MemoryRouter>
  </ConfigProvider>,
);

/** The project rows, in render order. */
const rowOrder = () => Array.from(
  document.querySelectorAll('[data-testid^="project-row-"]'),
).map((el) => el.getAttribute('data-testid'));

describe('rail project pinning (R44)', () => {
  beforeEach(() => {
    localStorage.clear();
    useChatStore.getState().reset();
    // Newest first by created_at: p3, p2, p1.
    useChatStore.getState().setProjects([
      makeProject('p1', 100), makeProject('p2', 200), makeProject('p3', 300),
    ]);
  });

  it('starts in created_at order, with no pin claimed', () => {
    renderSidebar();
    expect(rowOrder()).toEqual([
      'project-row-p3', 'project-row-p2', 'project-row-p1',
    ]);
    expect(screen.getByTestId('project-pin-p1').getAttribute('aria-pressed'))
      .toBe('false');
  });

  it('moves a pinned project to the very top and records the choice', () => {
    renderSidebar();
    fireEvent.click(screen.getByTestId('project-pin-p1'));
    expect(rowOrder()).toEqual([
      'project-row-p1', 'project-row-p3', 'project-row-p2',
    ]);
    expect(screen.getByTestId('project-pin-p1').getAttribute('aria-pressed'))
      .toBe('true');
    expect(JSON.parse(localStorage.getItem(PINNED_KEY) || '[]')).toEqual(['p1']);
  });

  it('keeps several pins above the rest, each half in created_at order', () => {
    renderSidebar();
    fireEvent.click(screen.getByTestId('project-pin-p1'));
    fireEvent.click(screen.getByTestId('project-pin-p2'));
    // Both pinned: created_at still decides inside the pinned block, so the
    // list does not reshuffle every time another row is pinned.
    expect(rowOrder()).toEqual([
      'project-row-p2', 'project-row-p1', 'project-row-p3',
    ]);
  });

  it('unpins back into the original order', () => {
    renderSidebar();
    fireEvent.click(screen.getByTestId('project-pin-p1'));
    fireEvent.click(screen.getByTestId('project-pin-p1'));
    expect(rowOrder()).toEqual([
      'project-row-p3', 'project-row-p2', 'project-row-p1',
    ]);
    expect(JSON.parse(localStorage.getItem(PINNED_KEY) || '[]')).toEqual([]);
  });

  it('restores the pins after a reload', () => {
    localStorage.setItem(PINNED_KEY, JSON.stringify(['p1']));
    renderSidebar();
    expect(rowOrder()).toEqual([
      'project-row-p1', 'project-row-p3', 'project-row-p2',
    ]);
    expect(screen.getByTestId('project-pin-p1').getAttribute('aria-pressed'))
      .toBe('true');
  });

  it('ignores a corrupt pin record instead of losing the list', () => {
    localStorage.setItem(PINNED_KEY, '{"not":"an array"}');
    renderSidebar();
    expect(rowOrder()).toEqual([
      'project-row-p3', 'project-row-p2', 'project-row-p1',
    ]);
  });
});

describe('rail has no sessions module (R44)', () => {
  beforeEach(() => {
    localStorage.clear();
    useChatStore.getState().reset();
    useChatStore.getState().setProjects([makeProject('p1', 100)]);
  });

  it('renders no session rows and no "Sessions" heading', () => {
    renderSidebar();
    expect(document.querySelector('[data-testid^="session-row-"]')).toBeNull();
    expect(screen.queryByText(/^Sessions$/)).toBeNull();
    // The project list is still there — this is a removal, not a blank rail.
    expect(screen.getByTestId('project-row-p1')).toBeInTheDocument();
  });
});

describe('rail flyout is sized from the rail (R44)', () => {
  beforeEach(() => {
    localStorage.clear();
    useChatStore.getState().reset();
    useChatStore.getState().setProjects([makeProject('p1', 100)]);
  });

  it('opens the menu panel at the rail width, not a hardcoded 320px', async () => {
    renderSidebar();
    fireEvent.click(screen.getByTestId('footer-menu'));
    const panel = await screen.findByTestId('footer-menu-panel');
    // jsdom has no layout, so the measured width is 0 and the panel falls
    // back to the sidebar constant minus the popover body padding (8px a
    // side). The point of the assertion is that the number comes from
    // LAYOUT.sidebarWidth: change the rail and the panel follows.
    expect(panel.style.width).toBe(`${LAYOUT.sidebarWidth - 16}px`);
  });
});
