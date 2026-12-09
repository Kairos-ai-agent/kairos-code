/**
 * The loop is a background implementation detail: the chat page must not
 * expose a running badge, a round/score tag, a loop refresh button, or a
 * banner above the composer. The old tests paradoxically asserted that the
 * "Running…" badge appeared and then disappeared; the user was still seeing
 * it at the top of the thread, so the contract is now "never rendered".
 */
import React from 'react';
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, waitFor, act } from '@testing-library/react';
import { ConfigProvider, App as AntdApp } from 'antd';
import { MemoryRouter, Routes, Route } from 'react-router-dom';

vi.mock('../api/client', () => {
  const noop = vi.fn((_url?: string) => Promise.resolve({ data: {} }));
  return {
    default: {
      get: vi.fn((url?: string) => {
        if (typeof url === 'string' && url.includes('/loop')) {
          return Promise.resolve({ data: {
            running: true, round: 1, last_score: 100, last_approve: true,
            user_stopped: false, no_progress_count: 0, history: [],
            session_id: 'sess-abc12345',
          } });
        }
        if (typeof url === 'string' && url.includes('/plan')) {
          return Promise.resolve({ data: { pending: false, text: '',
                                           decision: null, round: 0 } });
        }
        if (typeof url === 'string' && url.includes('/ask')) {
          return Promise.resolve({ data: { pending: false, question: '',
                                           context: '', round: 0 } });
        }
        if (typeof url === 'string' && url.includes('/sessions')) {
          return Promise.resolve({ data: { sessions: [] } });
        }
        return noop(url);
      }),
      post: vi.fn(() => Promise.resolve({ data: {} })),
    },
    connectWebSocket: vi.fn(),
    onWebSocketMessage: vi.fn(() => () => {}),
    onWebSocketState: vi.fn(() => () => {}),
  };
});

import { useChatStore } from '../stores/chatStore';
import Chat from '../pages/Chat';

const SESSION = 'sess-abc12345';

const project = {
  id: 'p1', name: 'demo', description: '', workspace: '/w',
  work_dir: '/w', status: 'active', task_count: 0, agent_count: 0,
  created_at: 1.0,
} as any;

function activity(topic: string, metadata: Record<string, unknown> = {}) {
  return {
    type: 'activity',
    message: {
      id: `m-${topic}`, sender: 'orchestrator', topic,
      content: '', msg_type: 'result', timestamp: 1.0,
      metadata: { project_id: 'p1', session_id: SESSION, ...metadata },
    },
  };
}

describe('loop UI is hidden in chat', () => {
  let handler: ((data: any) => void) | null = null;

  beforeEach(async () => {
    useChatStore.getState().reset();
    useChatStore.getState().setProjects([project]);
    useChatStore.getState().setCurrentProject(project);
    handler = null;
    const { onWebSocketMessage } = await import('../api/client');
    (onWebSocketMessage as any).mockImplementation((cb: any) => {
      handler = cb;
      return () => { handler = null; };
    });
  });

  const setup = async (initial = `/chat/${SESSION}`) => {
    render(
      <ConfigProvider>
        <AntdApp>
          <MemoryRouter initialEntries={[initial]}>
            <Routes>
              <Route path="/chat" element={<Chat />} />
              <Route path="/chat/:sessionId" element={<Chat />} />
            </Routes>
          </MemoryRouter>
        </AntdApp>
      </ConfigProvider>,
    );
    await waitFor(() => expect(handler).not.toBeNull());
  };

  const send = async (topic: string, metadata: Record<string, unknown> = {}) => {
    await act(async () => { handler!(activity(topic, metadata)); });
  };

  it('never renders a running badge or round/score tag while the loop runs', async () => {
    await setup();
    await send('loop.coder_started');
    await act(async () => { await Promise.resolve(); });
    expect(screen.queryByText('Running…')).toBeNull();
    expect(screen.queryByText(/score 100/i)).toBeNull();
    expect(screen.queryByText(/第\s*1\s*轮/)).toBeNull();
    // No strip above the composer: that is the banner the user asked to hide.
    expect(document.querySelector('[data-testid="background-task"]')).toBeNull();
    expect(document.querySelector('[data-testid="background-task-view"]')).toBeNull();
    expect(screen.queryByText(/页面会自动刷新|auto-refresh/i)).toBeNull();
  });

  it('does not bring loop chrome back after a terminal event', async () => {
    await setup();
    await send('loop.coder_started');
    await send('loop.completed', { score: 100 });
    await send('loop.ended', { status: 'done' });
    await act(async () => { await Promise.resolve(); });
    expect(screen.queryByText('Running…')).toBeNull();
    expect(screen.queryByText(/score 100/i)).toBeNull();
    expect(screen.queryByRole('button', { name: /refresh/i })).toBeNull();
    expect(screen.queryByRole('button', { name: /stop/i })).toBeNull();
  });

  it('keeps the chat header on the session the user opened', async () => {
    await setup();
    await send('loop.coder_started');
    expect(screen.getByText('Session sess-abc…')).toBeInTheDocument();
    expect(screen.queryByText(/Session sess-abc12345/)).toBeNull();
  });
});
