import { describe, it, expect } from 'vitest';
import { taskFailureNotice } from '../lib/taskFailureNotice';

describe('taskFailureNotice — durable failure bubbles in the reply page', () => {
  it('surfaces a network pause WITH a provider error and a retry budget', () => {
    const n = taskFailureNotice('chat.task.paused', 'paused', {
      reason: 'network', failure_kind: 'server', failure_action: 'retry',
      error: 'LLM call failed after 5 retries: Connection error.', retry_left: 1,
    });
    expect(n).not.toBeNull();
    expect(n!.kind).toBe('paused');
    expect(n!.reasonKey).toBe('chat.page.taskFailNetworkRetry');
    expect(n!.detail).toContain('5 retries');
    expect(n!.retryPending).toBe(true);
    expect(n!.retryLeft).toBe(1);
  });

  it('a network pause with NO retry left is resumable, not auto-retrying', () => {
    const n = taskFailureNotice('chat.task.paused', 'paused', {
      reason: 'network', failure_kind: 'server', failure_action: 'retry',
      error: 'Connection error', retry_left: 0,
    });
    expect(n!.reasonKey).toBe('chat.page.taskFailNetwork');
    expect(n!.retryPending).toBe(false);
  });

  it('distinguishes a stall / timeout from a dropped socket', () => {
    const stalled = taskFailureNotice('chat.task.paused', 'paused', {
      reason: 'network', failure_kind: 'timeout', error: 'no first token',
      retry_left: 2,
    });
    expect(stalled!.reasonKey).toBe('chat.page.taskFailStalledRetry');
  });

  it('a failed task needing manual action tells the user, not blind retry', () => {
    const n = taskFailureNotice('chat.task.failed', 'failed', {
      failure_kind: 'auth', failure_action: 'manual',
      error: '401 invalid api key',
    });
    expect(n!.kind).toBe('failed');
    expect(n!.reasonKey).toBe('chat.page.taskFailManual');
    expect(n!.retryPending).toBe(false);
  });

  it('a failed task with a retryable action is "interrupted"', () => {
    const n = taskFailureNotice('chat.task.failed', 'failed', {
      failure_kind: 'server', failure_action: 'retry', error: '500 upstream',
    });
    expect(n!.reasonKey).toBe('chat.page.taskFailInterrupted');
  });

  it('does NOT show a bubble for user-initiated pauses (intentional)', () => {
    expect(taskFailureNotice('chat.task.paused', 'paused', {
      reason: 'user', error: '',
    })).toBeNull();
  });

  it('does NOT show a bubble for a restart pause being auto-resumed', () => {
    expect(taskFailureNotice('chat.task.paused', 'paused', {
      reason: 'restart', retry_left: 2, error: '',
    })).toBeNull();
  });

  it('does NOT show a bubble for succeeded / cancelled / running', () => {
    expect(taskFailureNotice('chat.task.succeeded', 'succeeded', {})).toBeNull();
    expect(taskFailureNotice('chat.task.cancelled', 'cancelled', {})).toBeNull();
    expect(taskFailureNotice('chat.task.progress', 'running', {})).toBeNull();
  });

  it('a pause with no error and no reason has nothing to report', () => {
    expect(taskFailureNotice('chat.task.paused', 'paused', {})).toBeNull();
  });
});
