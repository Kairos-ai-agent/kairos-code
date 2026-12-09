/**
 * "The agent answers twice" — one reply must be one bubble.
 *
 * A chat turn reaches the thread by up to three paths at once:
 *
 *   1. ``stream.chunk``  — the live text, collapsed into ONE bubble;
 *   2. ``agent.chat``    — the final reply the answering lane publishes on the
 *      bus (the Coder's ``<project>.coder``, the general lane's
 *      ``<project>.skeleton``);
 *   3. the ``POST /chat`` response — the fallback for when the socket is down.
 *
 * Every path asks "is this already on screen?", and all three used to answer
 * with their own copy of the test — copies that only knew the *Coder's*
 * senders. The general lane publishes as ``skeleton``, which none of them
 * recognised as the agent, so a routed question answered there rendered the
 * WebSocket bubble AND the identical REST bubble. That is the bug these pin.
 *
 * The predicate now lives in one place (``utils/agentBubble``) and knows every
 * lane, so adding a lane cannot silently re-open this bug.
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
import { isAgentSender, isSameAgentReply, agentReplyAlreadyShown }
  from '../utils/agentBubble';
import type { Project } from '../types';

const PID = 'p1';
const PROJECT: Project = {
  id: PID, name: 'demo', description: '', workspace: 'D:/demo',
  work_dir: 'D:/demo', status: 'active', task_count: 0, agent_count: 0,
  created_at: 1.0,
} as Project;

const REPLY = '这是这一轮的回答，应该只出现一次。';

/** An `activity` envelope exactly like the backend emits. */
function activity(topic: string, content: string, sender: string): any {
  return {
    type: 'activity',
    message: {
      id: `m-${Math.random().toString(16).slice(2)}`,
      sender, receiver: 'user', topic, content, msg_type: 'text',
      timestamp: Date.now() / 1000,
      metadata: { project_id: PID },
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

const send = async (env: any) => { await act(async () => { handler!(env); }); };

/** Bubbles that show the reply — whatever lane / topic produced them. */
const replyBubbles = () => useChatStore.getState().currentMessages.filter(
  (m) => typeof m.content === 'string' && m.content.trim() === REPLY.trim()
      && isAgentSender(m.sender));

describe('one chat turn, one reply bubble', () => {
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
      url === `/projects/${PID}/chat`
        ? Promise.resolve({ data: { reply: REPLY, mode: 'chat', artifacts: [] } })
        : Promise.resolve({ data: {} })
    ));
  });

  it('does not double the general lane\'s reply (WS agent.chat + REST response)',
     async () => {
       await setup();
       // The general lane publishes under `<project>.skeleton` — the sender the
       // old predicate did not recognise as the agent.
       await send(activity('agent.chat', REPLY, `${PID}.skeleton`));

       const box = await screen.findByPlaceholderText(/route to chat/i);
       fireEvent.change(box, { target: { value: '这个项目是做什么的？' } });
       await act(async () => { fireEvent.click(screen.getByTestId('composer-send')); });

       expect(replyBubbles().length).toBe(1);
       expect(screen.getAllByTestId('assistant-bubble').length).toBe(1);
     });

  it('does not add a second bubble when the reply was streamed first', async () => {
    await setup();
    await send(activity('stream.chunk', REPLY.slice(0, 6), `${PID}.skeleton`));
    await send(activity('stream.chunk', REPLY.slice(6), `${PID}.skeleton`));
    // The lane's final `agent.chat` carries the whole text again.
    await send(activity('agent.chat', REPLY, `${PID}.skeleton`));

    expect(replyBubbles().length).toBe(1);
  });

  it('keeps the Coder lane\'s single-bubble behaviour (regression)', async () => {
    await setup();
    await send(activity('agent.chat', REPLY, `${PID}.coder`));

    const box = await screen.findByPlaceholderText(/route to chat/i);
    fireEvent.change(box, { target: { value: '你好' } });
    await act(async () => { fireEvent.click(screen.getByTestId('composer-send')); });

    expect(replyBubbles().length).toBe(1);
  });

  it('closes the stream bubble on the final reply, so the next turn is separate',
     async () => {
       await setup();
       await send(activity('stream.chunk', 'first answer', `${PID}.skeleton`));
       await send(activity('agent.chat', 'first answer', `${PID}.skeleton`));
       // A second turn streams again: without the finalize, these chunks would
       // be appended to the first turn's bubble.
       await send(activity('stream.chunk', 'second answer', `${PID}.skeleton`));

       const texts = useChatStore.getState().currentMessages
         .filter((m) => isAgentSender(m.sender))
         .map((m) => String(m.content).trim());
       expect(texts.filter((t) => t === 'first answer').length).toBe(1);
       expect(texts).toContain('second answer');
     });
});

describe('agent bubble identity (utils/agentBubble)', () => {
  it('recognises every lane\'s sender, and not the user\'s', () => {
    for (const s of ['agent', 'assistant', 'coder', 'reviewer', 'skeleton',
                     '63bebf36.coder', `${PID}.skeleton`, 'p.reviewer']) {
      expect(isAgentSender(s)).toBe(true);
    }
    for (const s of ['user', '', undefined, null]) {
      expect(isAgentSender(s)).toBe(false);
    }
  });

  it('matches the same reply regardless of which lane sent it', () => {
    expect(isSameAgentReply(
      { sender: `${PID}.skeleton`, content: REPLY },
      { sender: 'coder', content: `  ${REPLY}  ` },
    )).toBe(true);
  });

  it('never collapses the user\'s words into the agent\'s', () => {
    expect(isSameAgentReply(
      { sender: 'user', content: REPLY },
      { sender: 'coder', content: REPLY },
    )).toBe(false);
  });

  it('treats a stream bubble that already ends with the reply as shown', () => {
    const now = Date.now() / 1000;
    const shown = agentReplyAlreadyShown(
      [{ sender: `${PID}.skeleton`, content: `我先看一下文件。${REPLY}`,
         topic: 'stream.chunk', msg_type: 'stream', timestamp: now }],
      REPLY, `${PID}.skeleton`);
    expect(shown).toBe(true);
  });

  it('does not treat an old stream bubble as this turn\'s reply', () => {
    expect(agentReplyAlreadyShown(
      [{ sender: `${PID}.skeleton`, content: `很久以前。${REPLY}`,
         topic: 'stream.chunk', msg_type: 'stream', timestamp: 1 }],
      REPLY, `${PID}.skeleton`)).toBe(false);
  });
});
