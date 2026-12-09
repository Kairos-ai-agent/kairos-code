/**
 * R38.8 — the chat thread shows the agent's process, and keeps it.
 * R38.13 — the process now belongs to a *turn*: the rows for one question, its
 * tool calls and their results live together, so "what did it do to answer
 * this?" is a single question with a single answer.
 *
 *  1. an ``agent.thinking`` event is a step in that block, not a reply;
 *  2. a tool call and its result are ONE step (the result is that call's, not a
 *     second event), and a long result stays behind a click;
 *  3. a status row reports what the agent is doing right now.
 *
 * The rows are always rendered — there is no fold to open first since the
 * transcript went Codex-shaped (a header above the activity was the last piece
 * of chat-app chrome in it).
 *
 * The persistence half (the topics surviving a refresh) is backend-side and
 * covered by tests/test_chat_topics.py.
 */
import { describe, it, expect, beforeEach, vi } from 'vitest';
import { render, screen, act, fireEvent } from '@testing-library/react';
import React from 'react';

// Mock the theme hook so the component doesn't depend on the real antd provider.
vi.mock('../hooks/useThemeTokens', () => ({
  useThemeTokens: () => ({
    brand: '#1677ff', border: '#d9d9d9',
    labelPrimary: '#000', labelSecondary: '#666', labelTertiary: '#999',
    bgLay1: '#fafafa', bgElevated: '#fff',
    agentBubble: '#fff', agentBubbleBorder: '#eee',
    toolBubble: '#f6f6f6', userBubble: '#f0f0f0',
  }),
}));

import ChatThread from '../components/ChatThread';
import { useChatStore } from '../stores/chatStore';
import type { Message } from '../types';

let seq = 0;
const msg = (over: Partial<Message>): Message => ({
  id: `m${++seq}`, sender: 'agent', receiver: 'user', topic: 'agent.chat',
  content: '', msg_type: 'text', timestamp: 1700000000, metadata: {},
  ...over,
});

const steps = (container: HTMLElement) =>
  Array.from(container.querySelectorAll('[data-testid="process-step"]'));

describe('chat process display (R38.8)', () => {
  beforeEach(() => {
    useChatStore.setState({
      liveStatus: null,
      activeTaskId: null,
      taskStatus: '',
      taskProgress: { steps: 0, last_tool: '', elapsed_s: 0, reason: '' },
      liveActivityAt: 0,
    });
  });

  it('renders agent.thinking as a step in the process, not as a reply', () => {
    const { container } = render(<ChatThread messages={[msg({
      topic: 'agent.thinking',
      content: 'Let me look at the failing test first.',
    })]} />);
    expect(container.querySelector('[data-testid="process-block"]')).toBeTruthy();
    expect(steps(container)).toHaveLength(1);
    // The headline drops the trailing period; the full text stays in the
    // expandable body one click away.
    expect(screen.getByText('Let me look at the failing test first')).toBeTruthy();
    // An ordinary assistant reply would carry the avatar label; a thinking row
    // must not, or the reasoning reads as an answer.
    expect(screen.queryByText('Kairos')).toBeNull();
  });

  it('pairs a tool call with its own result, and keeps a long result behind a click', () => {
    const { container } = render(<ChatThread messages={[
      msg({ topic: 'tool.call', metadata: { tool: 'file_read', turn: 1 },
            content: 'Calling file_read({"path":"a.py"})' }),
      msg({ topic: 'tool.result', metadata: { tool: 'file_read', turn: 1 },
            timestamp: 1700000001, content: 'x'.repeat(420) }),
    ]} />);
    // One step, not two: the result belongs to the call and must not be
    // mistaken for an event of its own.
    expect(steps(container)).toHaveLength(1);
    // The tool identifier renders as its natural-language label (en test env);
    // the argument line is the readable value (the path), not a JSON blob.
    expect(screen.getByText('Read file')).toBeTruthy();
    expect(screen.getByText('a.py')).toBeTruthy();
    expect(screen.queryByText('{"path":"a.py"}')).toBeNull();
    // The four-hundredth character of a file read is not worth the room.
    const body = screen.queryByText('x'.repeat(420));
    expect(body).toBeNull();
    // ...but it is one click away.
    fireEvent.click(screen.getByText('Read file'));
    expect(screen.getByText('x'.repeat(420))).toBeTruthy();
  });

  it('shows WHY an empty-argument call failed instead of a bare {}', () => {
    // The model sent terminal({}) three times; the tool rejected each with a
    // clear reason. The row must show that reason — a naked `{}` was the
    // "一堆符号" the user could not read.
    const { container } = render(<ChatThread messages={[
      msg({ topic: 'tool.call', metadata: { tool: 'terminal', turn: 1 },
            content: 'Calling terminal({})' }),
      msg({ topic: 'tool.result', metadata: { tool: 'terminal', turn: 1, ok: false },
            timestamp: 1700000001,
            content: 'terminal: terminal requires a non-empty \'command\' argument. '
              + 'Re-issue the call as {"command": "..."}.' }),
    ]} />);
    const row = steps(container)[0];
    expect(row.getAttribute('data-failed')).toBe('true');
    const detail = screen.getByTestId('step-detail').textContent || '';
    expect(detail).toContain('requires a non-empty');
    expect(detail).not.toContain('{');
    expect(detail).not.toContain('Re-issue');
  });

  it('shows a short first-clause headline for a thinking step', () => {
    const { container } = render(<ChatThread messages={[msg({
      topic: 'agent.thinking',
      content: 'Web UI (:7860) + ComfyUI 引擎 (:8188) 的架构 - e2e 测试 PASS，'
        + '27 分钟含音频生成 - git 已 init，4 笔提交',
    })]} />);
    const detail = screen.getByTestId('step-detail').textContent || '';
    expect(detail).toBe('Web UI (:7860) + ComfyUI 引擎 (:8188) 的架构');
    expect(screen.queryByText(/e2e 测试 PASS/)).toBeNull();
  });

  it('shows a live status row while a tool runs, and nothing when idle', () => {
    render(<ChatThread messages={[msg({ content: 'hi' })]} />);
    // steps: 0 with no in-flight call and no live status — still no row.
    expect(screen.queryByTestId('live-status')).toBeNull();

    act(() => {
      useChatStore.setState({ liveStatus: { kind: 'tool', detail: 'read_file' } });
    });
    expect(screen.getByTestId('live-status').textContent).toContain('read_file');

    act(() => { useChatStore.setState({ liveStatus: null }); });
    expect(screen.queryByTestId('live-status')).toBeNull();
  });

  // D-3: step 0 is not "idle" when a model call is already in flight. The
  // first progress frame of a turn can carry `live` before any step has
  // completed; `tracking` alone (steps > 0) used to hide the row exactly when
  // the user is waiting on the very first token.
  it('shows a live status row at step 0 when a call is already in flight', () => {
    useChatStore.setState({
      activeTaskId: 'ct-step0',
      taskStatus: 'running',
      taskProgress: {
        steps: 0, last_tool: '', elapsed_s: 0, reason: '',
        live: {
          provider: 'openai', model: 'gpt-4o', lane: 'task',
          kind: 'stream', phase: 'waiting_first_token',
          elapsed_s: 3, phase_s: 3, silent_s: 3, chunks: 0, chars: 0,
        },
        live_at: Date.now(),
      },
      liveStatus: null,
      liveActivityAt: 0,
    });
    render(<ChatThread messages={[msg({ content: 'hi' })]} />);
    expect(screen.getByTestId('live-status')).toBeTruthy();
  });

  // A long task is mostly silence: each step is one model call, and between
  // two calls nothing at all is published. Before this, the row was driven
  // purely by `agent.*` events, so those gaps rendered as an empty screen —
  // "it hung" was a reasonable reading. `taskProgress` was already arriving;
  // it just was not displayed.
  it('reports step / last tool / elapsed for a running task with no live event',
    () => {
      useChatStore.setState({
        activeTaskId: 'ct-1',
        taskStatus: 'running',
        taskProgress: { steps: 18, last_tool: 'file_read', elapsed_s: 200, reason: '' },
        liveStatus: null,
        liveActivityAt: Date.now() - 30_000,
      });
      render(<ChatThread messages={[msg({ content: 'hi' })]} />);
      const detail = screen.getByTestId('live-status-detail').textContent || '';
      expect(detail).toContain('18');
      expect(detail).toContain('Read file');
      // 200s of work + 30s of silence since the last progress stamp: the clock
      // must keep moving through the gap instead of freezing at the stamp.
      expect(detail).toContain('3m5');
      // Silence is called out explicitly once it outlives ordinary latency.
      expect(detail).toMatch(/3\d/);
    });

  it('warns once the silence exceeds the stall guard, and never for a task that ended',
    () => {
      useChatStore.setState({
        activeTaskId: 'ct-2',
        taskStatus: 'running',
        taskProgress: { steps: 7, last_tool: 'grep', elapsed_s: 60, reason: '' },
        liveStatus: null,
        liveActivityAt: Date.now() - 130_000,
      });
      const { unmount } = render(<ChatThread messages={[msg({ content: 'hi' })]} />);
      expect(screen.getByTestId('live-status-slow-hint')).toBeTruthy();
      unmount();

      // A finished/paused task is not "running slowly" — it must not keep a
      // spinner on screen just because its progress snapshot is still around.
      useChatStore.setState({ taskStatus: 'succeeded' });
      render(<ChatThread messages={[msg({ content: 'hi' })]} />);
      expect(screen.queryByTestId('live-status')).toBeNull();
    });

  // The question that started all of this: "又卡住了，但不知道卡在哪里".
  // A task waiting on a provider emits no events at all, so the row could only
  // ever say "step 31 · last write_todos" — true of healthy work too. The
  // backend now publishes the in-flight call; this is where it surfaces.
  it('names the model call it is waiting on, ahead of the step count', () => {
    useChatStore.setState({
      activeTaskId: 'ct-3',
      taskStatus: 'running',
      taskProgress: {
        steps: 31, last_tool: 'write_todos', elapsed_s: 1200, reason: '',
        live: {
          provider: 'openai', model: 'step-5-preview', lane: 'task',
          kind: 'stream', phase: 'waiting_first_token',
          elapsed_s: 660, phase_s: 660, silent_s: 660, chunks: 0, chars: 0,
        },
        // Arrived a minute ago: the row must keep counting from there, or the
        // number freezes exactly when the user starts wondering.
        live_at: Date.now() - 60_000,
      },
      liveStatus: null,
      liveActivityAt: Date.now() - 60_000,
    });
    render(<ChatThread messages={[msg({ content: 'hi' })]} />);
    const detail = screen.getByTestId('live-status-detail').textContent || '';
    expect(detail).toContain('step-5-preview');
    expect(detail).toMatch(/12m\d\ds/);
    // The step count is still reported — the wait is added, not substituted.
    expect(detail).toContain('31');
  });
});

describe('process rows speak task language, failures can recover', () => {
  beforeEach(() => {
    useChatStore.setState({
      liveStatus: null,
      activeTaskId: null,
      taskStatus: '',
      taskProgress: { steps: 0, last_tool: '', elapsed_s: 0, reason: '' },
      liveActivityAt: 0,
    });
  });

  it('renders unknown / MCP tool names as themselves, untranslated', () => {
    // A label we cannot translate must not be invented: identifiers outside
    // the built-in map (MCP tools, future tools) fall back to the raw name.
    const { container } = render(<ChatThread messages={[
      msg({ topic: 'tool.call', metadata: { tool: 'mcp__maps__geocode', turn: 1 },
            content: 'Calling mcp__maps__geocode({...})' }),
      msg({ topic: 'tool.result', metadata: { tool: 'mcp__maps__geocode', turn: 1 },
            timestamp: 1700000001, content: 'ok' }),
    ]} />);
    expect(screen.getByText('mcp__maps__geocode')).toBeTruthy();
    expect(screen.queryByText('Read file')).toBeNull();
  });

  it('marks a failed call recovered once the same tool later succeeds', () => {
    // One failed webfetch followed by a successful retry must not read as a
    // broken task: the failed row keeps its red record AND carries a
    // "recovered" badge — failure history, healed outcome.
    const { container } = render(<ChatThread messages={[
      msg({ topic: 'tool.call', metadata: { tool: 'webfetch', turn: 1 },
            content: 'Calling webfetch(url)' }),
      msg({ topic: 'tool.result', metadata: { tool: 'webfetch', turn: 1, ok: false },
            timestamp: 1700000001, content: 'timeout' }),
      msg({ topic: 'tool.call', metadata: { tool: 'webfetch', turn: 2 },
            content: 'Calling webfetch(mirror)' }),
      msg({ topic: 'tool.result', metadata: { tool: 'webfetch', turn: 2 },
            timestamp: 1700000003, content: 'fine' }),
    ]} />);
    const rows = steps(container);
    expect(rows).toHaveLength(2);
    expect(rows[0].getAttribute('data-failed')).toBe('true');
    expect(rows[0].getAttribute('data-recovered')).toBe('true');
    expect(rows[0].querySelector('[data-testid="step-recovered"]')?.textContent)
      .toBe('recovered');
    // The healing call itself is an ordinary success.
    expect(rows[1].getAttribute('data-failed')).toBeNull();
    expect(rows[1].getAttribute('data-recovered')).toBeNull();
  });

  it('never shows the recovered badge when the failure was the last word', () => {
    const { container } = render(<ChatThread messages={[
      msg({ topic: 'tool.call', metadata: { tool: 'webfetch', turn: 1 },
            content: 'Calling webfetch(url)' }),
      msg({ topic: 'tool.result', metadata: { tool: 'webfetch', turn: 1, ok: false },
            timestamp: 1700000001, content: 'timeout' }),
    ]} />);
    const row = steps(container)[0];
    expect(row.getAttribute('data-failed')).toBe('true');
    expect(row.getAttribute('data-recovered')).toBeNull();
    expect(row.querySelector('[data-testid="step-recovered"]')).toBeNull();
  });

  it('does not treat a later success of a DIFFERENT tool as a recovery', () => {
    const { container } = render(<ChatThread messages={[
      msg({ topic: 'tool.call', metadata: { tool: 'webfetch', turn: 1 },
            content: 'Calling webfetch(url)' }),
      msg({ topic: 'tool.result', metadata: { tool: 'webfetch', turn: 1, ok: false },
            timestamp: 1700000001, content: 'timeout' }),
      msg({ topic: 'tool.call', metadata: { tool: 'websearch', turn: 2 },
            content: 'Calling websearch(q)' }),
      msg({ topic: 'tool.result', metadata: { tool: 'websearch', turn: 2 },
            timestamp: 1700000003, content: 'fine' }),
    ]} />);
    expect(steps(container)[0].getAttribute('data-recovered')).toBeNull();
  });
});
