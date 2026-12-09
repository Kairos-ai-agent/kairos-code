/**
 * Run — the business-output home page.
 *
 * The whole app used to open on a chat composer, which answers "what can I type"
 * before answering "how is my work doing". This page answers exactly three
 * questions and nothing else:
 *
 *   1. Did the last change pass the gate?   (verdict, rounds, rejections, score)
 *   2. What did it cost?                    (spend, calls, tokens)
 *   3. Is it better than last time?          (Δ score, Δ rounds, Δ cost)
 *
 * Everything else (chat, tools, trace, today, projects, the raw loop view) is
 * still reachable, but it lives under "Advanced" in the sidebar.
 *
 * The Gate Report itself is one click away: view it in a tab, download the
 * HTML/Markdown, or copy the badge for a PR description.
 *
 * Layout notes (why it looks the way it does)
 * -------------------------------------------
 * This page is the one the app opens on, so it carries the most visual weight
 * and it used to carry the least: three identical `size="small"` cards, a
 * `Space` header propped open with a `<div style={{flex:1}}/>`, and no
 * hierarchy — the verdict (the only thing a user actually came for) had the
 * same weight as the cost footnote.
 *
 * It now reads top-to-bottom in the order the questions are asked:
 *
 *   header    project · title · actions          (one line, no spacer hack)
 *   hero      verdict + score + the score curve  (the answer, at display size)
 *   stats     cost · volume · delta              (the evidence, three columns)
 *   detail    rounds table · start a run         (the receipts)
 *
 * It also goes through `PageShell` like every other content page. It used to be
 * `maxWidth: 1100; marginInline: 'auto'`, i.e. a centred island, while every
 * sibling page is left-aligned against the sidebar — so moving between pages
 * shifted the left edge by ~100px and the home page alone looked like a modal.
 */
import React, { useCallback, useEffect, useMemo, useState } from 'react';
import { useSearchParams } from 'react-router-dom';
import {
  Alert, Button, Card, Empty, Input, Select, Space, Spin, Table, Tag,
  Tooltip, Typography, message,
} from 'antd';
import {
  CheckCircleOutlined, CloseCircleOutlined, CopyOutlined, DownloadOutlined,
  EyeOutlined, FallOutlined, PlayCircleOutlined, ReloadOutlined, RiseOutlined,
  StopOutlined, ThunderboltOutlined,
} from '@ant-design/icons';
import api from '../api/client';
import { useT } from '../i18n';
import { useChatStore } from '../stores/chatStore';
import { retirePlaceholderChats } from '../utils/retirePlaceholders';
import { useThemeTokens } from '../hooks/useThemeTokens';
import { FONT, LAYOUT, RADIUS, type ThemeTokens } from '../styles/theme';
import PageShell from '../components/PageShell';

const { Text, Paragraph } = Typography;
const { TextArea } = Input;

interface GateIssue {
  severity?: string;
  file?: string;
  line?: number | null;
  description?: string;
  location?: string;
}

interface GateRound {
  round: number;
  score: number;
  approve: boolean;
  summary?: string;
  coder_summary?: string;
  issues: GateIssue[];
}

interface GatePayload {
  project_id: string;
  project_name: string;
  state: 'passed' | 'rejected' | 'running' | 'empty';
  passed: boolean;
  first_pass: boolean;
  rounds_total: number;
  rejected_rounds: number;
  final_score: number;
  score_curve: number[];
  issues_total: number;
  cost_usd: number;
  cost_calls: number;
  tokens: number;
  badge: string;
  rounds: GateRound[];
  learned: Record<string, number>;
}

interface SessionRow {
  session_id: string;
  round_count: number;
  last_score: number;
  last_approve: boolean;
  started_at: number;
  running?: boolean;
}

interface LoopState {
  running: boolean;
  session_id?: string;
  round: number;
  last_score: number;
  last_approve: boolean;
}

const fmtCost = (usd: number) => `$${(usd || 0).toFixed(4)}`;
const fmtWhen = (ts: number) =>
  ts ? new Date(ts * 1000).toLocaleString() : '—';

/** Thousands separator without dragging in a formatter. */
const fmtInt = (n: number) => (n || 0).toLocaleString();

/**
 * Delta chip: better/worse than the previous run.
 *
 * `invert` marks the metrics where *less* is better (cost). The arrow follows
 * the direction of the number, the colour follows whether that direction is
 * good — an earlier version drew a rising arrow next to a falling cost, which
 * is exactly the kind of "is this good?" confusion a delta is supposed to end.
 */
const Delta: React.FC<{
  label: string; value: number; invert?: boolean; format?: (n: number) => string;
}> = ({ label, value, invert, format }) => {
  const tokens = useThemeTokens();
  if (!isFinite(value) || value === 0) {
    return (
      <Text type="secondary" style={{ fontSize: FONT.sm }}>{label}: —</Text>
    );
  }
  const good = invert ? value < 0 : value > 0;
  const up = value > 0;
  const colour = good ? tokens.success : tokens.danger;
  const text = format ? format(Math.abs(value)) : `${Math.abs(value)}`;
  return (
    <Text style={{ color: colour, fontSize: FONT.sm, fontVariantNumeric: 'tabular-nums' }}>
      {up ? <RiseOutlined /> : <FallOutlined />} {label}: {up ? '+' : '−'}{text}
    </Text>
  );
};

/**
 * Score curve — the one piece of data this page fetched and never drew.
 *
 * A gate score only means something as a trend ("4 rounds, 62 → 81 → 94"), and
 * the payload already carries `score_curve`. Hand-rolled SVG on purpose: a
 * charting dependency for a 148×44 sparkline would cost more than it saves.
 */
const Sparkline: React.FC<{
  points: number[]; stroke: string; width?: number; height?: number;
}> = ({ points, stroke, width = 168, height = 48 }) => {
  if (!points || points.length < 2) return null;
  const min = Math.min(...points);
  const max = Math.max(...points);
  const span = max - min || 1;
  const pad = 4;
  const step = (width - pad * 2) / (points.length - 1);
  const y = (v: number) => height - pad - ((v - min) / span) * (height - pad * 2);
  const d = points
    .map((p, i) => `${i === 0 ? 'M' : 'L'}${(pad + i * step).toFixed(1)},${y(p).toFixed(1)}`)
    .join(' ');
  const lastX = pad + (points.length - 1) * step;
  return (
    <svg
      width={width} height={height} viewBox={`0 0 ${width} ${height}`}
      role="img" aria-hidden="true" style={{ display: 'block', overflow: 'visible' }}
    >
      <path d={d} fill="none" stroke={stroke} strokeWidth={1.6}
            strokeLinecap="round" strokeLinejoin="round" opacity={0.9} />
      <circle cx={lastX} cy={y(points[points.length - 1])} r={2.6} fill={stroke} />
    </svg>
  );
};

/** One number in the evidence strip: label above, value at display size. */
const Stat: React.FC<{
  label: React.ReactNode; value: React.ReactNode; hint?: React.ReactNode;
  tokens: ThemeTokens; testId?: string;
}> = ({ label, value, hint, tokens, testId }) => (
  <div data-testid={testId} style={{ minWidth: 0 }}>
    <div style={{
      fontSize: FONT.xs, letterSpacing: '0.04em', textTransform: 'uppercase',
      color: tokens.labelTertiary, marginBlockEnd: 6, whiteSpace: 'nowrap',
    }}>
      {label}
    </div>
    <div style={{
      fontSize: 22, lineHeight: 1.15, fontWeight: 600, color: tokens.labelPrimary,
      fontVariantNumeric: 'tabular-nums',
    }}>
      {value}
    </div>
    {hint ? (
      <div style={{ fontSize: FONT.xs, color: tokens.labelTertiary, marginBlockStart: 4 }}>
        {hint}
      </div>
    ) : null}
  </div>
);

const Run: React.FC = () => {
  const t = useT();
  const tokens = useThemeTokens();
  const projects = useChatStore((s) => s.projects);
  const currentProject = useChatStore((s) => s.currentProject);
  const setCurrentProject = useChatStore((s) => s.setCurrentProject);

  // ?project=<id> makes a run shareable / bookmarkable (and lets the sidebar
  // link straight to a project's gate). It wins over the last-used project.
  const [searchParams, setSearchParams] = useSearchParams();
  const [projectId, setProjectId] = useState<string>(
    searchParams.get('project') || currentProject?.id || '',
  );
  const [gate, setGate] = useState<GatePayload | null>(null);
  const [prevGate, setPrevGate] = useState<GatePayload | null>(null);
  const [sessions, setSessions] = useState<SessionRow[]>([]);
  const [loop, setLoop] = useState<LoopState | null>(null);
  const [loading, setLoading] = useState(false);
  const [requirement, setRequirement] = useState('');
  const [starting, setStarting] = useState(false);
  const [error, setError] = useState('');

  useEffect(() => {
    if (!projectId && currentProject) setProjectId(currentProject.id);
  }, [currentProject, projectId]);

  useEffect(() => {
    const next: Record<string, string> = projectId ? { project: projectId } : {};
    if (searchParams.get('project') !== projectId) {
      setSearchParams(next, { replace: true });
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [projectId]);

  useEffect(() => {
    if (!projectId && projects.length) setProjectId(projects[0].id);
  }, [projects, projectId]);

  const reportUrl = useCallback(
    (sessionId: string, format: 'html' | 'md' | 'json' = 'html', download = false) => {
      const q = new URLSearchParams({ format });
      if (sessionId) q.set('session', sessionId);
      if (download) q.set('download', '1');
      return `/api/projects/${projectId}/gate-report?${q.toString()}`;
    },
    [projectId],
  );

  const load = useCallback(async () => {
    if (!projectId) return;
    setLoading(true);
    setError('');
    try {
      const [sessionsRes, loopRes] = await Promise.all([
        api.get(`/projects/${projectId}/sessions`).catch(() => ({ data: null })),
        api.get(`/projects/${projectId}/loop`).catch(() => ({ data: null })),
      ]);
      setLoop(loopRes.data);
      let rows: SessionRow[] = sessionsRes.data?.sessions || [];

      // Fallback: the session list lives in the orchestrator's memory, but the
      // gate report is read straight from SQLite. If the project has not been
      // loaded since the last backend restart, rebuild the row list from the
      // report so the page still shows the receipts.
      if (!rows.length) {
        const agg = await api.get(`/projects/${projectId}/gate-report`, {
          params: { format: 'json' },
        });
        if (agg.data?.rounds_total) {
          rows = [{
            session_id: agg.data.session_id || '(latest)',
            round_count: agg.data.rounds_total,
            last_score: agg.data.final_score,
            last_approve: Boolean(agg.data.passed),
            started_at: agg.data.rounds?.[0]?.created_at || 0,
          }];
          setGate(agg.data);
          setSessions(rows);
          setPrevGate(null);
          return;
        }
      }
      setSessions(rows);

      const [current, previous] = rows;
      if (current?.session_id) {
        const res = await api.get(`/projects/${projectId}/gate-report`, {
          params: { format: 'json', session: current.session_id },
        });
        setGate(res.data);
      } else {
        const res = await api.get(`/projects/${projectId}/gate-report`, {
          params: { format: 'json' },
        });
        setGate(res.data);
      }
      if (previous?.session_id) {
        const res = await api.get(`/projects/${projectId}/gate-report`, {
          params: { format: 'json', session: previous.session_id },
        });
        setPrevGate(res.data);
      } else {
        setPrevGate(null);
      }
    } catch (e: any) {
      setError(e?.response?.data?.detail || e?.message || t('run.loadFailed'));
    } finally {
      setLoading(false);
    }
  }, [projectId, t]);

  useEffect(() => { void load(); }, [load]);

  // Live polling while a loop is running (the loop emits on the WebSocket, but
  // polling keeps this page correct even if the socket dropped).
  useEffect(() => {
    if (!loop?.running) return undefined;
    const id = window.setInterval(() => { void load(); }, 2500);
    return () => window.clearInterval(id);
  }, [loop?.running, load]);

  const start = async () => {
    if (!projectId || !requirement.trim()) return;
    setStarting(true);
    try {
      await api.post(`/projects/${projectId}/start`, { requirement });
      message.success(t('run.started'));
      setRequirement('');
      await load();
    } catch (e: any) {
      message.error(e?.response?.data?.detail || t('run.startFailed'));
    } finally {
      setStarting(false);
    }
  };

  const stop = async () => {
    try {
      await api.post(`/projects/${projectId}/stop`);
      message.success(t('run.stopped'));
      await load();
    } catch {
      message.error(t('run.stopFailed'));
    }
  };

  const copyBadge = async () => {
    if (!gate) return;
    try {
      await navigator.clipboard.writeText(gate.badge);
      message.success(t('run.badgeCopied'));
    } catch {
      message.warning(gate.badge);
    }
  };

  const selected = useMemo(
    () => projects.find((p) => p.id === projectId), [projects, projectId],
  );

  const verdictTag = () => {
    if (!gate) return <Tag>{t('run.state.empty')}</Tag>;
    if (loop?.running) return <Tag color="processing">{t('run.state.running')}</Tag>;
    if (gate.state === 'passed') {
      return (
        <Tag color="success" icon={<CheckCircleOutlined />} data-testid="run-verdict">
          {t('run.state.passed')}
        </Tag>
      );
    }
    if (gate.state === 'rejected') {
      return (
        <Tag color="error" icon={<CloseCircleOutlined />} data-testid="run-verdict">
          {t('run.state.rejected')}
        </Tag>
      );
    }
    return <Tag data-testid="run-verdict">{t('run.state.empty')}</Tag>;
  };

  const scoreDelta = gate && prevGate
    ? gate.final_score - prevGate.final_score
    : NaN;
  const roundsDelta = gate && prevGate
    ? gate.rounds_total - prevGate.rounds_total
    : NaN;
  const costDelta = gate && prevGate
    ? gate.cost_usd - prevGate.cost_usd
    : NaN;

  /** Colour of the verdict, used by the score figure and the sparkline. */
  const verdictColour = loop?.running
    ? tokens.coderAccent
    : gate?.state === 'passed'
      ? tokens.success
      : gate?.state === 'rejected'
        ? tokens.danger
        : tokens.labelTertiary;

  if (!projectId) {
    return (
      <PageShell testId="run-empty" maxWidth={LAYOUT.pageMaxWidth}>
        <div style={{
          minHeight: 320, display: 'flex', flexDirection: 'column',
          alignItems: 'center', justifyContent: 'center', gap: 8,
          border: `1px dashed ${tokens.border}`, borderRadius: RADIUS.lg,
        }}>
          <Empty description={t('run.noProject')} image={Empty.PRESENTED_IMAGE_SIMPLE} />
          <Paragraph type="secondary" style={{ margin: 0, fontSize: FONT.sm }}>
            {t('run.demoHint')} <Text code>{t('run.demoCommand')}</Text>
          </Paragraph>
        </div>
      </PageShell>
    );
  }

  return (
    <PageShell testId="run-page" maxWidth={LAYOUT.pageMaxWidthWide}>
      {/* ---- header: one line, no flex-spacer hack ---------------------- */}
      <header style={{
        display: 'flex', alignItems: 'flex-start', justifyContent: 'space-between',
        gap: 16, flexWrap: 'wrap', marginBlockEnd: 20,
      }}>
        <div style={{ minWidth: 0 }}>
          <div style={{
            fontSize: FONT.xs, letterSpacing: '0.06em', textTransform: 'uppercase',
            color: tokens.labelTertiary, marginBlockEnd: 4,
          }}>
            {selected?.name || gate?.project_name || '—'}
          </div>
          <h1 style={{
            margin: 0, fontSize: 24, lineHeight: 1.25, fontWeight: 650,
            letterSpacing: '-0.01em', color: tokens.labelPrimary,
          }}>
            {t('run.title')}
          </h1>
        </div>
        <Space size={8} wrap>
          <Select
            data-testid="run-project-select"
            style={{ minWidth: 200 }}
            value={projectId}
            onChange={(v) => {
              setProjectId(v);
              const p = projects.find((x) => x.id === v);
              if (p) {
                setCurrentProject(p);
                // Picking a workspace here answers the same question a folder
                // pick does, so an untouched "New chat" placeholder goes away
                // (see utils/retirePlaceholders).
                void retirePlaceholderChats(p.id);
              }
            }}
            options={projects.map((p) => ({ value: p.id, label: p.name }))}
          />
          <Tooltip title={t('run.refresh')}>
            <Button icon={<ReloadOutlined />} onClick={() => void load()} loading={loading} />
          </Tooltip>
          {loop?.running ? (
            <Button danger icon={<StopOutlined />} onClick={() => void stop()}>
              {t('run.stop')}
            </Button>
          ) : null}
        </Space>
      </header>

      {error ? (
        <Alert type="error" showIcon style={{ marginBlockEnd: 16 }}
               message={error} data-testid="run-error" />
      ) : null}

      {loading && !gate ? (
        <div style={{ padding: 48, textAlign: 'center' }}><Spin /></div>
      ) : null}

      {gate && gate.rounds_total === 0 && !loop?.running ? (
        <Card data-testid="run-no-runs" style={{ borderRadius: RADIUS.lg }}>
          <Empty description={t('run.noRuns')} image={Empty.PRESENTED_IMAGE_SIMPLE} />
          <Paragraph type="secondary" style={{ marginBlockStart: 12, marginBlockEnd: 0 }}>
            {t('run.noRunsHint')}
          </Paragraph>
          <Paragraph type="secondary" style={{ marginBlockEnd: 0, fontSize: FONT.sm }}>
            {t('run.demoHint')} <Text code>{t('run.demoCommand')}</Text>
          </Paragraph>
        </Card>
      ) : null}

      {gate && (gate.rounds_total > 0 || loop?.running) ? (
        <>
          {/* ---- hero: the answer, at display size --------------------- */}
          <Card
            data-testid="run-verdict-card"
            style={{ borderRadius: RADIUS.lg, marginBlockEnd: 12 }}
            styles={{ body: { padding: 20 } }}
          >
            <div style={{
              display: 'flex', alignItems: 'center', gap: 28, flexWrap: 'wrap',
            }}>
              <div style={{ minWidth: 180 }}>
                <div style={{
                  fontSize: FONT.xs, letterSpacing: '0.04em',
                  textTransform: 'uppercase', color: tokens.labelTertiary,
                  marginBlockEnd: 8,
                }}>
                  {t('run.card.verdict')}
                </div>
                <Space size={10} align="center" wrap>
                  {verdictTag()}
                  <span
                    data-testid="run-rounds"
                    style={{
                      fontSize: 40, lineHeight: 1, fontWeight: 650,
                      letterSpacing: '-0.02em', color: verdictColour,
                      fontVariantNumeric: 'tabular-nums',
                    }}
                  >
                    {gate.final_score}
                  </span>
                </Space>
                <div style={{
                  marginBlockStart: 6, fontSize: FONT.sm, color: tokens.labelSecondary,
                }}>
                  {t('run.rounds')}: <strong>{gate.rounds_total}</strong>
                  {' · '}
                  {t('run.rejected')}: <strong>{gate.rejected_rounds}</strong>
                  {' · '}
                  {t('run.firstPass')}: {gate.first_pass ? t('run.yes') : t('run.no')}
                </div>
              </div>

              <div style={{ flex: 1, minWidth: 160 }}>
                <div style={{
                  fontSize: FONT.xs, color: tokens.labelTertiary, marginBlockEnd: 6,
                }}>
                  {t('run.card.delta')}
                </div>
                {gate.score_curve?.length > 1 ? (
                  <Sparkline points={gate.score_curve} stroke={verdictColour} />
                ) : (
                  <Text type="secondary" style={{ fontSize: FONT.sm }}>
                    {t('run.noPrev')}
                  </Text>
                )}
              </div>

              {loop?.running ? (
                <div style={{
                  fontSize: FONT.sm, color: tokens.labelSecondary,
                  borderLeft: `2px solid ${tokens.coderAccent}`, paddingInlineStart: 12,
                }}>
                  {t('run.liveRound')}: {loop.round}
                  <br />
                  {t('run.finalScore')}: {loop.last_score}
                </div>
              ) : null}
            </div>
          </Card>

          {/* ---- evidence strip: cost · volume · delta ------------------ */}
          <div style={{
            display: 'grid',
            gridTemplateColumns: 'repeat(auto-fit, minmax(200px, 1fr))',
            gap: 12, marginBlockEnd: 16,
          }}>
            <Card size="small" style={{ borderRadius: RADIUS.lg }}
                  styles={{ body: { padding: 16 } }}>
              <Stat
                testId="run-cost-card"
                tokens={tokens}
                label={t('run.card.cost')}
                value={<span data-testid="run-cost">{fmtCost(gate.cost_usd)}</span>}
                hint={t('run.costHint')}
              />
            </Card>
            <Card size="small" style={{ borderRadius: RADIUS.lg }}
                  styles={{ body: { padding: 16 } }}>
              <Stat
                tokens={tokens}
                label={t('run.tokens')}
                value={fmtInt(gate.tokens)}
                hint={`${t('run.calls')}: ${fmtInt(gate.cost_calls)}`}
              />
            </Card>
            <Card size="small" style={{ borderRadius: RADIUS.lg }}
                  styles={{ body: { padding: 16 } }}>
              <div data-testid="run-delta-card">
                <div style={{
                  fontSize: FONT.xs, letterSpacing: '0.04em',
                  textTransform: 'uppercase', color: tokens.labelTertiary,
                  marginBlockEnd: 8,
                }}>
                  {t('run.card.delta')}
                </div>
                {prevGate ? (
                  <div data-testid="run-delta" style={{
                    display: 'flex', flexDirection: 'column', gap: 4,
                  }}>
                    <Delta label={t('run.finalScore')} value={scoreDelta} />
                    <Delta label={t('run.rounds')} value={roundsDelta} invert />
                    <Delta label={t('run.cost')} value={costDelta} invert
                           format={(n) => fmtCost(n)} />
                  </div>
                ) : (
                  <Text type="secondary" style={{ fontSize: FONT.sm }}>
                    {t('run.noPrev')}
                  </Text>
                )}
              </div>
            </Card>
          </div>

          {/* ---- receipts: the per-round table ------------------------- */}
          <Card
            size="small"
            style={{ borderRadius: RADIUS.lg, marginBlockEnd: 16 }}
            styles={{ body: { paddingTop: 8 } }}
            title={t('run.gateReport')}
            extra={
              <Space wrap size={6}>
                <Button
                  size="small" icon={<EyeOutlined />} data-testid="run-view-report"
                  onClick={() => window.open(reportUrl(sessions[0]?.session_id || ''), '_blank')}
                >
                  {t('run.view')}
                </Button>
                <Button
                  size="small" icon={<DownloadOutlined />} data-testid="run-download-html"
                  href={reportUrl(sessions[0]?.session_id || '', 'html', true)}
                >
                  HTML
                </Button>
                <Button size="small" icon={<DownloadOutlined />}
                        href={reportUrl(sessions[0]?.session_id || '', 'md', true)}>
                  Markdown
                </Button>
                <Button size="small" icon={<CopyOutlined />} onClick={() => void copyBadge()}
                        data-testid="run-copy-badge">
                  {t('run.copyBadge')}
                </Button>
              </Space>
            }
          >
            <Paragraph style={{ marginBlockEnd: 8, marginBlockStart: 4 }}>
              <Text code style={{ fontSize: FONT.sm }}>{gate.badge}</Text>
            </Paragraph>
            <Table<GateRound>
              size="small"
              rowKey="round"
              data-testid="run-rounds-table"
              pagination={false}
              dataSource={gate.rounds}
              columns={[
                { title: t('run.th.round'), dataIndex: 'round', width: 70,
                  render: (v: number) => `R${v}` },
                { title: t('run.th.score'), dataIndex: 'score', width: 80,
                  render: (v: number) => (
                    <span style={{ fontVariantNumeric: 'tabular-nums' }}>{v}</span>
                  ) },
                { title: t('run.th.verdict'), dataIndex: 'approve', width: 110,
                  render: (ok: boolean) =>
                    ok ? <Tag color="success">{t('run.approved')}</Tag>
                       : <Tag color="error">{t('run.rejectedTag')}</Tag> },
                { title: t('run.th.issues'), key: 'issues', width: 80,
                  render: (_: unknown, r: GateRound) => r.issues.length },
                { title: t('run.th.summary'), key: 'summary',
                  render: (_: unknown, r: GateRound) => (
                    <Text type="secondary" style={{ fontSize: FONT.xs }}>
                      {(r.coder_summary || r.summary || '').slice(0, 120)}
                    </Text>
                  ) },
              ]}
            />
          </Card>

          {/* ---- start a run ------------------------------------------- */}
          <Card
            size="small"
            style={{ borderRadius: RADIUS.lg }}
            title={<Space size={8}><ThunderboltOutlined />{t('run.startTitle')}</Space>}
          >
            <TextArea
              data-testid="run-requirement"
              rows={2}
              value={requirement}
              onChange={(e) => setRequirement(e.target.value)}
              placeholder={t('run.startPlaceholder')}
              disabled={loop?.running}
              style={{ borderRadius: RADIUS.md }}
            />
            <div style={{
              display: 'flex', alignItems: 'center', gap: 12,
              marginBlockStart: 10, flexWrap: 'wrap',
            }}>
              <Button
                type="primary"
                icon={<PlayCircleOutlined />}
                loading={starting}
                disabled={loop?.running || !requirement.trim()}
                onClick={() => void start()}
                data-testid="run-start"
              >
                {t('run.start')}
              </Button>
              {loop?.running ? (
                <Text type="secondary" style={{ fontSize: FONT.sm }}>{t('run.running')}</Text>
              ) : null}
              {selected?.work_dir ? (
                <Text type="secondary" style={{
                  fontSize: FONT.xs, marginInlineStart: 'auto',
                  overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap',
                  maxWidth: '48%',
                }}>
                  {selected.work_dir}
                </Text>
              ) : null}
            </div>
          </Card>
        </>
      ) : null}
    </PageShell>
  );
};

export default Run;
