/**
 * Turn grouping is the behaviour the user asked for: "调用工具或者正在思考等等
 * 都可详细展示过程". These tests pin the four things that make it trustworthy:
 *
 *   1. a tool call is paired with its OWN result, so the duration shown is that
 *      call's and not the next one's;
 *   2. a call with no result yet reads as running and claims no duration;
 *   3. the process is part of the transcript — always inline, no header and no
 *      fold (Codex prints one line per action and nothing to open first);
 *   4. a turn that answers more than once keeps every reply, in order.
 */
import { describe, expect, it } from 'vitest';
import { render, screen } from '@testing-library/react';
import ChatThread from '../components/ChatThread';
import type { Message } from '../types';

const msg = (over: Partial<Message>): Message => ({
  id: Math.random().toString(36).slice(2),
  sender: 'agent',
  receiver: 'user',
  topic: 'agent.chat',
  content: '',
  msg_type: 'text',
  timestamp: 1000,
  metadata: {},
  ...over,
} as Message);

const question = (text: string) =>
  msg({ sender: 'user', topic: 'user.message', content: text });

const reply = (text: string) => msg({ topic: 'agent.chat', content: text });

const call = (tool: string, ts: number, args = '{}') => msg({
  topic: 'tool.call',
  content: `Calling ${tool}(${args})`,
  timestamp: ts,
  metadata: { tool, turn: 1, args: JSON.parse(args) },
});

const result = (tool: string, ts: number, body = 'ok') => msg({
  topic: 'tool.result',
  content: body,
  timestamp: ts,
  metadata: { tool, turn: 1 },
});

/** `Calling x({...})` is a call; there is nothing to unfold to see it. */

describe('ChatThread turn grouping', () => {
  it('puts the process between the question and the answer', () => {
    const { container } = render(
      <ChatThread messages={[
        question('do it'),
        call('file_read', 1001),
        result('file_read', 1004),
        reply('done'),
      ]} />,
    );
    const turns = container.querySelectorAll('[data-testid="chat-turn"]');
    expect(turns.length).toBe(1);
    expect(screen.getByTestId('process-block')).toBeTruthy();
    expect(turns[0].textContent).toContain('do it');
    expect(turns[0].textContent).toContain('done');
  });

  it('shows the tool name, its outcome and its own duration', () => {
    const { container } = render(
      <ChatThread messages={[
        question('do it'),
        call('file_read', 1001),
        result('file_read', 1004),
        reply('done'),
      ]} />,
    );
    const step = screen.getAllByTestId('process-step')[0];
    expect(step.textContent).toContain('Read file');
    // 1004 - 1001 = 3s
    expect(step.textContent).toContain('3.0s');
  });

  it('pairs each result with its own call when the same tool repeats', () => {
    const { container } = render(
      <ChatThread messages={[
        question('do it twice'),
        call('grep', 1000),
        result('grep', 1001),
        call('grep', 1005),
        result('grep', 1010),
        reply('done'),
      ]} />,
    );
    const steps = screen.getAllByTestId('process-step');
    expect(steps.length).toBe(2);
    expect(steps[0].textContent).toContain('1.0s');
    expect(steps[1].textContent).toContain('5.0s');
  });

  it('shows the activity inline with no header to open first', () => {
    const { container } = render(
      <ChatThread messages={[question('go'), call('slow_tool', 1000)]} />,
    );
    // Codex-style transcript: the steps ARE part of the answer's context, so
    // they are on screen without a click — and there is no header to click.
    expect(container.querySelector('[data-testid="process-toggle"]')).toBeNull();
    const step = screen.getAllByTestId('process-step')[0];
    expect(step.textContent).toContain('slow_tool');
    // No duration may be claimed for a call that has not returned.
    expect(step.textContent).not.toMatch(/\d+\.\d+s/);
    expect(step.textContent).toMatch(/running|进行中/i);
  });

  it('settles a call whose result never arrives once the task is over', () => {
    // The reported bug: the task finished, and one "执行命令" row kept saying
    // "进行中" forever. No result is coming, so the row must stop claiming to
    // be running without pretending the call succeeded or failed.
    render(
      <ChatThread messages={[
        question('go'),
        call('slow_tool', 1000),
        msg({ topic: 'chat.task.paused', content: '任务已暂停', timestamp: 1010 }),
      ]} />,
    );
    const step = screen.getAllByTestId('process-step')[0];
    expect(step.getAttribute('data-interrupted')).toBe('true');
    expect(step.getAttribute('data-failed')).toBeNull();
    expect(step.textContent).not.toMatch(/running|进行中/i);
  });

  it('does not settle a call that started after the turn’s last reply', () => {
    // A streamed reply can land before the next tool call of the same turn
    // (the model narrates, then calls a tool). Treating any reply as "the
    // turn is over" would freeze a call that is genuinely still running.
    render(
      <ChatThread messages={[
        question('go'),
        reply('let me check'),
        call('slow_tool', 1010),
      ]} />,
    );
    const step = screen.getAllByTestId('process-step')[0];
    expect(step.getAttribute('data-interrupted')).toBeNull();
    expect(step.textContent).toMatch(/running|进行中/i);
  });

  it('does not show a failed-step count in a summary row', () => {
    const failed = msg({
      topic: 'tool.result', content: 'boom', timestamp: 1002,
      metadata: { tool: 'run_tests', turn: 1, ok: false },
    });
    const { container } = render(
      <ChatThread messages={[
        question('go'),
        call('run_tests', 1001),
        failed,
        reply('I could not run the tests'),
      ]} />,
    );
    // There is no summary row at all any more; the failure is stated on the
    // row that owns it, which is more direct than a count in a header.
    expect(container.querySelector('[data-testid="process-toggle"]')).toBeNull();
    const step = screen.getAllByTestId('process-step')[0];
    expect(step.getAttribute('data-failed')).toBe('true');
    expect(step.textContent).toContain('boom');
  });

  it('treats a non-zero command exit as a result, not a broken tool', () => {
    const nonzero = msg({
      topic: 'tool.result', content: '2 tests failed', timestamp: 1002,
      metadata: { tool: 'terminal', turn: 1, success: false,
                  failure_kind: 'command_nonzero' },
    });
    render(
      <ChatThread messages={[
        question('go'), call('terminal', 1001), nonzero, reply('tests failed'),
      ]} />,
    );
    const step = screen.getAllByTestId('process-step')[0];
    expect(step.getAttribute('data-soft-fail')).toBe('true');
    expect(step.getAttribute('data-failed')).toBeNull();
  });

  it('keeps a finished turn’s activity inline and cannot fold it away', () => {
    const { container } = render(
      <ChatThread messages={[
        question('go'), call('t', 1000), result('t', 1001), reply('done'),
      ]} />,
    );
    expect(container.querySelector('[data-testid="process-toggle"]')).toBeNull();
    expect(screen.getAllByTestId('process-step').length).toBe(1);
    // The run is closed by the worked-for rule, not by a collapsed box.
    expect(screen.getByTestId('turn-footer')).toBeTruthy();
  });

  it('renders a markdown reply as markup, not as literal asterisks', () => {
    const { container } = render(
      <ChatThread messages={[question('q'), reply('**bold** and `code`')]} />,
    );
    expect(container.querySelector('strong')?.textContent).toBe('bold');
    expect(container.querySelector('code')?.textContent).toBe('code');
  });

  it('keeps a message that is neither question, step nor reply visible', () => {
    const { container } = render(
      <ChatThread messages={[
        question('q'),
        msg({ sender: 'reviewer', topic: 'review.result', content: 'looks fine' }),
        reply('done'),
      ]} />,
    );
    expect(container.textContent).toContain('looks fine');
  });

  it('treats a thinking event as a step of the process', () => {
    const { container } = render(
      <ChatThread messages={[
        question('q'),
        msg({ topic: 'agent.thinking', content: 'let me consider', timestamp: 1001 }),
        reply('done'),
      ]} />,
    );
    const step = screen.getAllByTestId('process-step')[0];
    expect(step.textContent).toContain('let me consider');
  });

  it('shows every reply of a turn, in the order the agent produced them', () => {
    const { container } = render(
      <ChatThread messages={[
        question('q'),
        reply('first answer'),
        reply('second answer'),
      ]} />,
    );
    // Both must be present: the second used to be pushed into `others`, which
    // renders *above* the reply, so a turn that answered twice read backwards.
    const bubbles = container.querySelectorAll('[data-testid="assistant-bubble"]');
    expect(bubbles.length).toBe(2);
    expect(bubbles[0].textContent).toContain('first answer');
    expect(bubbles[1].textContent).toContain('second answer');
  });
});

/**
 * A reply is the agent's words, not a letterhead. A name printed above it is
 * noise to skip on every turn, and in a two-agent pipeline it is worse than
 * noise: "审查员" over a paragraph invites the reader to file the text under a
 * person instead of judging it. The verdict is the part that carries meaning,
 * so the verdict stays and the name goes.
 */
describe('ChatThread reply speaker', () => {
  it('prints no role name above an agent reply', () => {
    render(<ChatThread messages={[question('hi'), reply('hello')]} />);
    expect(screen.queryByText('Kairos')).toBeNull();
  });

  it('prints no role name above a reviewer reply, and keeps the verdict', () => {
    render(
      <ChatThread messages={[
        question('hi'),
        msg({ sender: 'reviewer', topic: 'review.result', content: 'looks fine',
              metadata: { score: 92, approve: true } }),
      ]} />,
    );
    expect(screen.queryByText('审查员')).toBeNull();
    expect(screen.queryByText('Reviewer')).toBeNull();
    // What has to survive is the judgement, not the badge: no name, still a score.
    expect(screen.getByText(/92/)).toBeTruthy();
    expect(screen.getByText('looks fine')).toBeTruthy();
  });

  it('leaves no role name anywhere in a mixed thread', () => {
    const { container } = render(
      <ChatThread messages={[
        question('q'),
        msg({ topic: 'agent.thinking', content: 'let me consider', timestamp: 1001 }),
        call('read_file', 1002),
        result('read_file', 1005),
        // A reply tagged with a stage id: the header slot must not print it.
        msg({ topic: 'coder.summary', content: 'done' }),
        msg({ sender: 'reviewer', topic: 'review.result', content: 'ok',
              metadata: { score: 80 } }),
      ]} />,
    );
    const text = container.textContent || '';
    for (const name of ['Kairos', '审查员', 'Reviewer', 'Coder', '编码者']) {
      expect(text).not.toContain(name);
    }
    // Nor the pipeline's internal stage ids: /trace is where attribution lives,
    // and a reply that announces its own stage is the same complaint in a rawer
    // form. Step rows keep theirs — "which step is this" is a real question there.
    expect(text).not.toContain('coder.summary');
    expect(text).not.toContain('review.result');
    expect(text).toContain('done');
  });
});
