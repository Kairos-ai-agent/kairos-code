/**
 * R42 — the browser half of the "一直卡在正在思考" fix.
 *
 * The status row is purely event-driven. A POST that times out leaves the
 * server-side handler alive (uvicorn does not cancel it); its late
 * `tool.result` re-lights "thinking" and no terminal event ever follows.
 * These tests pin the three browser-side guards: activity stamping, the idle
 * predicate, and cancelling a turn the browser has already given up on.
 */
import React from 'react';
import { describe, it, expect, vi, beforeEach } from 'vitest';

vi.mock('../api/client', () => ({
  default: {
    get: vi.fn(() => Promise.resolve({ data: {} })),
    post: vi.fn(() => Promise.resolve({ data: {} })),
  },
  connectWebSocket: vi.fn(),
  onWebSocketMessage: vi.fn(() => () => {}),
  onWebSocketState: vi.fn(() => () => {}),
}));

import api from '../api/client';
import { useChatStore } from '../stores/chatStore';
import { cancelOrphanTurn, isLiveStatusStalled } from '../pages/Chat';

/** LIVE_STALL_MS in Chat.tsx — the row retires after 150s of silence. */
const STALL_MS = 150_000;

beforeEach(() => {
  vi.clearAllMocks();
  useChatStore.setState({
    liveStatus: null,
    liveActivityAt: 0,
    currentProject: { id: 'p1' } as any,
  });
});

describe('live status activity stamping', () => {
  it('setLiveStatus and noteLiveActivity both stamp the clock', () => {
    vi.useFakeTimers();
    vi.setSystemTime(1_000);
    useChatStore.getState().setLiveStatus({ kind: 'thinking' });
    expect(useChatStore.getState().liveActivityAt).toBe(1_000);

    vi.setSystemTime(9_000);
    useChatStore.getState().noteLiveActivity();
    expect(useChatStore.getState().liveActivityAt).toBe(9_000);

    vi.setSystemTime(12_000);
    useChatStore.getState().setLiveStatus(null);
    expect(useChatStore.getState().liveActivityAt).toBe(12_000);
    vi.useRealTimers();
  });
});

describe('isLiveStatusStalled', () => {
  it('does not retire an idle UI', () => {
    expect(isLiveStatusStalled(null, 0, Number.MAX_SAFE_INTEGER)).toBe(false);
  });

  it('keeps a fresh turn and retires a silent one exactly at the threshold', () => {
    const status = { kind: 'thinking' as const };
    expect(isLiveStatusStalled(status, 1_000, 1_000 + STALL_MS - 1)).toBe(false);
    expect(isLiveStatusStalled(status, 1_000, 1_000 + STALL_MS)).toBe(true);
  });
});

describe('cancelOrphanTurn', () => {
  it('clears the row, mutes late events and cancels the server turn', () => {
    useChatStore.getState().setLiveStatus({ kind: 'thinking' });
    const suppressUntil = { current: 0 };
    const now = Date.now();

    cancelOrphanTurn(suppressUntil);

    expect(useChatStore.getState().liveStatus).toBeNull();
    expect(suppressUntil.current).toBeGreaterThanOrEqual(now);
    expect(vi.mocked(api.post)).toHaveBeenCalledWith('/projects/p1/chat/abort');
    expect(vi.mocked(api.post)).toHaveBeenCalledWith('/projects/p1/stop');
  });

  it('still clears the row when no project is selected', () => {
    useChatStore.setState({ currentProject: null, liveStatus: { kind: 'tool' } });
    cancelOrphanTurn({ current: 0 });
    expect(useChatStore.getState().liveStatus).toBeNull();
    expect(vi.mocked(api.post)).not.toHaveBeenCalled();
  });
});
