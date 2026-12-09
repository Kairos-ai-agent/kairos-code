/** Tests for the project list in ChatSidebar.
 *
 * The project list sits at the top of the sidebar:
 *   - Default 10 items shown
 *   - "Show all (N)" button appears when more than 10
 *   - Clicking a project sets it as current and navigates to /chat
 *   - Active project is highlighted
 */
import React from 'react';
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, fireEvent, waitFor, within } from '@testing-library/react';
import { ConfigProvider } from 'antd';
import { MemoryRouter } from 'react-router-dom';

import api from '../api/client';
import ChatSidebar from '../components/ChatSidebar';
import { tGlobal } from '../i18n';
import { useChatStore } from '../stores/chatStore';
import type { Project, LoopSession } from '../types';

// Stub the api client so the sidebar doesn't hit a real backend.
// vi.mock is hoisted to the top of the file, so this is applied
// before ChatSidebar imports api.
vi.mock('../api/client', () => {
  const sessionsGet = vi.fn((_url?: string) =>
    Promise.resolve({ data: { sessions: [] } }));
  const otherGet = vi.fn((_url?: string) => Promise.resolve({ data: {} }));
  return {
    default: {
      get: vi.fn((url: string) =>
        typeof url === 'string' && url.includes('/sessions')
          ? sessionsGet(url) : otherGet(url)),
      post: vi.fn(() => Promise.resolve({ data: {} })),
      delete: vi.fn(() => Promise.resolve({ data: { status: 'archived' } })),
    },
    connectWebSocket: vi.fn(),
  };
});

function makeProject(id: string, name: string, createdAt = 0): Project {
  return {
    id, name, description: name, workspace: `/w/${id}`,
    work_dir: `/w/${id}`, status: 'active',
    task_count: 0, agent_count: 0, created_at: createdAt,
  };
}

const renderSidebar = () => {
  return render(
    <ConfigProvider>
      <MemoryRouter initialEntries={['/chat']}>
        <ChatSidebar />
      </MemoryRouter>
    </ConfigProvider>,
  );
};

describe('ChatSidebar project list', () => {
  beforeEach(() => {
    useChatStore.getState().reset();
  });

  it('shows the empty state when there are no projects', () => {
    renderSidebar();
    expect(screen.getByText(/Add a folder from the top bar/)).toBeInTheDocument();
    // No project rows. Scoped to the rows rather than asserting the word
    // "Projects" is absent from the document: the navigation rail has a
    // "Projects" destination of its own, and a document-wide check would fail
    // for a reason that has nothing to do with the project list.
    expect(document.querySelector('[data-testid^="project-row-"]')).toBeNull();
  });

  it('shows up to 10 projects by default and hides the rest', () => {
    const list: Project[] = [];
    for (let i = 0; i < 15; i++) {
      list.push(makeProject(`p${i}`, `Project ${i}`, 15 - i));
    }
    useChatStore.getState().setProjects(list);
    useChatStore.getState().setCurrentProject(list[0]);
    renderSidebar();
    // Header — scoped to the project list, because the navigation rail also has
    // a "Projects" destination and a document-wide lookup now matches twice.
    const header = within(screen.getByTestId('project-list-header'));
    expect(header.getByText('Projects')).toBeInTheDocument();
    expect(header.getByText('15')).toBeInTheDocument();
    // First 10 visible
    for (let i = 0; i < 10; i++) {
      expect(screen.getByText(`Project ${i}`)).toBeInTheDocument();
    }
    // 11th hidden
    expect(screen.queryByText('Project 10')).not.toBeInTheDocument();
    // Expand button visible
    expect(screen.getByText(/Show all \(15\)/)).toBeInTheDocument();
  });

  it('does not show the "Show all" button when <= 10 projects', () => {
    const list: Project[] = [];
    for (let i = 0; i < 5; i++) {
      list.push(makeProject(`p${i}`, `Project ${i}`));
    }
    useChatStore.getState().setProjects(list);
    useChatStore.getState().setCurrentProject(list[0]);
    renderSidebar();
    expect(screen.queryByText(/Show all/)).not.toBeInTheDocument();
  });

  it('clicking a project row selects it and navigates to /chat', () => {
    const p1 = makeProject('p1', 'Project One', 2);
    const p2 = makeProject('p2', 'Project Two', 1);
    useChatStore.getState().setProjects([p1, p2]);
    useChatStore.getState().setCurrentProject(p1);
    renderSidebar();
    // Click p2
    fireEvent.click(screen.getByTestId('project-row-p2'));
    // Now current should be p2
    expect(useChatStore.getState().currentProject?.id).toBe('p2');
  });

  it('clicking the active project is a no-op (does not navigate away)', () => {
    const p1 = makeProject('p1', 'Project One');
    useChatStore.getState().setProjects([p1]);
    useChatStore.getState().setCurrentProject(p1);
    renderSidebar();
    fireEvent.click(screen.getByTestId('project-row-p1'));
    // Still current.
    expect(useChatStore.getState().currentProject?.id).toBe('p1');
  });

  it('"Show all" button reveals the hidden projects', () => {
    const list: Project[] = [];
    for (let i = 0; i < 12; i++) {
      list.push(makeProject(`p${i}`, `Project ${i}`, 12 - i));
    }
    useChatStore.getState().setProjects(list);
    useChatStore.getState().setCurrentProject(list[0]);
    renderSidebar();
    // p10 hidden initially
    expect(screen.queryByText('Project 10')).not.toBeInTheDocument();
    expect(screen.queryByText('Project 11')).not.toBeInTheDocument();
    // Expand
    fireEvent.click(screen.getByText(/Show all/));
    expect(screen.getByText('Project 10')).toBeInTheDocument();
    expect(screen.getByText('Project 11')).toBeInTheDocument();
    // And the button changes to "Show less"
    expect(screen.getByText(/Show less/)).toBeInTheDocument();
  });

  it('"Show less" button collapses back to 10', () => {
    const list: Project[] = [];
    for (let i = 0; i < 12; i++) {
      list.push(makeProject(`p${i}`, `Project ${i}`, 12 - i));
    }
    useChatStore.getState().setProjects(list);
    useChatStore.getState().setCurrentProject(list[0]);
    renderSidebar();
    fireEvent.click(screen.getByText(/Show all/));
    fireEvent.click(screen.getByText(/Show less/));
    expect(screen.queryByText('Project 10')).not.toBeInTheDocument();
  });

  it('current project is highlighted by the travelling pill', () => {
    const p1 = makeProject('p1', 'Project One', 2);
    const p2 = makeProject('p2', 'Project Two', 1);
    useChatStore.getState().setProjects([p1, p2]);
    useChatStore.getState().setCurrentProject(p2);
    renderSidebar();

    // R45: the selection is ONE highlight element that slides between rows
    // (see components/glass/useLiquidPill), not a per-row background. Two
    // rows painting their own fill would leave a second, stationary
    // rectangle behind while the pill travels.
    const list = screen.getByTestId('project-list');
    const pills = list.querySelectorAll('[data-testid="liquid-pill"]');
    expect(pills).toHaveLength(1);
    const pill = pills[0] as HTMLElement;
    expect(pill.className).toContain('kc-liquid-pill');
    expect(pill.getAttribute('aria-hidden')).toBe('true');
    // Decorative only: nothing inside it can take focus or a click.
    expect(pill.children).toHaveLength(0);

    // Rows stack above the pill and paint no fill of their own.
    const p2Row = screen.getByTestId('project-row-p2');
    expect(p2Row.className).toContain('kc-liquid-row');
    expect(p2Row.style.background).toBe('transparent');

    // The selection is still legible without the pill: weight, not colour
    // alone.
    expect((screen.getByTestId('project-name-p2') as HTMLElement).style.fontWeight)
      .toBe('600');
    expect((screen.getByTestId('project-name-p1') as HTMLElement).style.fontWeight)
      .toBe('500');
  });

  it('keeps a fixed created_at order — the current project does NOT jump to the top', () => {
    const p1 = makeProject('p1', 'Alpha', 1);
    const p2 = makeProject('p2', 'Bravo', 2);
    const p3 = makeProject('p3', 'Charlie', 3);
    useChatStore.getState().setProjects([p1, p2, p3]);
    useChatStore.getState().setCurrentProject(p1);  // oldest
    const { container } = renderSidebar();
    const rows = container.querySelectorAll('[data-testid^="project-row-"]');
    // R38.6.5: newest first, selection does not reorder anything.
    expect(rows[0].getAttribute('data-testid')).toBe('project-row-p3');
    expect(rows[1].getAttribute('data-testid')).toBe('project-row-p2');
    expect(rows[2].getAttribute('data-testid')).toBe('project-row-p1');
  });

  it('clicking a project does not change the list order', () => {
    const p1 = makeProject('p1', 'Alpha', 1);
    const p2 = makeProject('p2', 'Bravo', 2);
    const p3 = makeProject('p3', 'Charlie', 3);
    useChatStore.getState().setProjects([p1, p2, p3]);
    useChatStore.getState().setCurrentProject(p2);
    const { container } = renderSidebar();
    const order = () => Array.from(
      container.querySelectorAll('[data-testid^="project-row-"]'),
    ).map((r) => r.getAttribute('data-testid'));
    expect(order()).toEqual([
      'project-row-p3', 'project-row-p2', 'project-row-p1',
    ]);
    // Switch to the oldest project — it must stay last.
    fireEvent.click(screen.getByTestId('project-row-p1'));
    expect(useChatStore.getState().currentProject?.id).toBe('p1');
    expect(order()).toEqual([
      'project-row-p3', 'project-row-p2', 'project-row-p1',
    ]);
  });
});

describe('ChatSidebar placeholder chat cleanup', () => {
  beforeEach(() => {
    useChatStore.getState().reset();
    vi.mocked(api.delete).mockClear();
  });

  const untitled = (): Project => ({
    ...makeProject('p-empty', tGlobal('shell.newChat.untitled')),
    work_dir: './workspace/.kairos_chats/chat_1',
    workspace: './workspace/.kairos_chats/chat_1',
  });

  it('retires the empty 未命名 chat when the user selects another workspace', async () => {
    // The reported flow: New chat creates the placeholder, then the user picks
    // a workspace in the sidebar and the placeholder used to stay forever.
    const workspace = makeProject('p-work', 'my-app');
    useChatStore.getState().setProjects([workspace, untitled()]);
    useChatStore.getState().setCurrentProject(untitled());
    renderSidebar();

    fireEvent.click(screen.getByTestId('project-row-p-work'));

    expect(useChatStore.getState().currentProject?.id).toBe('p-work');
    await waitFor(() => {
      expect(vi.mocked(api.delete)).toHaveBeenCalledWith('/projects/p-empty');
    });
    await waitFor(() => {
      expect(useChatStore.getState().projects.map((p) => p.id))
        .toEqual(['p-work']);
    });
  });

  it('leaves a real project alone when switching between workspaces', async () => {
    const a = makeProject('p-a', 'alpha');
    const b = makeProject('p-b', 'beta');
    useChatStore.getState().setProjects([a, b]);
    useChatStore.getState().setCurrentProject(a);
    renderSidebar();
    fireEvent.click(screen.getByTestId('project-row-p-b'));
    expect(vi.mocked(api.delete)).not.toHaveBeenCalled();
  });
});
