/**
 * Keeping the tail of the transcript visible.
 *
 * The user reported, twice in a row, that the reply area still looked
 * "occluded" even after the process panel was flattened into plain lines.
 * Measured on the running app, the cause was not an overlay at all:
 *
 *   scroller.clientHeight   564
 *   scroller.scrollHeight  6384
 *   scroller.scrollTop     5796   ← 24px short of the maximum
 *
 * Two separate gaps, both of them geometry that moved *after* the scroll:
 *
 *   1. the last child's edge was aligned with `scrollIntoView`, which excludes
 *      the scroller's own 24px bottom padding — so the final line sat flush on
 *      the boundary instead of 24px above it;
 *   2. the strips below the thread ("正在思考…" ≈55px, the background-task pill
 *      ≈34px, a two-line composer) are siblings in the same column, so when one
 *      appears the scrollport shrinks and the tail slides under the boundary.
 *      Nothing re-scrolled on that change, so the last lines were genuinely
 *      hidden under the strip — a 58px displacement, not a 24px one.
 *
 * jsdom has no layout: geometry is fabricated on the element, which is what the
 * existing scroll tests do too. The ResizeObserver is stubbed so the callback
 * the component registered can be fired by hand.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, render, screen, waitFor } from '@testing-library/react';
import ChatThread from '../components/ChatThread';
import type { Message } from '../types';

type ROCallback = () => void;

class FakeResizeObserver {
  static instances: FakeResizeObserver[] = [];
  targets: Element[] = [];
  private readonly cb: ROCallback;
  constructor(cb: ROCallback) {
    this.cb = cb;
    FakeResizeObserver.instances.push(this);
  }
  observe(el: Element) { this.targets.push(el); }
  unobserve() {}
  disconnect() {}
  fire() { this.cb(); }
}

const msg = (over: Partial<Message>): Message => ({
  id: Math.random().toString(36).slice(2),
  sender: 'agent', receiver: 'user', topic: 'agent.chat',
  content: '', msg_type: 'text', timestamp: 1, metadata: {},
  ...over,
} as Message);

const question = (text: string) => msg({
  sender: 'user', topic: 'user.message', content: text, timestamp: 100,
});
const call = (tool: string, at: number) => msg({
  sender: 'agent', topic: 'tool.call', content: '', timestamp: at,
  metadata: { tool, turn: 1 },
});
const result = (tool: string, at: number) => msg({
  sender: 'agent', topic: 'tool.result', content: 'ok', timestamp: at,
  metadata: { tool, turn: 1, success: true },
});
const reply = (text: string, at: number) => msg({
  content: text, timestamp: at,
});

/** Fabricate the geometry a real scrollport would have. */
function geometry(el: HTMLElement, scrollHeight: number, clientHeight: number) {
  Object.defineProperty(el, 'scrollHeight', { value: scrollHeight, configurable: true });
  Object.defineProperty(el, 'clientHeight', { value: clientHeight, configurable: true });
}

describe('live tail visibility', () => {
  beforeEach(() => {
    FakeResizeObserver.instances = [];
    vi.stubGlobal('ResizeObserver', FakeResizeObserver);
  });
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  const thread = () => render(
    <ChatThread messages={[
      question('review the project'),
      call('terminal', 101), result('terminal', 102), reply('done', 103),
    ]} />,
  );

  it('scrolls to the true bottom, including the scroller padding', async () => {
    const { rerender } = thread();
    const scroller = screen.getByTestId('thread-scroll');
    // 1200 of content in a 300 viewport. The old code aligned the last child's
    // edge, which lands on 900 and leaves the bottom padding — and the tail —
    // outside the viewport.
    geometry(scroller, 1200, 300);
    rerender(<ChatThread messages={[
      question('review the project'),
      call('terminal', 101), result('terminal', 102), reply('done', 103),
      reply('and one more line', 104),
    ]} />);
    await waitFor(() => expect(scroller.scrollTop).toBe(1200));
  });

  it('re-pins when the scrollport shrinks (status strip / pill appearing)', () => {
    thread();
    const scroller = screen.getByTestId('thread-scroll');
    geometry(scroller, 1000, 300);
    act(() => {
      scroller.scrollTop = 700;             // pinned to the tail
      scroller.dispatchEvent(new Event('scroll'));
    });

    // 55px status strip + 34px task pill appear below the thread: the same
    // content now lives in a shorter box, and the tail falls under the edge.
    geometry(scroller, 1000, 211);
    act(() => { FakeResizeObserver.instances.forEach((ro) => ro.fire()); });

    expect(scroller.scrollTop).toBe(1000);
  });

  it('leaves a reader who scrolled up exactly where they were', () => {
    thread();
    const scroller = screen.getByTestId('thread-scroll');
    geometry(scroller, 1000, 300);
    act(() => {
      scroller.scrollTop = 120;              // reading history, 580px from tail
      scroller.dispatchEvent(new Event('scroll'));
    });

    geometry(scroller, 1000, 211);
    act(() => { FakeResizeObserver.instances.forEach((ro) => ro.fire()); });

    expect(scroller.scrollTop).toBe(120);
    // …and the way back to the tail is offered, not forced.
    expect(screen.getByTestId('jump-to-bottom')).toBeTruthy();
  });
});
