/**
 * The send button must become a stop button while a turn is in flight.
 *
 * Reported: an LLM timeout left the composer locked ("busy") for minutes with
 * no way to cancel — the loading spinner disabled the send button and there
 * was nothing else to press. The fix: while `busy` and an `onStop` handler is
 * given, the send button renders as a clickable stop button instead.
 */
import React from 'react';
import { describe, it, expect, vi } from 'vitest';
import { render, screen, fireEvent } from '@testing-library/react';
import { App, ConfigProvider } from 'antd';

import ChatComposer from '../components/ChatComposer';

const Wrapper: React.FC<{ children: React.ReactNode }> = ({ children }) => (
  <ConfigProvider><App>{children}</App></ConfigProvider>
);

const base = {
  value: '你好',
  onChange: vi.fn(),
  onSubmit: vi.fn(),
  placeholder: 'test',
};

const sendButton = () => screen.queryByTestId('composer-send');
const stopButton = () => screen.queryByTestId('composer-stop');

describe('ChatComposer · stop button', () => {
  it('shows the send button when idle', () => {
    render(<Wrapper><ChatComposer {...base} /></Wrapper>);
    expect(sendButton()).toBeTruthy();
    expect(stopButton()).toBeNull();
  });

  it('shows only a disabled send button when busy with no stop handler', () => {
    // Backwards compatibility: a caller that does not pass onStop keeps the
    // old behaviour exactly.
    render(<Wrapper><ChatComposer {...base} busy /></Wrapper>);
    const send = sendButton();
    expect(send).toBeTruthy();
    expect(stopButton()).toBeNull();
    expect(send!.hasAttribute('disabled')).toBe(true);
  });

  it('replaces send with a clickable stop button while busy', () => {
    const onStop = vi.fn();
    render(<Wrapper><ChatComposer {...base} busy onStop={onStop} /></Wrapper>);
    expect(sendButton()).toBeNull();
    const stop = stopButton();
    expect(stop).toBeTruthy();
    // The whole point: the stop button must actually be pressable.
    expect(stop!.hasAttribute('disabled')).toBe(false);
    fireEvent.click(stop!);
    expect(onStop).toHaveBeenCalledTimes(1);
  });

  it('stops calling onSubmit when the composer is busy', () => {
    // Pressing where send was must not fire a second submit.
    const onSubmit = vi.fn();
    render(<Wrapper><ChatComposer {...base} onSubmit={onSubmit} busy
                                  onStop={vi.fn()} /></Wrapper>);
    expect(onSubmit).not.toHaveBeenCalled();
  });
});
