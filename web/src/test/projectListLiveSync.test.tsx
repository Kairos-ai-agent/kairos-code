/**
 * The sidebar's project list must be able to *gain* a project that only the
 * backend knows about — a WeChat / IM conversation creates one server-side,
 * with no browser involved, and the shell used to filter it away.
 *
 * Two separate defects are pinned here:
 *
 *   1. MOUNT MERGE (AppLayout). The merge compared list *lengths* and, when
 *      the local (localStorage) list was shorter than the backend's, it kept
 *      only the projects whose id was already local:
 *          merged = backendList.filter((p) => localIds.has(p.id));
 *      A project born in the backend (微信 · <id>@im.b) is never in
 *      localStorage, so it was dropped on EVERY load — F5 did not help.
 *      Membership must come from the backend; local only supplies the UI
 *      state (rename, order) of the projects the backend still has.
 *
 *   2. LIVE ACTIVITY (WebSocket). Nothing re-read the list when the app was
 *      already open, so even with the merge fixed the new project only
 *      appeared after a reload. An activity that names a project the client
 *      does not have (or that arrives from an IM channel) must trigger one
 *      throttled refetch.
 *
 * The list is asserted where the user sees it: the project rows of the
 * sidebar (`[data-testid="project-row-<id>"]`), rendered through the real
 * shell (AppLayout), not a hand-rolled lookalike.
 */
import React from 'react';
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, waitFor, act } from '@testing-library/react';
import { ConfigProvider, App as AntdApp } from 'antd';
import { MemoryRouter, Routes, Route } from 'react-router-dom';

const mocks = vi.hoisted(() => {
  const get = vi.fn();
  const post = vi.fn(() => Promise.resolve({ data: {} }));
  const patch = vi.fn(() => Promise.resolve({ data: {} }));
  const del = vi.fn(() => Promise.resolve({ data: {} }));
  return { get, post, patch, del };
});

vi.mock('../api/client', () => ({
  default: {
    get: mocks.get,
    post: mocks.post,
    patch: mocks.patch,
    delete: mocks.del,
  },
  connectWebSocket: vi.fn(),
  onWebSocketMessage: vi.fn(() => () => {}),
  onWebSocketState: vi.fn(() => () => {}),
}));

import { useChatStore } from '../stores/chatStore';
import AppLayout from '../components/AppLayout';
import { __resetProjectsRefreshThrottle } from '../utils/projectSync';
import type { Project } from '../types';

/** A project as the backend hands it over (GET /api/projects → to_dict()). */
function makeProject(id: string, name: string, createdAt = 1): Project {
  return {
    id, name, description: name, workspace: `/w/${id}`,
    work_dir: `/w/${id}`, status: 'active',
    task_count: 0, agent_count: 0, created_at: createdAt,
  };
}

/** The project a WeChat/IM conversation creates server-side — never in the
 *  browser's localStorage, which is the whole point of this file. */
const WEIXIN = makeProject('wx-2d3cafef9b77', '微信 · 2d3cafef9b77@im.b', 99);

const LOCAL = makeProject('p-local', 'local-project', 1);

/** Every activity envelope, shaped exactly like the backend's. */
function activity(opts: {
  sender: string;
  topic?: string;
  metadata?: Record<string, unknown>;
  content?: string;
}) {
  return {
    type: 'activity',
    message: {
      id: `m-${Math.random().toString(16).slice(2)}`,
      sender: opts.sender,
      receiver: 'user',
      topic: opts.topic ?? 'agent.chat',
      content: opts.content ?? 'hi',
      msg_type: 'text',
      timestamp: 1.0,
      metadata: opts.metadata ?? {},
    },
  };
}

describe('project list live sync (mount merge + activity refetch)', () => {
  /** What GET /api/projects answers right now. */
  let backendProjects: Project[] = [];
  /** 'ok' | 'fail' — a failing refetch must never clear the list. */
  let projectsMode: 'ok' | 'fail' = 'ok';
  /** Every WS listener the app registered (AppLayout and/or the chat page). */
  let wsHandlers: Array<(data: any) => void> = [];
  let projectsCalls = 0;

  const projectsGetCalls = () => projectsCalls;

  /** Deliver an envelope to every registered WS listener, like the socket does. */
  const pushWs = (envelope: any) => {
    act(() => {
      wsHandlers.forEach((h) => h(envelope));
    });
  };

  const renderShell = () => render(
    <ConfigProvider>
      <AntdApp>
        <MemoryRouter initialEntries={['/chat']}>
          <Routes>
            <Route element={<AppLayout />}>
              <Route path="/chat" element={<div data-testid="page" />} />
            </Route>
          </Routes>
        </MemoryRouter>
      </AntdApp>
    </ConfigProvider>,
  );

  beforeEach(async () => {
    localStorage.clear();
    useChatStore.getState().reset();
    // The throttle window is module state shared by the whole app; without
    // this reset one case's refetch would swallow the next case's.
    __resetProjectsRefreshThrottle();
    // Keep the shell light: the right rail only mounts WorkbenchPanel /
    // TaskTracker when it is open, and those are not what this file is about.
    useChatStore.setState({ workbenchOpen: false });

    projectsCalls = 0;
    backendProjects = [];
    projectsMode = 'ok';
    wsHandlers = [];

    mocks.get.mockReset();
    mocks.get.mockImplementation((url: string) => {
      if (url === '/projects') {
        projectsCalls += 1;
        if (projectsMode === 'fail') {
          return Promise.reject(new Error('backend down'));
        }
        return Promise.resolve({ data: { projects: backendProjects } });
      }
      if (typeof url === 'string' && url.includes('/sessions')) {
        return Promise.resolve({ data: { sessions: [] } });
      }
      return Promise.resolve({ data: {} });
    });

    const client = await import('../api/client');
    (client.onWebSocketMessage as any).mockImplementation((cb: any) => {
      wsHandlers.push(cb);
      return () => {
        wsHandlers = wsHandlers.filter((h) => h !== cb);
      };
    });
  });

  // ---------------------------------------------------------------- 1 -----
  it('shows a backend-only project (created by WeChat/IM) on mount', async () => {
    // localStorage knows one project; the backend knows two — the second one
    // was born in a WeChat conversation and has never been in this browser.
    useChatStore.getState().setProjects([LOCAL]);
    useChatStore.getState().setCurrentProject(LOCAL);
    backendProjects = [WEIXIN, LOCAL];

    renderShell();

    await waitFor(() => {
      expect(screen.getByTestId(`project-row-${WEIXIN.id}`)).toBeInTheDocument();
    });
    // …and the project the user already had is still there.
    expect(screen.getByTestId(`project-row-${LOCAL.id}`)).toBeInTheDocument();
  });

  // ---------------------------------------------------------------- 2 -----
  it('drops a project the backend no longer has (deleted/archived)', async () => {
    const ghost = makeProject('p-ghost', 'deleted-upstream', 0.5);
    useChatStore.getState().setProjects([LOCAL, ghost]);
    useChatStore.getState().setCurrentProject(LOCAL);
    backendProjects = [LOCAL];      // ghost is gone server-side

    renderShell();

    await waitFor(() => {
      expect(
        screen.queryByTestId(`project-row-${ghost.id}`),
      ).not.toBeInTheDocument();
    });
    expect(screen.getByTestId(`project-row-${LOCAL.id}`)).toBeInTheDocument();
  });

  // ---------------------------------------------------------------- 3 -----
  it('keeps the name the user typed over the backend’s stale one', async () => {
    const renamed = { ...LOCAL, name: '我的改名' };
    useChatStore.getState().setProjects([renamed]);
    useChatStore.getState().setCurrentProject(renamed);
    // The backend still carries the pre-rename name (the PATCH is optimistic
    // locally; a stale read must not undo what the user typed).
    backendProjects = [{ ...LOCAL, name: 'local-project' }];

    renderShell();

    await waitFor(() => {
      expect(screen.getByTestId(`project-row-${LOCAL.id}`)).toBeInTheDocument();
    });
    expect(screen.getByText('我的改名')).toBeInTheDocument();
    expect(screen.queryByText('local-project')).not.toBeInTheDocument();
  });

  // ---------------------------------------------------------------- 4 -----
  it('refetches and shows a project announced by an IM activity', async () => {
    useChatStore.getState().setProjects([LOCAL]);
    useChatStore.getState().setCurrentProject(LOCAL);
    backendProjects = [LOCAL];
    renderShell();

    await waitFor(() => expect(projectsGetCalls()).toBe(1));
    expect(
      screen.queryByTestId(`project-row-${WEIXIN.id}`),
    ).not.toBeInTheDocument();

    // The WeChat conversation creates its project and speaks on the bus…
    backendProjects = [WEIXIN, LOCAL];
    pushWs(activity({
      sender: `${WEIXIN.id}.skeleton`,
      topic: 'agent.chat',
      metadata: { project_id: WEIXIN.id, source: 'weixin' },
      content: '你好',
    }));

    // …so the sidebar must pick it up without a reload.
    await waitFor(() => {
      expect(screen.getByTestId(`project-row-${WEIXIN.id}`)).toBeInTheDocument();
    });
    expect(projectsGetCalls()).toBe(2);
  });

  // ---------------------------------------------------------------- 5 -----
  it('throttles the refetch — a burst of events is one request per second', async () => {
    useChatStore.getState().setProjects([LOCAL]);
    useChatStore.getState().setCurrentProject(LOCAL);
    backendProjects = [LOCAL];

    const clock = vi.spyOn(Date, 'now').mockReturnValue(1_000_000);
    renderShell();
    await waitFor(() => expect(projectsGetCalls()).toBe(1));

    const imEvent = () => activity({
      sender: `${LOCAL.id}.skeleton`,
      metadata: { project_id: LOCAL.id, source: 'weixin' },
    });

    pushWs(imEvent());
    await waitFor(() => expect(projectsGetCalls()).toBe(2));

    // Same second: three more events must not go out over the wire.
    pushWs(imEvent());
    pushWs(imEvent());
    pushWs(imEvent());
    await act(async () => { await Promise.resolve(); });
    expect(projectsGetCalls()).toBe(2);

    // Next second: one more event is allowed through.
    clock.mockReturnValue(1_000_000 + 1001);
    pushWs(imEvent());
    await waitFor(() => expect(projectsGetCalls()).toBe(3));
  });

  // ---------------------------------------------------------------- 6 -----
  it('keeps the existing list when the refetch fails', async () => {
    useChatStore.getState().setProjects([LOCAL]);
    useChatStore.getState().setCurrentProject(LOCAL);
    backendProjects = [LOCAL];
    renderShell();
    await waitFor(() => expect(projectsGetCalls()).toBe(1));

    projectsMode = 'fail';
    pushWs(activity({
      sender: `${WEIXIN.id}.skeleton`,
      metadata: { project_id: WEIXIN.id, source: 'weixin' },
    }));

    await waitFor(() => expect(projectsGetCalls()).toBe(2));
    // The list the user can still see is untouched — no crash, no clearing.
    expect(screen.getByTestId(`project-row-${LOCAL.id}`)).toBeInTheDocument();
    expect(useChatStore.getState().projects.map((p) => p.id)).toEqual([LOCAL.id]);
  });

  // ---------------------------------------------------------------- 7 -----
  it('does not let the 10-row cap hide a newly created project', async () => {
    const older: Project[] = [];
    for (let i = 0; i < 10; i += 1) {
      older.push(makeProject(`p${i}`, `Project ${i}`, 10 - i));
    }
    useChatStore.getState().setProjects(older);
    useChatStore.getState().setCurrentProject(older[0]);
    // The backend has the ten older projects plus the new WeChat one, which
    // must sort to the top (created_at desc) and therefore be visible.
    backendProjects = [WEIXIN, ...older];

    renderShell();

    await waitFor(() => {
      expect(screen.getByTestId(`project-row-${WEIXIN.id}`)).toBeInTheDocument();
    });
    expect(screen.getByText(/Show all \(11\)/)).toBeInTheDocument();
  });

  // ---------------------------------------------------------------- 8 -----
  it('never clears the list when the backend answers without a projects array', async () => {
    useChatStore.getState().setProjects([LOCAL]);
    useChatStore.getState().setCurrentProject(LOCAL);
    // A proxy stub / older backend answers `{}` — a malformed payload is not
    // "the user has no projects".
    mocks.get.mockImplementation((url: string) => {
      if (url === '/projects') return Promise.resolve({ data: {} });
      return Promise.resolve({ data: {} });
    });

    renderShell();

    await act(async () => { await Promise.resolve(); });
    expect(useChatStore.getState().projects.map((p) => p.id)).toEqual([LOCAL.id]);
    expect(screen.getByTestId(`project-row-${LOCAL.id}`)).toBeInTheDocument();
  });
});
