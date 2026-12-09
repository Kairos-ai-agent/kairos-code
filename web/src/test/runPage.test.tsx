/**
 * Run — the home page the app opens on.
 *
 * These tests exist because the page was re-laid-out for visual reasons and the
 * redesign must not cost any behaviour. They pin the three things that would
 * actually hurt a user:
 *
 *   1. **It mounts at all.** The new layout pulls in `PageShell`, a hand-rolled
 *      SVG sparkline and AntD's `styles.body` API; any of those going wrong
 *      would blank the home page.
 *   2. **The gate numbers are the gate's numbers.** Score, rounds, cost and
 *      token count are read from one payload — a typo in a prop would show a
 *      confident wrong number, which is worse than an empty page.
 *   3. **"No previous run" is said out loud.** The delta card must not invent a
 *      comparison; it says so instead.
 *
 * Not covered here: how it looks. That is what the screenshot is for.
 */
import React from 'react';
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, waitFor } from '@testing-library/react';
import { ConfigProvider, App as AntdApp } from 'antd';
import { MemoryRouter } from 'react-router-dom';

const get = vi.fn();
const post = vi.fn();
vi.mock('../api/client', () => ({
  default: {
    get: (...args: unknown[]) => get(...args),
    post: (...args: unknown[]) => post(...args),
  },
  onWebSocketMessage: () => () => {},
}));

import Run from '../pages/Run';
import { useChatStore } from '../stores/chatStore';

const project = {
  id: 'p1', name: 'demo', description: '', workspace: '/tmp/p1',
  status: 'active', task_count: 0, agent_count: 0, created_at: 1,
  work_dir: 'D:/work/demo',
};

const gate = {
  project_id: 'p1', project_name: 'demo', state: 'passed', passed: true,
  first_pass: false, rounds_total: 3, rejected_rounds: 1, final_score: 94,
  score_curve: [62, 81, 94], issues_total: 2, cost_usd: 0.0421,
  cost_calls: 7, tokens: 15230, badge: 'KAIROS-GATE:pass:94',
  rounds: [
    { round: 1, score: 62, approve: false, summary: 'missing tests', issues: [] },
    { round: 2, score: 81, approve: false, summary: 'one nit', issues: [] },
    { round: 3, score: 94, approve: true, summary: 'ok', issues: [] },
  ],
  learned: {},
};

const renderPage = () => render(
  <ConfigProvider>
    <AntdApp>
      <MemoryRouter initialEntries={['/run?project=p1']}>
        <Run />
      </MemoryRouter>
    </AntdApp>
  </ConfigProvider>,
);

beforeEach(() => {
  get.mockReset();
  post.mockReset();
  useChatStore.setState({ projects: [project], currentProject: project });
  get.mockImplementation((url: string) => {
    if (url.endsWith('/sessions')) {
      return Promise.resolve({ data: { sessions: [
        { session_id: 's1', round_count: 3, last_score: 94,
          last_approve: true, started_at: 1700000000 },
      ] } });
    }
    if (url.endsWith('/loop')) {
      return Promise.resolve({ data: { running: false, round: 0,
                                       last_score: 0, last_approve: false } });
    }
    return Promise.resolve({ data: gate });
  });
});

describe('Run page', () => {
  it('mounts and shows the gate numbers it was given', async () => {
    renderPage();

    await waitFor(() => expect(screen.getByTestId('run-page')).toBeTruthy());

    // The hero: verdict tag + score, in one place.
    expect(screen.getByTestId('run-verdict')).toBeTruthy();
    expect(screen.getByTestId('run-rounds').textContent).toBe('94');

    // The evidence strip.
    expect(screen.getByTestId('run-cost').textContent).toBe('$0.0421');
    expect(screen.getByText('15,230')).toBeTruthy();
  });

  it('draws the score curve it fetched', async () => {
    renderPage();
    await waitFor(() => expect(screen.getByTestId('run-page')).toBeTruthy());
    // The sparkline is decorative (aria-hidden), so it is found by selector.
    const svg = document.querySelector('svg path[stroke]');
    expect(svg).toBeTruthy();
  });

  it('says "no previous run" instead of inventing a delta', async () => {
    renderPage();
    await waitFor(() => expect(screen.getByTestId('run-delta-card')).toBeTruthy());
    // No prevGate is fetched for a single session -> the card must not render
    // a comparison block at all.
    expect(screen.queryByTestId('run-delta')).toBeNull();
  });

  it('renders the per-round table', async () => {
    renderPage();
    await waitFor(() => expect(screen.getByTestId('run-rounds-table')).toBeTruthy());
    expect(screen.getByText('R3')).toBeTruthy();
  });

  it('renders the empty state when there is no project', async () => {
    useChatStore.setState({ projects: [], currentProject: null });
    render(
      <ConfigProvider>
        <AntdApp>
          <MemoryRouter initialEntries={['/run']}>
            <Run />
          </MemoryRouter>
        </AntdApp>
      </ConfigProvider>,
    );
    await waitFor(() => expect(screen.getByTestId('run-empty')).toBeTruthy());
  });
});
