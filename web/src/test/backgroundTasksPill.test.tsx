/**
 * BackgroundTasksPill — the "N 个后台任务运行中" chip above the composer.
 *
 * The pill is the only place a task stays visible after the user switches
 * project, so what matters here is: it appears exactly when something is
 * running, it names the tasks (short, one line), and its × actually reaches
 * the cancel callback for the right task — never a bulk "clear all".
 */
import { describe, it, expect, vi } from 'vitest';
import { render, screen, fireEvent } from '@testing-library/react';
import React from 'react';

import BackgroundTasksPill, { BG_TASKS_PANEL_GAP, columnLiftFor }
  from '../components/BackgroundTasksPill';
import { I18nProvider } from '../i18n';
import type { ChatTask } from '../api/client';

/** The panel's height as jsdom reports it: every element measures 0 by
 *  default, so the lift would always compute to 0 and the measurement path
 *  would never be exercised. Only the panel gets a real number. */
const PANEL_H = 210;
Object.defineProperty(HTMLElement.prototype, 'offsetHeight', {
  configurable: true,
  get(this: HTMLElement) {
    return this.getAttribute?.('data-testid') === 'bg-tasks-panel'
      ? PANEL_H : 0;
  },
});

vi.mock('../hooks/useThemeTokens', () => ({
  useThemeTokens: () => ({
    brand: '#1677ff',
    border: '#d9d9d9',
    labelPrimary: '#000',
    labelSecondary: '#666',
    labelTertiary: '#999',
    bgBase: '#fff',
    bgLay1: '#fafafa',
    bgLay2: '#f0f0f0',
    bgElevated: '#fff',
    success: '#10a37f',
    warning: '#faad14',
    danger: '#ff4d4f',
  }),
}));

const task = (over: Partial<ChatTask> = {}): ChatTask => ({
  id: 'ct-1',
  project_id: 'p1',
  status: 'running',
  message: '把登录页改成深色',
  reply: '',
  error: '',
  steps: 3,
  last_tool: 'edit_file',
  reason: '',
  elapsed_s: 12,
  parent_task_id: '',
  created_at: 1,
  updated_at: 2,
  resumable: false,
  ...over,
});

const renderPill = (tasks: ChatTask[], onCancel = vi.fn(),
                    onResume = vi.fn(), onOpenChange = vi.fn()) => render(
  <I18nProvider lang="zh-CN">
    <BackgroundTasksPill
      tasks={tasks}
      onCancel={onCancel}
      onResume={onResume}
      onOpenChange={onOpenChange}
    />
  </I18nProvider>,
);

describe('BackgroundTasksPill', () => {
  it('renders nothing when no task is running', () => {
    renderPill([]);
    expect(screen.queryByTestId('bg-tasks-pill')).toBeNull();
  });

  it('counts every running task in the label', () => {
    renderPill([
      task({ id: 'ct-1' }),
      task({ id: 'ct-2', status: 'queued', message: '整理依赖' }),
    ]);
    expect(screen.getByTestId('bg-tasks-count').textContent)
      .toBe('2 个后台任务运行中');
  });

  it('lists short names and the owning project when opened', () => {
    renderPill([
      task({ id: 'ct-1', project_id: 'p2', project_name: '官网' }),
      task({ id: 'ct-2', message: 'a'.repeat(60) }),
    ]);

    expect(screen.queryByTestId('bg-task-row')).toBeNull();
    fireEvent.click(screen.getByTestId('bg-tasks-pill'));

    const rows = screen.getAllByTestId('bg-task-row');
    expect(rows).toHaveLength(2);
    expect(rows[0].textContent).toContain('把登录页改成深色');
    expect(rows[0].textContent).toContain('官网');
    // A long request is clipped to one readable line, not dumped whole. The
    // assertion is on the name line, not the row: a live row also carries its
    // step/progress line, and row length is no longer just the name.
    const name = rows[1].querySelector('[data-testid="bg-task-name"]');
    expect(name?.textContent).toContain('…');
    expect(name?.textContent!.length).toBeLessThan(40);
  });

  it('removes exactly the clicked task through onCancel', () => {
    const onCancel = vi.fn();
    renderPill([task({ id: 'ct-1' }), task({ id: 'ct-2', message: '第二个' })],
               onCancel);

    fireEvent.click(screen.getByTestId('bg-tasks-pill'));
    const buttons = screen.getAllByTestId('bg-task-remove');
    expect(buttons).toHaveLength(2);
    fireEvent.click(buttons[1]);

    expect(onCancel).toHaveBeenCalledTimes(1);
    expect(onCancel.mock.calls[0][0].id).toBe('ct-2');
  });

  it('uses the singular wording for a single task', () => {
    renderPill([task()]);
    expect(screen.getByTestId('bg-tasks-count').textContent)
      .toBe('1 个后台任务运行中');
  });

  it('a paused task keeps the pill alive with resume, and a truthful label', () => {
    const onResume = vi.fn();
    renderPill([task({ id: 'ct-9', status: 'paused' })], vi.fn(), onResume);

    // Nothing is running, so claiming "running" would be a lie — but hiding it
    // would strand a task that is waiting on the user.
    expect(screen.getByTestId('bg-tasks-count').textContent)
      .toBe('1 个任务已暂停');

    fireEvent.click(screen.getByTestId('bg-tasks-pill'));
    fireEvent.click(screen.getByTestId('bg-task-resume'));

    expect(onResume).toHaveBeenCalledTimes(1);
    expect(onResume.mock.calls[0][0].id).toBe('ct-9');
  });

  it('mixes running and paused rows without inflating the running count', () => {
    renderPill([
      task({ id: 'ct-1' }),
      task({ id: 'ct-2', status: 'paused', message: '等接口确认' }),
    ]);
    expect(screen.getByTestId('bg-tasks-count').textContent)
      .toBe('1 个后台任务运行中');

    fireEvent.click(screen.getByTestId('bg-tasks-pill'));
    const rows = screen.getAllByTestId('bg-task-row');
    expect(rows).toHaveLength(2);
    expect(screen.getAllByTestId('bg-task-resume')).toHaveLength(1);
  });

  it('says why a restart parked the task instead of a bare "paused"', () => {
    renderPill([
      task({ id: 'ct-1', status: 'paused', reason: 'restart',
             auto_resume_pending: true }),
    ]);
    fireEvent.click(screen.getByTestId('bg-tasks-pill'));
    expect(screen.getByTestId('bg-task-reason').textContent)
      .toBe('应用重启后暂停，正在自动接回');
  });

  it('offers "continue" once restart recovery is spent', () => {
    renderPill([
      task({ id: 'ct-1', status: 'paused', reason: 'restart',
             auto_resume_pending: false }),
    ]);
    fireEvent.click(screen.getByTestId('bg-tasks-pill'));
    expect(screen.getByTestId('bg-task-reason').textContent)
      .toBe('应用重启后暂停，可继续');
  });

  it('explains an idle stop', () => {
    renderPill([task({ id: 'ct-1', status: 'paused', reason: 'idle' })]);
    fireEvent.click(screen.getByTestId('bg-tasks-pill'));
    expect(screen.getByTestId('bg-task-reason').textContent)
      .toBe('长时间无进展，已暂停');
  });

  it('renders no reason line when the pause reason is unknown', () => {
    renderPill([task({ id: 'ct-2', status: 'paused', reason: '' })]);
    fireEvent.click(screen.getByTestId('bg-tasks-pill'));
    expect(screen.queryByTestId('bg-task-reason')).toBeNull();
  });

  it('says a dropped connection will be retried, not that it failed', () => {
    renderPill([
      task({ id: 'ct-1', status: 'paused', reason: 'network',
             auto_resume_pending: true }),
    ]);
    // "paused" is the headline; the row explains why and what happens next.
    expect(screen.getByTestId('bg-tasks-count').textContent)
      .toBe('1 个任务已暂停');
    fireEvent.click(screen.getByTestId('bg-tasks-pill'));
    expect(screen.getByTestId('bg-task-reason').textContent)
      .toBe('连接中断，稍后自动重试');
  });

  it('names a silent model as a stall, not as the user\'s network', () => {
    renderPill([
      task({ id: 'ct-1', status: 'paused', reason: 'network',
             failure_kind: 'timeout', auto_resume_pending: true }),
    ]);
    fireEvent.click(screen.getByTestId('bg-tasks-pill'));
    expect(screen.getByTestId('bg-task-reason').textContent)
      .toBe('模型长时间无响应，稍后自动重试');
  });

  it('keeps a dead task reachable: label, reason and a resume button', () => {
    const onResume = vi.fn();
    renderPill([
      task({ id: 'ct-dead', status: 'failed', message: '继续任务',
             error: '500: Connection error.', resumable: true }),
    ], vi.fn(), onResume);

    // Not "paused": nothing is holding this task, it died. Calling it paused
    // would promise a decision the backend never made.
    expect(screen.getByTestId('bg-tasks-count').textContent)
      .toBe('1 个任务已中断');

    fireEvent.click(screen.getByTestId('bg-tasks-pill'));
    expect(screen.getByTestId('bg-task-reason').textContent)
      .toBe('执行中断，可继续');
    fireEvent.click(screen.getByTestId('bg-task-resume'));
    expect(onResume.mock.calls[0][0].id).toBe('ct-dead');
  });

  it('counts live work ahead of the dead ones in a mixed list', () => {
    renderPill([
      task({ id: 'ct-1' }),
      task({ id: 'ct-2', status: 'failed', message: '断掉的任务' }),
      task({ id: 'ct-3', status: 'failed', message: '另一个断掉的' }),
    ]);
    expect(screen.getByTestId('bg-tasks-count').textContent)
      .toBe('1 个后台任务运行中');

    fireEvent.click(screen.getByTestId('bg-tasks-pill'));
    const rows = screen.getAllByTestId('bg-task-row');
    expect(rows.map((r) => r.getAttribute('data-status')))
      .toEqual(['running', 'failed', 'failed']);
    // Every dead row can be picked back up; the live one cannot.
    expect(screen.getAllByTestId('bg-task-resume')).toHaveLength(2);
  });

  it('a live row says which step it is on, not just that it runs', () => {
    renderPill([task({ id: 'ct-long', steps: 18, last_tool: 'file_read',
                       elapsed_s: 215 })]);
    fireEvent.click(screen.getByTestId('bg-tasks-pill'));
    const progress = screen.getByTestId('bg-task-progress').textContent || '';
    expect(progress).toContain('18');
    // The tool renders as its natural-language label, not the raw identifier.
    // This suite wraps the pill in a zh-CN provider (the thread suites run en).
    expect(progress).not.toContain('file_read');
    expect(progress).toMatch(/Read file|读取文件/);
    expect(progress).toContain('3m35s');
  });

  it('a paused row has no progress line — it is not progressing', () => {
    renderPill([task({ id: 'ct-p', status: 'paused', reason: 'idle' })]);
    fireEvent.click(screen.getByTestId('bg-tasks-pill'));
    expect(screen.queryByTestId('bg-task-progress')).toBeNull();
    expect(screen.getByTestId('bg-task-reason').textContent).toBeTruthy();
  });

  it('names the model call a live row is waiting on', () => {
    // "step 18 · file_read" is equally true of a healthy turn and of a
    // provider that stopped answering; the wait is the missing half.
    renderPill([task({
      id: 'ct-wait', steps: 31, last_tool: 'write_todos', elapsed_s: 1200,
      live: {
        provider: 'openai', model: 'step-5-preview', lane: 'task',
        kind: 'stream', phase: 'waiting_first_token',
        elapsed_s: 660, phase_s: 660, silent_s: 660, chunks: 0, chars: 0,
      },
    })]);
    fireEvent.click(screen.getByTestId('bg-tasks-pill'));
    const progress = screen.getByTestId('bg-task-progress').textContent || '';
    expect(progress).toContain('step-5-preview');
    expect(progress).toContain('11m00s');
    // The step count is still there — the wait is added, not substituted.
    expect(progress).toContain('31');
  });

  it('a paused row keeps what it was waiting on when it stopped', () => {
    renderPill([task({
      id: 'ct-dead', status: 'paused', reason: 'network',
      live: {
        provider: 'openai', model: 'step-5-preview', lane: 'task',
        kind: 'stream', phase: 'waiting_first_token',
        elapsed_s: 660, phase_s: 660, silent_s: 660, chunks: 0, chars: 0,
      },
    })]);
    fireEvent.click(screen.getByTestId('bg-tasks-pill'));
    const wait = screen.getByTestId('bg-task-wait').textContent || '';
    expect(wait).toContain('step-5-preview');
    expect(wait).toContain('11m00s');
  });

  it('shows cumulative LLM spend without pretending there is a cap', () => {
    // 2026-11-12 decision: accounting only. The number must be visible on a
    // long task, and it must never be presented as a remaining budget.
    renderPill([task({
      usage: { cost_usd: 0.42, tokens: 12400, calls: 7 },
    })]);
    fireEvent.click(screen.getByTestId('bg-tasks-pill'));
    const usage = screen.getByTestId('bg-task-usage').textContent || '';
    expect(usage).toContain('$0.42');
    expect(usage).toContain('12.4k tokens');
    expect(usage).not.toContain('预算');
  });

  it('a manual-action failure tells the user to fix something, not retry', () => {
    renderPill([task({
      id: 'ct-auth', status: 'failed', reason: 'failed',
      failure_kind: 'auth', failure_action: 'manual',
    })]);
    fireEvent.click(screen.getByTestId('bg-tasks-pill'));
    const reason = screen.getByTestId('bg-task-reason').textContent || '';
    expect(reason).toContain('需要你处理');
    expect(reason).toContain('密钥');
  });
});

/**
 * Where the panel goes, and what it costs the page.
 *
 * The panel opens DOWNWARD — a menu below its trigger — and the composer below
 * it must stay visible. Those two requirements are only compatible if the page
 * lifts the column above the composer by exactly the panel's height, so the
 * height has to be reported, not guessed.
 */
describe('task panel placement', () => {
  const styleOf = (el: HTMLElement) => el.getAttribute('style') || '';

  it('drops below the pill instead of flipping above it', () => {
    renderPill([task()]);
    fireEvent.click(screen.getByTestId('bg-tasks-pill'));

    const panel = screen.getByTestId('bg-tasks-panel') as HTMLElement;
    const style = styleOf(panel);
    // Anchored under the trigger: `top: calc(100% + gap)` from the pill.
    expect(style).toMatch(/top:\s*calc\(100%\s*\+\s*6px\)/);
    // The previous implementation pinned it above with `bottom: calc(100% …)`,
    // which covered the tail of the reply being read.
    expect(style).not.toContain('bottom:');
  });

  it('reports the measured height so the page can lift by exactly that much', () => {
    const onOpenChange = vi.fn();
    renderPill([task()], vi.fn(), vi.fn(), onOpenChange);

    fireEvent.click(screen.getByTestId('bg-tasks-pill'));

    expect(onOpenChange).toHaveBeenCalledWith(true, PANEL_H);
    // What the page actually applies, gap included, lands the panel's bottom
    // edge on the pill's old bottom edge.
    expect(columnLiftFor(1, true, PANEL_H))
      .toBe(PANEL_H + BG_TASKS_PANEL_GAP);
  });

  it('puts the column back after Escape', () => {
    const onOpenChange = vi.fn();
    renderPill([task()], vi.fn(), vi.fn(), onOpenChange);

    fireEvent.click(screen.getByTestId('bg-tasks-pill'));
    fireEvent.keyDown(document, { key: 'Escape' });

    expect(screen.queryByTestId('bg-tasks-panel')).toBeNull();
    expect(onOpenChange).toHaveBeenLastCalledWith(false, 0);
    expect(columnLiftFor(1, false, PANEL_H)).toBe(0);
  });

  it('puts the column back after a click outside', () => {
    const onOpenChange = vi.fn();
    renderPill([task()], vi.fn(), vi.fn(), onOpenChange);

    fireEvent.click(screen.getByTestId('bg-tasks-pill'));
    fireEvent.mouseDown(document.body);

    expect(screen.queryByTestId('bg-tasks-panel')).toBeNull();
    expect(onOpenChange).toHaveBeenLastCalledWith(false, 0);
  });

  it('never lifts for a closed panel, no tasks, or an unmeasured height', () => {
    expect(columnLiftFor(0, true, PANEL_H)).toBe(0);
    expect(columnLiftFor(1, false, PANEL_H)).toBe(0);
    expect(columnLiftFor(1, true, 0)).toBe(0);
  });
});
