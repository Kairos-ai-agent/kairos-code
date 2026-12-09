/**
 * Tests for the WebSocket entry-point validation (review batch ③).
 *
 * The first half is pure shape validation. The second half drives the REAL
 * `api/client.ts` onmessage path with a mocked global WebSocket (jsdom has no
 * WebSocket), proving that a malformed frame is dropped before it can be
 * broadcast to listeners or written into the chat store.
 */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { validateWsFrame, parseWsFrame } from '../lib/wsFrame';
import { connectWebSocket, onWebSocketMessage } from '../api/client';
import { useChatStore } from '../stores/chatStore';

class MockWebSocket {
  static OPEN = 1;
  static CONNECTING = 0;
  readyState = MockWebSocket.OPEN;
  url: string;
  onopen: (() => void) | null = null;
  onmessage: ((event: { data: unknown }) => void) | null = null;
  onclose: (() => void) | null = null;
  constructor(url: string) {
    this.url = url;
  }
  close() {}
}

const OriginalWebSocket = (globalThis as any).WebSocket;

beforeEach(() => {
  (globalThis as any).WebSocket = MockWebSocket;
  useChatStore.getState().reset();
});

afterEach(() => {
  (globalThis as any).WebSocket = OriginalWebSocket;
});

describe('validateWsFrame', () => {
  it('accepts every envelope the backend actually sends (no false rejects)', () => {
    const valid = [
      { type: 'init', agents: [], messages: [] },
      { type: 'agent_update', agents: [{ id: 'a' }] },
      {
        type: 'activity',
        message: {
          id: 'm1', sender: 'coder', receiver: 'user',
          topic: 'agent.thinking', content: 'let me analyze',
          msg_type: 'text', timestamp: 1.0, metadata: {},
        },
      },
      { type: 'activity', message: { topic: 'stream.chunk', content: 'hi' } },
      { type: 'activity', message: {} },
      { type: 'activity', message: { topic: null } },
      { type: 'unknown.future', anything: 1 },
    ];
    for (const frame of valid) {
      expect(validateWsFrame(frame).ok).toBe(true);
    }
  });

  it('rejects non-object frames and a non-string type', () => {
    const bad = [
      null, undefined, 42, 'x', [],
      {}, { type: 7 }, { type: null }, { type: {} }, { type: true },
    ];
    for (const frame of bad) {
      expect(validateWsFrame(frame).ok).toBe(false);
    }
  });

  it('rejects a clearly malformed message object', () => {
    const bad = [
      { type: 'activity', message: 'pwned' },
      { type: 'activity', message: 42 },
      { type: 'activity', message: null },
      { type: 'activity', message: [] },
      { type: 'activity', message: { topic: 9 } },
      { type: 'activity', message: { topic: {} } },
    ];
    for (const frame of bad) {
      expect(validateWsFrame(frame).ok).toBe(false);
    }
  });

  it('returns the validated frame on success', () => {
    const frame = { type: 'activity', message: { topic: 'agent.thinking' } };
    const result = validateWsFrame(frame);
    expect(result.ok).toBe(true);
    if (result.ok) expect(result.frame).toBe(frame);
  });
});

describe('parseWsFrame', () => {
  it('rejects invalid JSON and non-text payloads instead of throwing', () => {
    expect(parseWsFrame('{nope').ok).toBe(false);
    expect(parseWsFrame(undefined).ok).toBe(false);
    expect(parseWsFrame(42).ok).toBe(false);
  });

  it('parses a valid text frame', () => {
    const result = parseWsFrame(
      JSON.stringify({ type: 'activity', message: { topic: 'stream.chunk' } }),
    );
    expect(result.ok).toBe(true);
    if (result.ok) expect(result.frame.type).toBe('activity');
  });
});

describe('api/client.ts onmessage', () => {
  it('drops malformed frames: no broadcast, no store write, debug log', () => {
    const debug = vi.spyOn(console, 'debug').mockImplementation(() => {});
    // connectWebSocket() caches the socket module-wide; the first call in this
    // file creates our mock, later calls return the same instance.
    const ws = connectWebSocket() as unknown as MockWebSocket;
    expect(ws.onmessage).toBeTypeOf('function');

    const seen: unknown[] = [];
    let storeWrites = 0;
    const unsub = useChatStore.subscribe(() => { storeWrites += 1; });
    const off = onWebSocketMessage((data) => {
      seen.push(data);
      // Mimic Chat.tsx: a live activity frame writes to the store.
      useChatStore.getState().noteLiveActivity();
    });

    const malformed = [
      'not json',
      JSON.stringify(null),
      JSON.stringify([1, 2]),
      JSON.stringify({ message: {} }),                       // no type
      JSON.stringify({ type: 7 }),                          // type not string
      JSON.stringify({ type: 'activity', message: 'pwned' }),
      JSON.stringify({ type: 'activity', message: { topic: 9 } }),
    ];
    for (const payload of malformed) {
      ws.onmessage!({ data: payload });
    }

    expect(seen).toHaveLength(0);
    expect(storeWrites).toBe(0);
    expect(debug).toHaveBeenCalled();

    // A genuinely legal frame still reaches listeners and the store.
    const legal = {
      type: 'activity',
      message: { topic: 'agent.thinking', content: 'hi', metadata: {} },
    };
    ws.onmessage!({ data: JSON.stringify(legal) });
    expect(seen).toEqual([legal]);
    expect(storeWrites).toBeGreaterThan(0);

    off();
    unsub();
    debug.mockRestore();
  });
});
