/**
 * Two user-reported gaps, pinned here.
 *
 *   1. A sub-agent (``spawn_subagent``) was a line in the tool list like any
 *      other, so neither "it is running" nor "it has finished" was visible. It
 *      now gets its own card: the delegated task, a clock that ticks while the
 *      child works, an unmistakable finished/failed state, and the
 *      background-handle case.
 *   2. The model's streaming reasoning was either dumped whole or not shown at
 *      all. It is now a single, left-clipped line that follows the tail of the
 *      stream and folds away the moment the answer starts.
 */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, screen, act } from '@testing-library/react';
import React from 'react';

// The component reads colors from this hook; stub it so no antd provider is
// needed (same shape as the other chat-thread tests).
vi.mock('../hooks/useThemeTokens', () => ({
  useThemeTokens: () => ({
    brand: '#1677ff', border: '#d9d9d9',
    labelPrimary: '#000', labelSecondary: '#666', labelTertiary: '#999',
    bgLay1: '#fafafa', bgElevated: '#fff', bgBase: '#ffffff',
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
  content: '', msg_type: 'text', timestamp: 1000, metadata: {},
  ...over,
});

const question = (text: string) =>
  msg({ sender: 'user', topic: 'user.message', content: text });

const reply = (text: string) => msg({ topic: 'agent.chat', content: text });

const spawnCall = (ts: number, args: Record<string, unknown>) => msg({
  topic: 'tool.call', timestamp: ts,
  content: `Calling spawn_subagent(${JSON.stringify(args)})`,
  metadata: { tool: 'spawn_subagent', turn: 1 },
});

const spawnResult = (ts: number, body: string, success = true) => msg({
  topic: 'tool.result', timestamp: ts, content: body,
  metadata: { tool: 'spawn_subagent', turn: 1, success },
});

const cards = () =>
  Array.from(document.querySelectorAll('[data-testid="subagent-card"]')) as HTMLElement[];
const part = (card: HTMLElement, testid: string) =>
  card.querySelector(`[data-testid="${testid}"]`) as HTMLElement | null;

describe('sub-agent visibility', () => {
  beforeEach(() => { act(() => { useChatStore.setState({ liveStatus: null }); }); });

  it('shows a running card with the delegated task, then a visible "done"', () => {
    const task = 'explore the repo for dead code and report the file paths';
    const { rerender } = render(
      <ChatThread messages={[question('go'), spawnCall(1000, { task })]} />,
    );

    let card = cards()[0];
    expect(card).toBeTruthy();
    // Running is a state of its own, not "a row with no duration".
    expect(card.getAttribute('data-state')).toBe('running');
    expect(part(card, 'subagent-state')!.textContent).toContain('Running');
    expect(part(card, 'subagent-task')!.textContent).toBe(task);
    expect(part(card, 'subagent-elapsed')!.textContent).toContain('elapsed');

    rerender(
      <ChatThread messages={[
        question('go'),
        spawnCall(1000, { task }),
        spawnResult(1004, 'Found 3 unused modules: a.py, b.py, c.py'),
        reply('done'),
      ]} />,
    );

    card = cards()[0];
    // The turn is over and the activity stays inline — there is no header to
    // unfold. The card is inside that list either way: "did the sub-agent
    // finish?" must never need a click.
    expect(screen.getByTestId('process-block')).toBeTruthy();
    expect(card.getAttribute('data-state')).toBe('done');
    expect(part(card, 'subagent-state')!.textContent).toContain('Done');
    // 1004 - 1000 = 4s frozen on the card.
    expect(part(card, 'subagent-elapsed')!.textContent).toContain('4');
    // The report is one click away.
    expect(part(card, 'subagent-report')).toBeTruthy();
    // And it is NOT also a row in the ordinary tool list.
    expect(screen.queryAllByTestId('process-step').length).toBe(0);
  });

  it('renders subagent_status / subagent_result as their own cards too', () => {
    render(
      <ChatThread messages={[
        question('go'),
        msg({ topic: 'tool.call', timestamp: 1000,
              content: 'Calling subagent_status({"handle":"h-abc123"})',
              metadata: { tool: 'subagent_status', turn: 1 } }),
        msg({ topic: 'tool.result', timestamp: 1001,
              content: 'handle: h-abc123\nstatus: completed\nfinished: yes',
              metadata: { tool: 'subagent_status', turn: 1, success: true } }),
      ]} />,
    );
    const card = cards()[0];
    expect(card.getAttribute('data-state')).toBe('done');
    expect(part(card, 'subagent-state')!.textContent).toContain('Done');
    expect(part(card, 'subagent-handle')!.textContent).toContain('h-abc123');
    expect(screen.queryAllByTestId('process-step').length).toBe(0);
  });

  it('marks a failed sub-agent and shows the reason', () => {
    render(
      <ChatThread messages={[
        question('go'),
        spawnCall(1000, { task: 'something' }),
        spawnResult(1002, 'spawn_subagent: subagent crashed: boom', false),
      ]} />,
    );
    const card = cards()[0];
    expect(card.getAttribute('data-state')).toBe('failed');
    expect(part(card, 'subagent-state')!.textContent).toContain('Failed');
    expect(part(card, 'subagent-reason')!.textContent).toContain('boom');
  });

  it('shows the background handle and how to collect the result', () => {
    render(
      <ChatThread messages={[
        question('go'),
        spawnCall(1000, { task: 'index the docs', background: true }),
        spawnResult(1001,
          'Sub-agent spawned in background. handle=h-abc123 child=p1.sub_9f. '
          + 'Poll it with the subagent_status tool, then read the report with '
          + 'subagent_result.'),
      ]} />,
    );
    const card = cards()[0];
    // The child keeps running after the spawn returns, so the card stays a
    // background card rather than claiming "done".
    expect(card.getAttribute('data-state')).toBe('background');
    const handle = part(card, 'subagent-handle')!.textContent || '';
    expect(handle).toContain('handle');
    expect(handle).toContain('h-abc123');
    expect(part(card, 'subagent-hint')!.textContent).toContain('subagent_status');
  });

  it('keeps parallel sub-agents on their own rows', () => {
    render(
      <ChatThread messages={[
        question('go'),
        spawnCall(1000, { task: 'first task' }),
        spawnCall(1000, { task: 'second task' }),
      ]} />,
    );
    const list = cards();
    expect(list.length).toBe(2);
    expect(part(list[0], 'subagent-task')!.textContent).toBe('first task');
    expect(part(list[1], 'subagent-task')!.textContent).toBe('second task');
  });

  it('ticks the elapsed seconds while it runs', () => {
    vi.useFakeTimers();
    try {
      const started = Date.now() / 1000;
      render(<ChatThread messages={[question('go'), spawnCall(started, { task: 'a' })]} />);
      const before = screen.getByTestId('subagent-elapsed').textContent;
      act(() => { vi.advanceTimersByTime(3000); });
      const after = screen.getByTestId('subagent-elapsed').textContent;
      expect(after).not.toBe(before);
      expect(after).toContain('3');
    } finally {
      vi.useRealTimers();
    }
  });
});

describe('live thinking line', () => {
  const HEAD = 'start-of-reasoning ' + 'x'.repeat(200);
  const TAIL = 'final insight about the bug';
  const streaming = () => msg({
    sender: 'coder', topic: 'stream.chunk', timestamp: 1000,
    content: `<think>${HEAD}${TAIL}`,
  });

  beforeEach(() => { act(() => { useChatStore.setState({ liveStatus: { kind: 'thinking' } }); }); });
  afterEach(() => { act(() => { useChatStore.setState({ liveStatus: null }); }); });

  it('renders exactly one clipped line holding only the tail of the stream', () => {
    render(<ChatThread messages={[question('go'), streaming()]} />);

    expect(screen.getAllByTestId('thinking-line').length).toBe(1);
    const text = screen.getByTestId('thinking-line-text') as HTMLElement;
    expect(text.style.whiteSpace).toBe('nowrap');
    expect(text.style.overflow).toBe('hidden');
    expect(text.textContent).toContain(TAIL);
    expect(text.textContent).not.toContain('start-of-reasoning');
    // Bounded to the last ~140 characters.
    expect((text.textContent || '').length).toBeLessThanOrEqual(140);
    // The blinking marker is there, and it is three dots.
    expect(
      screen.getByTestId('thinking-dots').querySelectorAll('span').length,
    ).toBe(3);
  });

  it('folds away once the answer starts', () => {
    const { rerender } = render(<ChatThread messages={[question('go'), streaming()]} />);
    expect(screen.queryByTestId('thinking-line')).toBeTruthy();

    rerender(<ChatThread messages={[question('go'), msg({
      sender: 'coder', topic: 'stream.chunk', timestamp: 1001,
      content: `<think>${HEAD}${TAIL}</think> here is the actual answer`,
    })]} />);
    expect(screen.queryByTestId('thinking-line')).toBeNull();
    // The generic status row is what remains while that reply streams.
    expect(screen.getByTestId('live-status')).toBeTruthy();
  });

  it('folds away when a tool starts running', () => {
    render(<ChatThread messages={[question('go'), streaming()]} />);
    expect(screen.queryByTestId('thinking-line')).toBeTruthy();

    act(() => {
      useChatStore.setState({ liveStatus: { kind: 'tool', detail: 'read_file' } });
    });
    expect(screen.queryByTestId('thinking-line')).toBeNull();
    expect(screen.getByTestId('live-status').textContent).toContain('read_file');
  });

  it('prefers the agent.thinking tail the backend streams (liveStatus.text)', () => {
    // The backend now publishes the model's hidden reasoning as `agent.thinking`
    // and the chat page parks its tail on ``liveStatus.text``. That is the
    // preferred source, and the line must still be ONE clipped line of tail.
    act(() => {
      useChatStore.setState({
        liveStatus: { kind: 'thinking', text: `${HEAD}${TAIL}` },
      });
    });
    render(<ChatThread messages={[question('go')]} />);

    expect(screen.getAllByTestId('thinking-line').length).toBe(1);
    const text = screen.getByTestId('thinking-line-text') as HTMLElement;
    expect(text.style.whiteSpace).toBe('nowrap');
    expect(text.style.overflow).toBe('hidden');
    expect(text.textContent).toContain(TAIL);
    expect(text.textContent).not.toContain('start-of-reasoning');
    expect((text.textContent || '').length).toBeLessThanOrEqual(140);
  });

  it('does not render a line for a thinking status that carries no text', () => {
    // A bare `{kind:'thinking'}` (no reasoning yet, provider without one) keeps
    // the generic status row — the rolling line needs real text.
    act(() => { useChatStore.setState({ liveStatus: { kind: 'thinking' } }); });
    render(<ChatThread messages={[question('go'), reply('hi')]} />);
    expect(screen.queryByTestId('thinking-line')).toBeNull();
    expect(screen.getByTestId('live-status')).toBeTruthy();
  });

  it('drops the thinking line once the turn is done', () => {
    act(() => { useChatStore.setState({ liveStatus: null }); });
    render(
      <ChatThread messages={[
        question('go'),
        msg({ topic: 'tool.call', timestamp: 1000,
              content: 'Calling read_file({})',
              metadata: { tool: 'read_file', turn: 1 } }),
        msg({ topic: 'tool.result', timestamp: 1001, content: 'ok',
              metadata: { tool: 'read_file', turn: 1, success: true } }),
        reply('done'),
      ]} />,
    );
    expect(screen.queryByTestId('thinking-line')).toBeNull();
    // The finished run is summarised on the closing rule, not in a header.
    expect(screen.getByTestId('turn-footer').textContent).toContain('1 step');
  });
});

describe('live progress: tool-loop turn counter + status bar', () => {
  // The 82-step / 55-minute report: a long run must answer "how far in?"
  // without the user having to sit at the tail of the thread. Two halves:
  // the 1-based turn counter the backend already stamps on agent.progress /
  // tool.call metadata (MAX_TOOL_TURNS per run), and both live rows living
  // outside the scroller as a fixed status bar.
  const HEAD = 'reasoning ' + 'x'.repeat(200);
  const TAIL = 'still reasoning about it';

  beforeEach(() => { act(() => { useChatStore.setState({ liveStatus: null }); }); });
  afterEach(() => { act(() => { useChatStore.setState({ liveStatus: null }); }); });

  it('shows "turn 3/8" beside the reasoning tail', () => {
    act(() => {
      useChatStore.setState({
        liveStatus: { kind: 'thinking', text: `${HEAD}${TAIL}`,
                      turn: 3, totalTurns: 8 },
      });
    });
    render(<ChatThread messages={[question('go')]} />);

    const prefix = screen.getByTestId('thinking-line-turn');
    expect(prefix.textContent).toBe('turn 3/8');
    // Number-aligned: second-by-second text updates must not shift the digits.
    expect(prefix.style.fontVariantNumeric).toBe('tabular-nums');
  });

  it('shows a bare "turn 3" when the run total is unknown', () => {
    act(() => {
      useChatStore.setState({
        liveStatus: { kind: 'thinking', text: TAIL, turn: 3 },
      });
    });
    render(<ChatThread messages={[question('go')]} />);
    expect(screen.getByTestId('thinking-line-turn').textContent).toBe('turn 3');
  });

  it('keeps no prefix when no turn metadata arrived', () => {
    act(() => {
      useChatStore.setState({ liveStatus: { kind: 'thinking', text: TAIL } });
    });
    render(<ChatThread messages={[question('go')]} />);
    expect(screen.queryByTestId('thinking-line-turn')).toBeNull();
  });

  it('renders both live rows outside the scroll container as a status bar', () => {
    // Sticky inside the scroller was tried twice: both times the pinned row
    // overlaid the process fold beneath it whenever the viewport sat above
    // the exact tail — overlaying is simply what sticky does. Outside the
    // scroller that failure mode is geometrically impossible, and the row is
    // visible at every scroll position.
    act(() => {
      useChatStore.setState({
        liveStatus: { kind: 'thinking', text: TAIL, turn: 3, totalTurns: 8 },
      });
    });
    const { rerender } = render(<ChatThread messages={[question('go')]} />);
    const scroller = screen.getByTestId('thread-scroll');
    const line = screen.getByTestId('thinking-line');
    expect(scroller.contains(line)).toBe(false);
    expect(line.style.position).not.toBe('sticky');

    act(() => {
      useChatStore.setState({
        liveStatus: { kind: 'tool', detail: 'terminal', turn: 3, totalTurns: 8 },
      });
    });
    rerender(<ChatThread messages={[question('go')]} />);
    const row = screen.getByTestId('live-status');
    expect(scroller.contains(row)).toBe(false);
    expect(row.style.position).not.toBe('sticky');
    // The generic row carries the counter too — the tool phase of the run is
    // exactly where minutes go silent, so the number must survive there.
    expect(screen.getByTestId('live-status-detail').textContent)
      .toContain('turn 3/8');
  });
});

describe('live status bar vs the process fold', () => {
  const TAIL = 'still reasoning about it';
  // jsdom has no layout engine: fabricate geometry so the scroll position can
  // be driven by scrollTop alone (1000 - scrollTop - 300).
  const fakeScroll = (el: HTMLElement, scrollTop: number) => {
    Object.defineProperty(el, 'scrollHeight', { value: 1000, configurable: true });
    Object.defineProperty(el, 'clientHeight', { value: 300, configurable: true });
    el.scrollTop = scrollTop;
    el.dispatchEvent(new Event('scroll'));
  };

  it('keeps the status row clear of the thread while scrolled up', () => {
    // The twice-reported bug: "正在思考…" / the facts row covered the
    // "过程 · N 步" fold. A sticky row inside the scroller covers whatever
    // sits at the scrollport edge whenever the viewport is above the exact
    // tail. Outside the scroller, no scroll position can put thread content
    // underneath the bar — and the bar stays visible (the 82-step case).
    act(() => {
      useChatStore.setState({
        liveStatus: { kind: 'tool', detail: 'terminal', turn: 3, totalTurns: 8 },
      });
    });
    render(<ChatThread messages={[question('go')]} />);
    const scroller = screen.getByTestId('thread-scroll');
    expect(scroller.contains(screen.getByTestId('live-status'))).toBe(false);

    act(() => { fakeScroll(scroller, 100); });   // 600px above the tail
    const row = screen.getByTestId('live-status');
    expect(row).toBeTruthy();                    // progress never scrolls away
    expect(scroller.contains(row)).toBe(false);  // …and covers nothing
  });

  it('same contract for the thinking line', () => {
    act(() => {
      useChatStore.setState({
        liveStatus: { kind: 'thinking', text: TAIL, turn: 3, totalTurns: 8 },
      });
    });
    render(<ChatThread messages={[question('go')]} />);
    const scroller = screen.getByTestId('thread-scroll');
    expect(scroller.contains(screen.getByTestId('thinking-line'))).toBe(false);

    act(() => { fakeScroll(scroller, 100); });
    const line = screen.getByTestId('thinking-line');
    expect(line).toBeTruthy();
    expect(scroller.contains(line)).toBe(false);
  });
});
