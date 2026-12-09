/**
 * The transcript's STRUCTURE, not its pixels.
 *
 * Kairos used to render a chat-app conversation: the user's question was a
 * right-aligned rounded bubble, the answer was a bordered card with an avatar
 * row, and the tool activity was hidden inside a collapsed box — so the thread
 * read as "question … closed box … answer", with nothing showing how the
 * answer was reached. The redesign follows a terminal agent's transcript:
 *
 *   › question
 *   • one action per line — verb, target, duration; raw output one click away
 *   answer body (flat, full width, per-block streaming; code folded)
 *   ─── worked for 5.0s · 1 step ───
 *
 * There is deliberately NO header row above the activity: Codex prints the
 * actions as lines of the transcript, not as a titled panel the reader has to
 * open. These tests pin the four structural facts that make that shape real,
 * because every one of them can silently regress back into bubbles without any
 * other test noticing.
 */
import React from 'react';
import { describe, expect, it } from 'vitest';
import { fireEvent, render, screen } from '@testing-library/react';

import ChatThread from '../components/ChatThread';
import type { Message } from '../types';

let seq = 0;
const msg = (over: Partial<Message>): Message => ({
  id: `s${++seq}`, sender: 'agent', receiver: 'user', topic: 'agent.chat',
  content: '', msg_type: 'text', timestamp: 1000, metadata: {},
  ...over,
});

const question = (text: string, ts = 100) =>
  msg({ sender: 'user', receiver: 'agent', topic: 'chat.ask', content: text, timestamp: ts });

const call = (tool: string, ts: number, args = '{}') =>
  msg({ topic: 'tool.call', timestamp: ts, content: `Calling ${tool}(${args})`,
        metadata: { tool, turn: 1, args: JSON.parse(args) } });

const result = (tool: string, ts: number, body = 'ok') =>
  msg({ topic: 'tool.result', timestamp: ts, content: body,
        metadata: { tool, turn: 1, success: true } });

const reply = (text: string, ts = 110) =>
  msg({ topic: 'agent.chat', content: text, timestamp: ts });

const thread = (messages: Message[]) => render(<ChatThread messages={messages} />);

describe('transcript structure (one column, role carried by alignment)', () => {
  it('pushes the question to the right edge and leaves the answer flush left', () => {
    thread([question('review this repo'), reply('done')]);
    const prompt = screen.getByTestId('user-prompt');
    expect(prompt.textContent).toContain('review this repo');
    // The prompt row is a flex row with `justify-content: flex-end`; this is
    // the contract that replaced the earlier flat left-aligned echo. If the
    // alignment is ever dropped, the transcript loses the only cue that says
    // which blocks are the user's.
    expect(prompt.getAttribute('style') || '').toContain('flex-end');
    // The answer must stay where it was: left, full width.
    const answer = screen.getByTestId('assistant-bubble');
    expect(answer.getAttribute('style') || '').not.toContain('flex-end');
  });

  it('keeps the activity list inline instead of folding it into a closed box', () => {
    const { container } = thread([
      question('review this repo'),
      call('grep', 101, '{"pattern":"while True"}'),
      result('grep', 104, 'a.py:12\nb.py:44'),
      reply('two hits'),
    ]);
    // Nothing to unfold: the rows are rendered, and there is no header.
    expect(container.querySelector('[data-testid="process-toggle"]')).toBeNull();
    expect(screen.getAllByTestId('process-step').length).toBe(1);
    // The activity sits BETWEEN the question and the answer, in DOM order —
    // that ordering is the whole point of the redesign.
    const turns = container.querySelectorAll('[data-testid="chat-turn"]');
    expect(turns.length).toBe(1);
    const order = Array.from(turns[0].querySelectorAll(
      '[data-testid="user-prompt"], [data-testid="process-block"], [data-testid="assistant-bubble"]',
    )).map((el) => el.getAttribute('data-testid'));
    expect(order).toEqual(['user-prompt', 'process-block', 'assistant-bubble']);
  });

  it('keeps raw output OFF the timeline; one click opens the full body', () => {
    const body = ['first line of output', 'second line', 'third line'].join('\n');
    thread([
      question('run it'),
      call('terminal', 101, '{"command":"ls"}'),
      result('terminal', 104, body),
      reply('done'),
    ]);
    // The timeline carries the summary only — not a byte of the raw output.
    expect(screen.queryByText(/first line of output/)).toBeNull();
    expect(screen.queryByText(/third line/)).toBeNull();
    // The single hint that output exists.
    expect(screen.getByTestId('step-view-output')).toBeTruthy();
    // ...and one click on it opens the full output.
    fireEvent.click(screen.getByTestId('step-view-output'));
    expect(screen.getByText(/third line/)).toBeTruthy();
  });

  it('folds a fenced code block of the reply off the timeline', () => {
    thread([
      question('explain'),
      reply('The loop is fine.\n\n```python\nwhile True:\n    tick()\n```\n\nAdd a stop condition.'),
    ]);
    // The prose renders; the code lives ONLY inside the collapsed fold.
    expect(screen.getByText(/The loop is fine/)).toBeTruthy();
    const fold = screen.getByTestId('reply-code-fold');
    expect((fold as HTMLDetailsElement).open).toBe(false);
    expect(fold.textContent).toContain('View code');
    expect(fold.textContent).toContain('while True');
    // One click reveals the code.
    fireEvent.click(fold.querySelector('summary') as HTMLElement);
    expect((fold as HTMLDetailsElement).open).toBe(true);
  });

  it('shows an inline thinking row while the stream is still reasoning, and a cursor once prose starts', () => {
    const HEAD = 'start-of-reasoning ' + 'x'.repeat(200);
    const TAIL = 'watchdog loop exit condition';
    const { rerender } = thread([
      question('go'),
      msg({ topic: 'stream.chunk', timestamp: 101,
            content: `<think>${HEAD}${TAIL}` }),
    ]);
    // The reasoning phase is NOT a blank screen: the tail rolls in place.
    const inline = screen.getByTestId('inline-thinking');
    expect(inline.textContent).toContain(TAIL);
    expect(inline.textContent).not.toContain('start-of-reasoning');
    // No cursor yet — the answer has not started.
    expect(screen.queryByTestId('stream-cursor')).toBeNull();

    rerender(<ChatThread messages={[
      question('go'),
      msg({ topic: 'stream.chunk', timestamp: 102,
            content: '<think>reasoning</think> The loop is fine.' }),
    ]} />);
    // The thinking folded into the collapsed details, prose + cursor now show.
    expect(screen.queryByTestId('inline-thinking')).toBeNull();
    expect(screen.getByTestId('think-block')).toBeTruthy();
    expect(screen.getByText(/The loop is fine/)).toBeTruthy();
    expect(screen.getByTestId('stream-cursor')).toBeTruthy();
  });

  it('closes the turn with a worked-for rule carrying time and steps', () => {
    thread([
      question('review this repo', 100),
      call('grep', 101),
      result('grep', 104),
      reply('two hits', 105),
      msg({ topic: 'agent.chat', content: '', timestamp: 105,
            metadata: { usage: { total_tokens: 1234 } } }),
    ]);
    const footer = screen.getByTestId('turn-footer');
    const text = footer.textContent || '';
    expect(text).toContain('Worked for');
    expect(text).toContain('5.0s');
    expect(text).toContain('1 step');
    // Token accounting is a billing number, not a reading aid: it belongs in
    // the cost panel, not on the one line that closes a run.
    expect(text).not.toContain('1,234');
  });

  it('prints no footer for a turn that is still running', () => {
    thread([question('go'), call('slow_tool', 100)]);
    expect(screen.queryByTestId('turn-footer')).toBeNull();
  });

  it('dates a turn with a real timestamp; fixture stamps print no date', () => {
    // A real epoch-second stamp (2026-11-19 16:17 local, TZ-independent:
    // the formatted string is built from the stamp's own date parts).
    const real = new Date('2026-11-19T16:17:00');
    const ts = Math.floor(real.getTime() / 1000);
    thread([question('weixin ping', ts), reply('pong', ts + 5)]);
    expect(screen.getByTestId('turn-footer').textContent).toContain('2026-11-19');
    expect(screen.getByTestId('turn-footer').textContent).toContain('16:17');
  });

  it('omits the date for fixture stamps below real epoch range', () => {
    thread([question('go', 100), reply('done', 105)]);
    const text = screen.getByTestId('turn-footer').textContent || '';
    // Test fixtures use tiny second counts; a 1970 date would be noise.
    expect(text).not.toContain('1970');
    expect(text).not.toContain('2026-11-19');
  });
});
