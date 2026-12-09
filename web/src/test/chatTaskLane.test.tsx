/**
 * P1 durable task lane — the browser no longer awaits a whole turn.
 *
 * What these pin: submitting creates a task (short POST, no 300s socket),
 * the terminal task event is what appends the reply and unlocks the composer,
 * a paused task stays actionable via "continue", and an active task is
 * restored after a refresh.
 */
import React from 'react';
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, waitFor, fireEvent, act } from '@testing-library/react';
import { ConfigProvider, App as AntdApp } from 'antd';
import { MemoryRouter, Routes, Route } from 'react-router-dom';

const get = vi.fn();
const post = vi.fn();
let handler: ((data: any) => void) | null = null;

vi.mock('../api/client', () => ({
  default: {
    get: (...args: unknown[]) => get(...args),
    post: (...args: unknown[]) => post(...args),
  },
  connectWebSocket: vi.fn(),
  onWebSocketMessage: vi.fn((cb: any) => {
    handler = cb;
    return () => { handler = null; };
  }),
  onWebSocketState: vi.fn(() => () => {}),
}));

import Chat from '../pages/Chat';
import { useChatStore } from '../stores/chatStore';
import type { Project } from '../types';

const PID = 'p1';
const PROJECT = {
  id: PID, name: 'demo', description: '', workspace: 'D:/demo',
  work_dir: 'D:/demo', status: 'active', task_count: 0, agent_count: 0,
  created_at: 1.0,
} as Project;

const TASK = {
  id: 'ct-1', project_id: PID, status: 'queued', message: '研究 8 个仓库',
  reply: '', error: '', steps: 0, last_tool: '', reason: '', elapsed_s: 0,
  parent_task_id: '', created_at: 1, updated_at: 1, resumable: false,
};

function taskEvent(topic: string, status: string, extra: Record<string, unknown> = {}) {
  return {
    type: 'activity',
    message: {
      id: `m-${Math.random().toString(16).slice(2)}`,
      sender: `${PID}.coder`, receiver: 'user', topic,
      content: '', msg_type: 'status', timestamp: Date.now() / 1000,
      metadata: { project_id: PID, task_id: TASK.id, status, ...extra },
    },
  };
}

const setup = async () => {
  render(
    <ConfigProvider>
      <AntdApp>
        <MemoryRouter initialEntries={['/chat']}>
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

const submit = async (text = '研究 8 个仓库') => {
  const box = await screen.findByPlaceholderText(/route to chat/i);
  fireEvent.change(box, { target: { value: text } });
  await act(async () => { fireEvent.click(screen.getByTestId('composer-send')); });
};

const sendWs = async (env: any) => {
  await act(async () => { handler!(env); });
};

describe('P1 durable chat task lane', () => {
  beforeEach(() => {
    handler = null;
    act(() => {
      useChatStore.getState().reset();
      useChatStore.getState().setProjects([PROJECT]);
      useChatStore.getState().setCurrentProject(PROJECT);
    });
    get.mockReset();
    get.mockResolvedValue({ data: {} });
    post.mockReset();
    post.mockImplementation((url: string) => (
      url === `/projects/${PID}/chat/tasks`
        ? Promise.resolve({ data: { task: TASK, accepted: true } })
        : Promise.resolve({ data: {} })
    ));
  });

  it('creates a task with a short POST and keeps the composer locked', async () => {
    await setup();
    await submit();
    await waitFor(() => expect(post).toHaveBeenCalledWith(
      `/projects/${PID}/chat/tasks`, expect.any(Object),
      expect.objectContaining({ timeout: 15_000 })));
    // Never fall back to the synchronous /chat turn.
    expect(post.mock.calls.some((c) => String(c[0]) === `/projects/${PID}/chat`))
      .toBe(false);
    expect(useChatStore.getState().activeTaskId).toBe(TASK.id);
    expect(screen.getByTestId('composer-stop')).toBeTruthy();
  });

  it('a succeeded task event appends the reply once and unlocks the composer',
     async () => {
       await setup();
       await submit();
       await sendWs(taskEvent('chat.task.succeeded', 'succeeded',
                              { reply: '报告写好了' }));
       const replies = useChatStore.getState().currentMessages.filter(
         (m) => m.content === '报告写好了');
       expect(replies.length).toBe(1);
       expect(screen.getByTestId('composer-send')).toBeTruthy();
       // Nothing unfinished left, so the composer pill disappears with it.
       expect(screen.queryByTestId('bg-tasks-pill')).toBeNull();
     });

  it('unlocks the composer when the terminal task frame never arrives',
     async () => {
       // The reported "又卡住了": the create POST returned, so `busy` is true
       // and the composer is locked -- but the socket went quiet before the
       // terminal frame, and nothing else ever releases it. The watchdog has
       // to ask the server instead of trusting the events it did not get.
       await setup();
       await submit();
       expect(screen.getByTestId('composer-stop')).toBeTruthy();
       // What the server would answer if asked: the task finished long ago.
       get.mockImplementation((url: string) => (
         url === `/projects/${PID}/chat/tasks/${TASK.id}`
           ? Promise.resolve({ data: { task: { ...TASK, status: 'succeeded' } } })
           : Promise.resolve({ data: {} })
       ));
       // No status row and a clock past the silence budget is exactly what a
       // lost frame leaves behind (see the idle watchdog in Chat.tsx).
       act(() => {
         useChatStore.getState().setLiveStatus(null);
         useChatStore.setState({ liveActivityAt: Date.now() - 200_000 });
       });
       await waitFor(
         () => expect(screen.getByTestId('composer-send')).toBeTruthy(),
         { timeout: 12_000 },
       );
       // One watchdog tick is 5s; the test budget has to outlive it.
     }, 15_000);

  it('a paused task moves to the composer pill, which can continue it',
     async () => {
       // The pill is fed by the cross-project list, and the restore effect
       // reads the same endpoint, so both get the paused row.
       get.mockImplementation((url: string) => (
         url.includes('/chat/tasks')
           ? Promise.resolve({
               data: { tasks: [{ ...TASK, status: 'paused', steps: 7,
                                reason: 'idle' }] },
             })
           : Promise.resolve({ data: {} })
       ));
       await setup();
       await submit();
       await sendWs(taskEvent('chat.task.paused', 'paused',
                             { reason: 'idle', steps: 7 }));
       expect(useChatStore.getState().taskStatus).toBe('paused');

       const pill = await screen.findByTestId('bg-tasks-pill');
       await act(async () => { fireEvent.click(pill); });
       await act(async () => {
         fireEvent.click(screen.getByTestId('bg-task-resume'));
       });
       // Resume must address the row's own project, not the visible session.
       expect(post.mock.calls.some(
         (c) => String(c[0]) === `/projects/${PID}/chat/tasks/${TASK.id}/resume`))
         .toBe(true);
     });

  it('a network pause leaves a durable failure bubble in the reply page',
     async () => {
       await setup();
       await submit();
       await sendWs(taskEvent('chat.task.paused', 'paused', {
         reason: 'network', failure_kind: 'server', failure_action: 'retry',
         error: 'LLM call failed after 5 retries: Connection error.',
         retry_left: 1,
       }));
       const storeMsgs = useChatStore.getState().currentMessages;
       expect(storeMsgs.some((m) => m.id === 'task-failure-ct-1')).toBe(true);
       const bubble = await screen.findByTestId('task-failure-bubble');
       expect(bubble.textContent).toMatch(/Connection dropped|连接中断/);
       expect(bubble.textContent).toMatch(/5 retries/);
       expect(bubble.textContent).toMatch(/Retrying shortly|自动重试/);
       // The bubble is durable: a second terminal frame must not duplicate it.
       await sendWs(taskEvent('chat.task.paused', 'paused', {
         reason: 'network', failure_kind: 'server', failure_action: 'retry',
         error: 'LLM call failed after 5 retries: Connection error.',
         retry_left: 0,
       }));
       expect(screen.getAllByTestId('task-failure-bubble').length).toBe(1);
     });

  it('a user pause does NOT show a failure bubble (it was intentional)',
     async () => {
       await setup();
       await submit();
       await sendWs(taskEvent('chat.task.paused', 'paused', { reason: 'user' }));
       expect(screen.queryByTestId('task-failure-bubble')).toBeNull();
     });

  it('a failed task shows a failure bubble with the provider error',
     async () => {
       await setup();
       await submit();
       await sendWs(taskEvent('chat.task.failed', 'failed', {
         failure_kind: 'auth', failure_action: 'manual',
         error: '401 invalid api key',
       }));
       const bubble = await screen.findByTestId('task-failure-bubble');
       expect(bubble.textContent).toMatch(/Needs your action|需要你处理/);
       expect(bubble.textContent).toMatch(/401 invalid api key/);
     });

  it('a progress event updates the task state without adding a bubble',
     async () => {
       await setup();
       await submit();
       const before = useChatStore.getState().currentMessages.length;
       await sendWs(taskEvent('chat.task.progress', 'running',
                             { steps: 12, last_tool: 'terminal' }));
       expect(useChatStore.getState().taskProgress.steps).toBe(12);
       expect(useChatStore.getState().currentMessages.length).toBe(before);
       // No status strip is rendered any more; the composer is the signal.
       expect(screen.getByTestId('composer-stop')).toBeTruthy();
     });

  it('agent.progress turn metadata surfaces as a live counter on the status bar', async () => {
    // The 82-step / 55-minute report: the durable lane keeps appending steps
    // while the user sees only "thinking…". The progress frame already knows
    // the tool-loop position ({turn, total_turns}, 1-based) — surface it on
    // the status bar, which lives outside the scroller so it survives
    // scrolling away from the tail without ever covering thread content.
    await setup();
    await submit();
    await sendWs(taskEvent('chat.task.progress', 'running',
                           { steps: 31, last_tool: 'terminal' }));
    await sendWs({ type: 'activity', message: {
      id: 'm-prog', sender: `${PID}.coder`, receiver: 'user',
      topic: 'agent.progress', content: '', msg_type: 'status',
      timestamp: Date.now() / 1000,
      metadata: { project_id: PID, task_id: TASK.id, turn: 3, total_turns: 8 },
    } });
    const row = screen.getByTestId('live-status');
    const scroller = screen.getByTestId('thread-scroll');
    expect(scroller.contains(row)).toBe(false);
    const detail = screen.getByTestId('live-status-detail').textContent || '';
    expect(detail).toContain('step 31');
    expect(detail).toContain('turn 3/8');
    // The counter is live-status state, not a message: nothing was appended.
    expect(useChatStore.getState().liveStatus?.turn).toBe(3);
    expect(useChatStore.getState().currentMessages.length).toBeLessThan(3);
  });

  it('restores a paused task after a refresh, with a way to continue', async () => {
    get.mockImplementation((url: string) => (
      url.includes('/chat/tasks')
        ? Promise.resolve({
            data: { tasks: [{ ...TASK, status: 'paused', steps: 4,
                             reason: 'restart' }] },
          })
        : Promise.resolve({ data: {} })
    ));
    await setup();
    await waitFor(() => expect(useChatStore.getState().activeTaskId).toBe(TASK.id));
    expect(useChatStore.getState().taskStatus).toBe('paused');

    const pill = await screen.findByTestId('bg-tasks-pill');
    // No I18nProvider here, so the catalogue language is the default (en).
    expect(pill.textContent).toMatch(/paused|已暂停/);
    await act(async () => { fireEvent.click(pill); });
    expect(screen.getByTestId('bg-task-resume')).toBeTruthy();
  });

  it('the pill shows only THIS project\'s tasks, not another chat\'s', async () => {
    const foreign = { ...TASK, id: 'ct-foreign', project_id: 'p2',
                      status: 'running' as const, message: '别的对话的任务' };
    get.mockImplementation((url: string) => (
      url.includes('/chat/tasks')
        ? Promise.resolve({ data: {
            tasks: [{ ...TASK, status: 'running' }, foreign],
          } })
        : Promise.resolve({ data: {} })
    ));
    await setup();

    const pill = await screen.findByTestId('bg-tasks-pill');
    await act(async () => { fireEvent.click(pill); });
    const rows = screen.getAllByTestId('bg-task-row');
    expect(rows).toHaveLength(1);
    expect(rows[0].textContent).toContain(TASK.message);
    expect(rows[0].textContent).not.toContain(foreign.message);
  });
});
