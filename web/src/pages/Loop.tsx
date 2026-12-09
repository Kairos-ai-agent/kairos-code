import { formatError } from '../utils/formatError';
import React, { useEffect, useState, useCallback, useRef } from 'react';
import {
  Card, Row, Col, Input, Button, List, Tag, Typography, Space, Avatar, Badge, message, Progress,
} from 'antd';
import {
  SendOutlined, RobotOutlined, ReloadOutlined, StopOutlined, PlayCircleOutlined,
  CheckCircleOutlined, CloseCircleOutlined, CodeOutlined, FileTextOutlined,
  CheckOutlined, BarChartOutlined, BranchesOutlined, QuestionCircleOutlined,
  UndoOutlined, BulbOutlined, ThunderboltOutlined,
} from '@ant-design/icons';
import { Modal, Tabs, Tooltip, Select, Alert } from 'antd';
import MermaidRenderer from '../components/MermaidRenderer';
import PlanPanel from '../components/PlanPanel';
import PlanHistoryPanel from '../components/PlanHistoryPanel';
import CostDashboard from '../components/CostDashboard';
import EvalPanel from '../components/EvalPanel';
import TrendPanel from '../components/TrendPanel';
import SkillSearchPalette from '../components/SkillSearchPalette';
import SkeletonPanel from '../components/SkeletonPanel';
import api, { revertFile } from '../api/client';
import { useAgentStore } from '../stores/agentStore';
import { onWebSocketMessage, onWebSocketState } from '../api/client';
import { useT } from '../i18n';
import type { AgentState, Message } from '../types';
import { useThemeTokens } from '../hooks/useThemeTokens';

const { Title, Text } = Typography;
const { TextArea } = Input;

interface LoopState {
  running: boolean;
  session_id?: string;
  round: number;
  last_score: number;
  last_approve: boolean;
  no_progress_count: number;
  history: any[];
}

interface PlanState {
  pending: boolean;
  decision: string | null;
  text: string;
  round: number;
}

interface Issue {
  category: string;
  severity: string;
  file?: string;
  line?: number;
  description: string;
  fix_instruction: string;
  _source_reviewer?: string;
}

interface Stats {
  running: boolean;
  rounds: Array<{ round: number; score: number; approve: boolean;
                  issues: number; summary: string; ts: number }>;
  score_window: number[];
  total_tokens_used: number;
  approximate_cost_usd: number;
  infra_failure_streak: number;
  no_progress_count: number;
}

interface PlanViz {
  mermaid: string;
  file_tree: string;
  round: number;
}

interface AskState {
  pending: boolean;
  question: string;
  context: string;
  round: number;
}

interface Checkpoint {
  sha: string;
  round: number;
  score: number;
  approved: boolean;
  summary: string;
  ts: number;
}

const roleAvatars: Record<string, string> = {
  coder: '🛠️',
  reviewer: '🔍',
};

const statusColors: Record<string, string> = {
  idle: 'tokens.success',
  thinking: '#faad14',
  acting: '#1677ff',
  error: '#ff4d4f',
};

const severityColor: Record<string, string> = {
  CRITICAL: 'red',
  MAJOR: 'orange',
  MINOR: 'blue',
  SUGGESTION: 'green',
};

/** Agent status values coming from the store → i18n keys. */
const agentStatusKeys: Record<string, string> = {
  idle: 'loop.agentStatus.idle',
  thinking: 'loop.agentStatus.thinking',
  acting: 'loop.agentStatus.acting',
  error: 'loop.agentStatus.error',
};

// Project status arrives from the backend as a plain string; map the known
// values so the tag is localised, and fall back to the raw value otherwise.
const projectStatusKeys: Record<string, string> = {
  active: 'loop.project.status.active',
  idle: 'loop.project.status.idle',
  running: 'loop.project.status.running',
  done: 'loop.project.status.done',
  completed: 'loop.project.status.completed',
  failed: 'loop.project.status.failed',
  paused: 'loop.project.status.paused',
  archived: 'loop.project.status.archived',
};

const Loop: React.FC = () => {
  const agents = useAgentStore((s) => s.agents);
  const messages = useAgentStore((s) => s.messages);
  const setAgents = useAgentStore((s) => s.setAgents);
  const setMessages = useAgentStore((s) => s.setMessages);
  const t = useT();
  const tokens = useThemeTokens();
  const [projects, setProjects] = useState<any[]>([]);
  const [selectedProject, setSelectedProject] = useState<string | null>(null);
  const [requirement, setRequirement] = useState('');
  const [starting, setStarting] = useState(false);
  const [stopping, setStopping] = useState(false);
  const [loop, setLoop] = useState<LoopState | null>(null);
  const [plan, setPlan] = useState<PlanState | null>(null);
  const [wsOpen, setWsOpen] = useState(false);
  // Per-agent stream buffer. Cleared when a new turn begins (we detect
  // "thinking" event as the start signal — a cleaner approach is to
  // timestamp on each event and reset on >2s gap, but thinking events
  // are reliable enough).
  const [streamBuffer, setStreamBuffer] = useState<Record<string, string>>({});
  const lastChunkTs = useRef<Record<string, number>>({});
  const [stats, setStats] = useState<Stats | null>(null);
  const [planViz, setPlanViz] = useState<PlanViz | null>(null);
  const [ask, setAsk] = useState<AskState | null>(null);
  const [askAnswer, setAskAnswer] = useState('');
  const [checkpoints, setCheckpoints] = useState<Checkpoint[]>([]);
  const [diffFromRound, setDiffFromRound] = useState<number>(0);
  const [diffToRound, setDiffToRound] = useState<number>(0);
  const [diffPatch, setDiffPatch] = useState<string>('');
  const [diffFiles, setDiffFiles] = useState<Array<{ path: string; added: number; removed: number }>>([]);
  const [precheckHint, setPrecheckHint] = useState<{ summary: string; fixes: any[]; ts: number } | null>(null);
  // Auto-dismiss timer id; cleared on new hint so the latest one stays visible.
  const precheckTimerRef = useRef<number | null>(null);
  const activityRef = useRef<HTMLDivElement>(null);

  const coder = agents.find((a) => a.role === 'coder');
  const reviewer = agents.find((a) => a.role === 'reviewer');

  // Poll loop state for current project every 2s.
  useEffect(() => {
    if (!selectedProject) return;
    let cancelled = false;
    const tick = async () => {
      try {
        const [loopR, planR, statsR, askR, cpR] = await Promise.all([
          api.get(`/projects/${selectedProject}/loop`),
          api.get(`/projects/${selectedProject}/plan`),
          api.get(`/projects/${selectedProject}/stats`).catch(() => null),
          api.get(`/projects/${selectedProject}/ask`).catch(() => null),
          api.get(`/projects/${selectedProject}/checkpoints`).catch(() => null),
        ]);
        if (!cancelled) {
          setLoop(loopR.data);
          setPlan(planR.data);
          if (statsR) setStats(statsR.data);
          if (askR) setAsk(askR.data);
          if (cpR) setCheckpoints(cpR.data.checkpoints || []);
          if (planR.data?.pending || planR.data?.text) {
            const vizR = await api
              .get(`/projects/${selectedProject}/plan/visualization`)
              .catch(() => null);
            if (vizR && !cancelled) setPlanViz(vizR.data);
          }
        }
      } catch (e) { /* ignore */ }
    };
    tick();
    const id = setInterval(tick, 2000);
    return () => { cancelled = true; clearInterval(id); };
  }, [selectedProject]);

  const loadDiff = useCallback(async (from: number, to: number) => {
    if (!selectedProject) return;
    try {
      const r = await api.get(`/projects/${selectedProject}/checkpoints/diff`, {
        params: { from_round: from, to_round: to },
      });
      setDiffPatch(r.data.patch || '');
      setDiffFromRound(from);
      setDiffToRound(to);
    } catch { /* ignore */ }
  }, [selectedProject]);

  const submitAskAnswer = useCallback(async () => {
    if (!selectedProject || !askAnswer.trim()) return;
    try {
      await api.post(`/projects/${selectedProject}/ask/answer`,
        { answer: askAnswer });
      setAskAnswer('');
      message.success(t('loop.ask.answerSent'));
    } catch (e: any) {
      message.error(e?.message || t('loop.ask.answerFailed'));
    }
  }, [selectedProject, askAnswer]);


  const revertOneFile = useCallback(async (sha: string, path: string) => {
    if (!selectedProject) return;
    Modal.confirm({
      title: t('loop.revert.title', { path }),
      content: t('loop.revert.content', { sha: sha.slice(0, 8) }),
      okText: t('loop.revert.ok'),
      okButtonProps: { danger: true },
      onOk: async () => {
        try {
          await revertFile(selectedProject, sha, path);
          message.success(t('loop.revert.success', { path }));
        } catch (e: any) {
          message.error(e?.message || t('loop.revert.failed'));
        }
      },
    });
  }, [selectedProject]);
  const rollbackTo = useCallback(async (sha: string) => {
    if (!selectedProject) return;
    Modal.confirm({
      title: t('loop.rollback.title'),
      content: t('loop.rollback.content'),
      okText: t('loop.rollback.ok'),
      okButtonProps: { danger: true },
      onOk: async () => {
        try {
          await api.post(`/projects/${selectedProject}/checkpoints/restore`, { sha });
          message.success(t('loop.rollback.success'));
        } catch (e: any) {
          message.error(e?.message || t('loop.rollback.failed'));
        }
      },
    });
  }, [selectedProject]);

  // Load projects.
  useEffect(() => {
    api.get('/projects').then((r) => setProjects(r.data.projects || []))
      .catch(() => {});
  }, []);

  // WS → update agents + messages + live stream buffer.
  useEffect(() => {
    const unsubMsg = onWebSocketMessage((data) => {
      if (data.type === 'agent_update' && data.agents) setAgents(data.agents);
      if (data.type === 'activity') {
        api.get('/messages?limit=200').then((r) => setMessages(r.data.messages || []))
          .catch(() => {});
      }
      // Live stream delta from the LLM. We append per-sender into a buffer
      // keyed by agent_id so each agent's typewriter stays independent.
      if (data.type === 'activity' && data.message?.topic === 'stream.chunk') {
        const m = data.message;
        const sender = m.sender;
        const prev = lastChunkTs.current[sender] || 0;
        lastChunkTs.current[sender] = Date.now();
        setStreamBuffer((b) => ({
          ...b,
          // If >5s since last chunk for this sender, treat it as a new
          // chunked run and clear. Otherwise append.
          [sender]: (Date.now() - prev > 5000 ? '' : (b[sender] || '')) + (m.content || ''),
        }));
      }
      // When Coder starts a new "thinking" turn, clear that agent's buffer
      // so the new turn's text replaces the old one cleanly.
      if (data.type === 'activity' && data.message?.topic === 'agent.thinking') {
        const sender = data.message.sender;
        setStreamBuffer((b) => ({ ...b, [sender]: '' }));
      }
      // Pre-check events: surface lint/test failures + auto-detected fixes as a banner.
      // loop.precheck_failed = summary (always present when something failed).
      // loop.precheck_fixable = JSON list of detected patterns (ModuleNotFoundError,
      // port-in-use, etc.) that the Coder can fix in 1 turn.
      if (data.type === 'activity') {
        const m = data.message;
        if (m?.topic === 'loop.precheck_failed') {
          setPrecheckHint({
            summary: m.content || t('loop.precheck.failed'),
            fixes: [],
            ts: Date.now(),
          });
        } else if (m?.topic === 'loop.precheck_fixable') {
          let fixes: any[] = [];
          try { fixes = JSON.parse(m.content || '[]'); } catch { fixes = []; }
          setPrecheckHint({
            summary: t('loop.precheck.fixable', { n: fixes.length }),
            fixes,
            ts: Date.now(),
          });
        // Auto-dismiss after 60s; replace any prior timer so the newest one wins.
        if ((m?.topic === 'loop.precheck_failed' || m?.topic === 'loop.precheck_fixable')
            && typeof window !== 'undefined') {
          if (precheckTimerRef.current) window.clearTimeout(precheckTimerRef.current);
          precheckTimerRef.current = window.setTimeout(() => setPrecheckHint(null), 60000);
        }
        // A run reached its terminal event: refresh the project list so the row
        // stops showing 运行中 the moment the panel leaves it. The row renders
        // the persisted project status and this page loads /projects once, so
        // without this the stale marker would linger until a manual reload.
        if (m?.topic === 'skeleton.ended' || m?.topic === 'loop.ended') {
          api.get('/projects').then((r) => setProjects(r.data.projects || []))
            .catch(() => {});
        }
      }
      }
    });
    const unsubState = onWebSocketState((s) => {
      setWsOpen(s === 'open');
      if (s === 'open') {
        api.get('/agents').then((r) => setAgents(r.data.agents || [])).catch(() => {});
        api.get('/messages?limit=200').then((r) => setMessages(r.data.messages || []))
          .catch(() => {});
      }
    });
    return () => { unsubMsg(); unsubState(); };
  }, [setAgents, setMessages]);

  // Auto-scroll activity to bottom (newest at end).
  useEffect(() => {
    if (activityRef.current) {
      activityRef.current.scrollTop = activityRef.current.scrollHeight;
    }
  }, [messages]);

  const handleStart = async () => {
    if (!selectedProject || !requirement.trim()) {
      message.warning(t('loop.start.needRequirement'));
      return;
    }
    setStarting(true);
    try {
      await api.post(`/projects/${selectedProject}/start`, { requirement });
      message.success(t('loop.start.success'));
    } catch (e: any) {
      message.error(e?.response?.data?.detail || t('loop.start.failed'));
    } finally {
      setStarting(false);
    }
  };

  const handleStop = async () => {
    if (!selectedProject) return;
    setStopping(true);
    try {
      await api.post(`/projects/${selectedProject}/stop`);
      message.success(t('loop.stop.success'));
    } catch (e: any) {
      message.error(e?.response?.data?.detail || t('loop.stop.failed'));
    } finally {
      setStopping(false);
    }
  };

  const handleApprovePlan = async () => {
    if (!selectedProject) return;
    try {
      await api.post(`/projects/${selectedProject}/plan/approve`);
      message.success(t('loop.plan.approved'));
    } catch (e: any) {
      message.error(e?.response?.data?.detail || t('loop.plan.approveFailed'));
    }
  };

  const handleRejectPlan = async () => {
    if (!selectedProject) return;
    try {
      await api.post(`/projects/${selectedProject}/plan/reject`);
      message.warning(t('loop.plan.rejected'));
    } catch (e: any) {
      message.error(e?.response?.data?.detail || t('loop.plan.rejectFailed'));
    }
  };

  const lastRound = loop?.history?.[loop.history.length - 1];
  const lastIssues: Issue[] = lastRound?.review?.issues || [];
  const lastSummary = lastRound?.review?.summary || '';

  return (
    <div style={{ height: '100%', minHeight: 0, overflow: 'auto',
                  display: 'flex', flexDirection: 'column' }}>
      <SkillSearchPalette />
      <Space style={{ marginBottom: 12 }}>
        <Title level={3} style={{ margin: 0 }}>{t('loop.title')}</Title>
        <Tag color={loop?.running ? 'processing' : 'default'}>
          {loop?.running
            ? t('loop.status.running', { n: loop.round })
            : (loop ? t('loop.status.stoppedAt', { n: loop.round }) : t('loop.status.idle'))}
        </Tag>
        {loop && (
          <Tag color={loop.last_approve ? 'green' : 'orange'}>
            {loop.last_approve
              ? t('loop.tags.noBugs')
              : t('loop.tags.bugCount', { n: lastRound?.issues ?? lastIssues.length })}
          </Tag>
        )}
        {loop && loop.no_progress_count > 0 && (
          <Tag color="red">{t('loop.tags.noProgress', { n: loop.no_progress_count, max: 3 })}</Tag>
        )}
      </Space>

      {/* PLAN APPROVAL CARD — only visible while plan is pending. */}
      {plan?.pending && (
        <Card
          size="small"
          style={{ marginBottom: 12, borderColor: '#faad14' }}
          title={
            <Space>
              <FileTextOutlined style={{ color: '#faad14' }} />
              <Text strong>{t('loop.plan.title')}</Text>
            </Space>
          }
          extra={
            <Space>
              <Button danger icon={<CloseCircleOutlined />} onClick={handleRejectPlan}>
                {t('loop.plan.reject')}
              </Button>
              <Button type="primary" icon={<CheckOutlined />} onClick={handleApprovePlan}>
                {t('loop.plan.approve')}
              </Button>
            </Space>
          }
          bodyStyle={{ padding: 12, maxHeight: 240, overflow: 'auto' }}
        >
          <pre style={{
            margin: 0, fontSize: 12, whiteSpace: 'pre-wrap',
            fontFamily: 'monospace', color: '#d9d9d9',
          }}>
            {plan.text || t('loop.plan.empty')}
          </pre>
        </Card>
      )}

      {/* The three role cards share the column grid of the row below — projects
          over the activity stream, coder over stats, reviewer over review — so
          the dividers line up instead of landing 40px apart, and stretch so the
          row has one bottom edge rather than three. */}
      <div style={{ display: 'flex', gap: 12, marginBottom: 12,
                    alignItems: 'stretch' }}>
        <div style={{ flex: '1 0 320px', minWidth: 320 }}>
          <Card title={t('common.projects')} size="small" style={{ height: '100%' }} bodyStyle={{ padding: 4, maxHeight: 64, overflow: 'auto' }}>
            <List
              size="small"
              dataSource={projects}
              renderItem={(p: any) => (
                <List.Item
                  onClick={() => setSelectedProject(p.id)}
                  style={{
                    cursor: 'pointer',
                    background: selectedProject === p.id ? '#177ddc22' : undefined,
                    padding: '4px 8px',
                  }}
                >
                  <Space direction="vertical" size={0}>
                    <Text strong style={{ fontSize: 13 }}>{p.name}</Text>
                    <Tag style={{ fontSize: 12, margin: 0 }}>
                      {projectStatusKeys[p.status]
                        ? t(projectStatusKeys[p.status]) : p.status}
                    </Tag>
                  </Space>
                </List.Item>
              )}
            />
          </Card>
        </div>
        <div style={{ flex: '0 1 380px', minWidth: 280 }}>
          <Card title={t('loop.role.coder')} size="small" style={{ height: '100%' }}>
            <Space direction="vertical" size={4} style={{ width: '100%' }}>
              <Space>
                <Badge dot color={statusColors[coder?.status || 'idle'] || '#d9d9d9'}>
                  <Avatar style={{ background: '#1f1f1f' }}>{roleAvatars.coder}</Avatar>
                </Badge>
                <Text strong>{coder?.name || t('loop.role.coder')}</Text>
                <Tag color={coder?.status === 'idle' ? 'default' : 'processing'}>
                  {t(agentStatusKeys[coder?.status || 'idle'] || 'common.unknown')}
                </Tag>
                {coder?.current_turn && coder?.total_turns ? (
                  <Tag color="cyan">{coder.current_turn}/{coder.total_turns}</Tag>
                ) : null}
                {coder?.current_tool ? (
                  <Tag color="geekblue">{coder.current_tool}</Tag>
                ) : null}
              </Space>
              <Text type="secondary" style={{ fontSize: 12 }}>{coder?.model || ''}</Text>
              {/* Live stream preview. Empty when agent isn't generating. */}
              {streamBuffer[coder?.agent_id || ''] && (
                <div style={{
                  marginTop: 4, padding: 6, background: '#0a0a0a',
                  border: '1px solid #303030', borderRadius: 4,
                  fontSize: 12, fontFamily: 'monospace',
                  whiteSpace: 'pre-wrap', wordBreak: 'break-word',
                  maxHeight: 120, overflow: 'auto',
                }}>
                  {streamBuffer[coder!.agent_id]}
                </div>
              )}
            </Space>
          </Card>
        </div>
        <div style={{ flex: '0 1 360px', minWidth: 260 }}>
          <Card title={t('loop.role.reviewer')} size="small" style={{ height: '100%' }}>
            <Space direction="vertical" size={4} style={{ width: '100%' }}>
              <Space>
                <Badge dot color={statusColors[reviewer?.status || 'idle'] || '#d9d9d9'}>
                  <Avatar style={{ background: '#1f1f1f' }}>{roleAvatars.reviewer}</Avatar>
                </Badge>
                <Text strong>{reviewer?.name || t('loop.role.reviewer')}</Text>
                <Tag color={reviewer?.status === 'idle' ? 'default' : 'processing'}>
                  {t(agentStatusKeys[reviewer?.status || 'idle'] || 'common.unknown')}
                </Tag>
                {reviewer?.current_tool ? (
                  <Tag color="geekblue">{reviewer.current_tool}</Tag>
                ) : null}
              </Space>
              <Text type="secondary" style={{ fontSize: 12 }}>{reviewer?.model || ''}</Text>
            </Space>
          </Card>
        </div>
      </div>

      <div style={{ flex: 1, display: 'flex', gap: 12, minHeight: 0 }}>
        {/* Center: activity stream */}
        <div style={{ flex: '1 0 320px', minWidth: 320, display: 'flex',
                      flexDirection: 'column', gap: 12, minHeight: 0 }}>
          {precheckHint && (
            <Alert
              type={precheckHint.fixes.length > 0 ? 'warning' : 'error'}
              showIcon
              closable
              onClose={() => setPrecheckHint(null)}
              message={precheckHint.summary}
              description={
                precheckHint.fixes.length > 0 ? (
                  <ul style={{ margin: 0, paddingInlineStart: 18, fontSize: 12 }}>
                  {precheckHint.fixes.map((f, idx) => (
                    <li key={idx}>
                      <Text code style={{ fontSize: 12 }}>{f.kind}</Text>
                      : {f.match?.slice(0, 120)}
                      {' → '}<Text type='success'>{f.fix_instruction}</Text>
                    </li>
                  ))}
                </ul>
              ) : null
            }
            style={{ flexShrink: 0 }}
          />
        )}
          <Card
            title={
              <Space>
                <span>{t('loop.activity')}</span>
                {loop?.running ? <Tag color="processing">{t('loop.live')}</Tag> : null}
              </Space>
            }
            size="small"
            style={{ flex: 1, minHeight: 0 }}
            bodyStyle={{ padding: 0, height: 'calc(100% - 40px)', overflow: 'hidden' }}
          >
            <div ref={activityRef} style={{ height: '100%', overflow: 'auto', padding: '8px 12px' }}>
              {messages.length === 0 ? (
                <div style={{ textAlign: 'center', padding: '40px 0', color: '#666' }}>
                  <RobotOutlined style={{ fontSize: 36, marginBottom: 8 }} />
                  <div style={{ fontSize: 13 }}>{t('loop.activity.empty')}</div>
                </div>
              ) : (
                messages.map((msg, i) => {
                  const agentName = agents.find((a) => a.agent_id === msg.sender)?.name || msg.sender;
                  return (
                    <div key={msg.id || i} style={{
                      padding: '6px 8px',
                      borderBottom: '1px solid #303030',
                      fontSize: 12,
                    }}>
                      <Space size={6} style={{ marginBottom: 2 }}>
                        <Text strong style={{ fontSize: 12 }}>{agentName}</Text>
                        <Text type="secondary" style={{ fontSize: 12 }}>
                          {new Date(msg.timestamp * 1000).toLocaleTimeString()}
                        </Text>
                        <Tag style={{ fontSize: 12, margin: 0, padding: '0 4px' }}
                          color={
                            msg.msg_type === 'error' ? 'red'
                            : msg.msg_type === 'result' ? 'green'
                            : msg.msg_type === 'warning' ? 'orange'
                            : 'blue'
                          }>
                          {msg.topic}
                        </Tag>
                      </Space>
                      <div style={{ color: '#d9d9d9', wordBreak: 'break-word', whiteSpace: 'pre-wrap' }}>
                        {typeof msg.content === 'string'
                          ? msg.content.slice(0, 600)
                          : JSON.stringify(msg.content).slice(0, 600)}
                      </div>
                    </div>
                  );
                })
              )}
            </div>
          </Card>

          {/* Start / Stop controls. The textarea gets a row of its own and the
              button a row of its own: side by side, the textarea was squeezed to
              a few dozen pixels — the column is sized by the window (the shell's
              task rail takes 360px of every page) and an autoSize textarea has
              no intrinsic width to defend itself with. */}
          <Card size="small" bodyStyle={{ padding: 8 }}>
            <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
              <TextArea
                style={{ width: '100%' }}
                value={requirement}
                onChange={(e) => setRequirement(e.target.value)}
                placeholder={t('loop.requirement.placeholder')}
                autoSize={{ minRows: 1, maxRows: 3 }}
                disabled={loop?.running}
                onPressEnter={(e) => { if (!e.shiftKey && !loop?.running) { e.preventDefault(); handleStart(); } }}
              />
              <div style={{ display: 'flex', justifyContent: 'flex-end' }}>
                {loop?.running ? (
                  <Button danger icon={<StopOutlined />} onClick={handleStop} loading={stopping}>
                    {t('common.stop')}
                  </Button>
                ) : (
                  <Button type="primary" icon={<PlayCircleOutlined />} onClick={handleStart} loading={starting}>
                    {t('loop.start.button')}
                  </Button>
                )}
              </div>
            </div>
          </Card>
        </div>

        {/* Middle: stats, plan viz, diff, checkpoints */}
        <div style={{ flex: '0 1 380px', minWidth: 280, display: 'flex',
                      flexDirection: 'column', gap: 8, minHeight: 0,
                      overflowY: 'auto' }}>

          {/* General-skeleton run — the non-code path of POST /{id}/start.
              Reads GET /{id}/skeleton (status + per-criterion Verdict). */}
          <SkeletonPanel projectId={selectedProject} />

          {/* Bug chart + cost */}
          {stats && (
            <Card title={<><BarChartOutlined /> {t('loop.stats.title')}</>} size="small"
                  bodyStyle={{ padding: 8 }}>
              <Space direction="vertical" size={4} style={{ width: '100%' }}>
                <div style={{ fontSize: 12, color: '#aaa' }}>
                  {t('loop.stats.tokens', {
                    tokens: stats.total_tokens_used.toLocaleString(),
                    cost: stats.approximate_cost_usd.toFixed(4),
                  })}
                </div>
                <div style={{ fontSize: 12, color: '#aaa' }}>
                  {t('loop.stats.counters', {
                    streak: stats.infra_failure_streak,
                    noProgress: stats.no_progress_count,
                  })}
                </div>
                {stats.rounds.length > 0 && (
                  <div style={{
                    height: 60, display: 'flex', alignItems: 'flex-end',
                    gap: 2, marginTop: 4,
                  }}>
                    {stats.rounds.map((r) => (
                      <Tooltip key={r.round}
                               title={t('loop.history.roundTooltip', { round: r.round, bugs: r.issues })
                                 + (r.approve ? t('loop.history.passed') : '')}>
                        <div style={{
                          flex: 1,
                          height: Math.max(4, r.score) + '%',
                          background: r.approve ? 'tokens.success'
                            : r.score >= 60 ? '#faad14' : '#ff4d4f',
                          borderRadius: 4,
                        }} />
                      </Tooltip>
                    ))}
                  </div>
                )}
              </Space>
            </Card>
          )}

          {/* Plan visualization */}
          {planViz && planViz.mermaid && (
            <Card title={<><BranchesOutlined /> {t('loop.plan.viz')}</>} size="small"
                  bodyStyle={{ padding: 8 }}>
              <Tabs size="small" items={[
                {
                  key: 'graph',
                  label: t('loop.plan.tab.diagram'),
                  children: (
                    <MermaidRenderer source={planViz.mermaid} />
                  ),
                },
                {
                  key: 'tree',
                  label: t('common.files'),
                  children: (
                    <>
                    {diffFiles.length > 0 && (
                <div style={{ maxHeight: 140, overflow: 'auto', marginBottom: 6 }}>
                  {diffFiles.map((f) => (
                    <div key={f.path} style={{ display: 'flex', alignItems: 'center', gap: 6, fontSize: 12, padding: '2px 0' }}>
                      <span style={{ flex: 1, color: '#d9d9d9', fontFamily: 'monospace' }}>{f.path}</span>
                      <span style={{ color: 'tokens.success' }}>+{f.added}</span>
                      <span style={{ color: '#ff4d4f' }}>-{f.removed}</span>
                      {checkpoints.length > 0 && (
                        <Tooltip title={t('loop.revert.tooltip', { round: checkpoints[0].round })}>
                          <Button size='small' type='text' danger icon={<UndoOutlined />}
                            onClick={() => revertOneFile(checkpoints[0].sha, f.path)} />
                        </Tooltip>
                      )}
                    </div>
                  ))}
                </div>
              )}
              <pre style={{
                      fontSize: 12, background: '#1a1a1a', padding: 8,
                      borderRadius: 4, maxHeight: 200, overflow: 'auto',
                      color: '#d9d9d9', whiteSpace: 'pre-wrap',
                    }}>{planViz.file_tree}</pre>
                    </>
                  ),
                },
              ]} />
            </Card>
          )}

          {/* Round 13: live TodoWrite-style plan checklist. */}
          <div style={{ marginBottom: 12 }}>
            <PlanPanel messages={messages} />
          </div>

          {/* Round 14: plan history timeline — the diff between
              each round's plan snapshot. Sourced from session.history
              (R12.2 added the per-round plan field). */}
          {loop?.history && Array.isArray(loop.history) && loop.history.length > 0 && (
            <div style={{ marginBottom: 12 }}>
              <PlanHistoryPanel history={loop.history} />
            </div>
          )}

          {/* Round 16: cost dashboard. Reads from /api/cost/summary
              + /api/cost/recent (litellm cost_callback logs in
              kairos/cost.py). Polls every 30s. */}
          <div style={{ marginBottom: 12 }}>
            <CostDashboard />
          </div>

          {/* Round 25: trend panel — multi-run pass_rate / cost
              over time, plus a per-case flaky list. Kept ABOVE the eval panel:
              it is the first thing you look at in this column, and below the
              eval panel it fell past the fold on a 1000px-tall window. */}
          <div style={{ marginBottom: 12 }}>
            <TrendPanel />
          </div>

          {/* Round 19: eval panel — list datasets, record/replay/derive
              from the web without touching the CLI. */}
          <div style={{ marginBottom: 12 }}>
            <EvalPanel />
          </div>

          {/* Diff viewer */}
          {checkpoints.length >= 2 && (
            <Card title={t('loop.diff.title')} size="small" bodyStyle={{ padding: 8 }}>
              <Space size={4} style={{ marginBottom: 6 }}>
                <Select size="small" style={{ width: 80 }}
                        value={diffFromRound}
                        onChange={(v) => loadDiff(v, diffToRound || checkpoints[0].round)}
                        options={checkpoints.map((c) => ({
                          value: c.round, label: 'R' + c.round,
                        }))} />
                <span style={{ color: '#aaa' }}>{'->'}</span>
                <Select size="small" style={{ width: 80 }}
                        value={diffToRound}
                        onChange={(v) => loadDiff(diffFromRound || checkpoints[checkpoints.length - 2].round, v)}
                        options={checkpoints.map((c) => ({
                          value: c.round, label: 'R' + c.round,
                        }))} />
              </Space>
              {diffFiles.length > 0 && (
                <div style={{ maxHeight: 140, overflow: 'auto', marginBottom: 6 }}>
                  {diffFiles.map((f) => (
                    <div key={f.path} style={{ display: 'flex', alignItems: 'center', gap: 6, fontSize: 12, padding: '2px 0' }}>
                      <span style={{ flex: 1, color: '#d9d9d9', fontFamily: 'monospace' }}>{f.path}</span>
                      <span style={{ color: 'tokens.success' }}>+{f.added}</span>
                      <span style={{ color: '#ff4d4f' }}>-{f.removed}</span>
                      {checkpoints.length > 0 && (
                        <Tooltip title={t('loop.revert.tooltip', { round: checkpoints[0].round })}>
                          <Button size='small' type='text' danger icon={<UndoOutlined />}
                            onClick={() => revertOneFile(checkpoints[0].sha, f.path)} />
                        </Tooltip>
                      )}
                    </div>
                  ))}
                </div>
              )}
              <pre style={{
                fontSize: 12, background: '#1a1a1a', padding: 6,
                borderRadius: 4, maxHeight: 220, overflow: 'auto',
                color: '#d9d9d9', whiteSpace: 'pre-wrap',
              }}>{diffPatch || t('loop.diff.empty')}</pre>
            </Card>
          )}

          {/* Checkpoint rollback */}
          {checkpoints.length > 0 && (
            <Card title={t('loop.checkpoints.title')} size="small"
                  bodyStyle={{ padding: 8, maxHeight: 180, overflow: 'auto' }}>
              <List size="small" dataSource={checkpoints}
                    renderItem={(cp) => (
                <List.Item style={{ padding: '4px 0' }}
                  actions={[
                    <Tooltip key="rb" title={t('loop.checkpoints.rollbackTooltip')}>
                      <Button size="small" danger icon={<UndoOutlined />}
                              onClick={() => rollbackTo(cp.sha)} />
                    </Tooltip>,
                  ]}>
                  <List.Item.Meta
                    avatar={<Tag color={cp.approved ? 'green' : 'orange'}>{cp.round}</Tag>}
                    title={<span style={{ fontSize: 12 }}>
                      R{cp.round} {cp.approved ? 'OK' : 'X'} ({cp.score})
                    </span>}
                    description={<span style={{ fontSize: 12, color: '#888' }}>
                      {cp.summary.slice(0, 60)}
                    </span>}
                  />
                </List.Item>
              )} />
            </Card>
          )}
        </div>

        {/* Ask-human modal */}
        <Modal
          title={<><QuestionCircleOutlined /> {t('loop.ask.title')}</>}
          open={!!(ask && ask.pending)}
          onCancel={() => setAsk(null)}
          onOk={submitAskAnswer}
          okText={t('loop.ask.send')}
          cancelText={t('loop.ask.ignore')}
        >
          <Space direction="vertical" style={{ width: '100%' }}>
            <Text strong>{ask ? ask.question : ''}</Text>
            {ask && ask.context && (
              <Text type="secondary" style={{ fontSize: 12 }}>
                {ask.context}
              </Text>
            )}
            <TextArea
              value={askAnswer}
              onChange={(e) => setAskAnswer(e.target.value)}
              placeholder={t('loop.ask.placeholder')}
              autoSize={{ minRows: 2, maxRows: 6 }}
            />
          </Space>
        </Modal>

        {/* Right: latest review */}
        <div style={{ flex: '0 1 360px', minWidth: 260, display: 'flex',
                      flexDirection: 'column', gap: 8 }}>
          <Card title={t('loop.review.title')} size="small" style={{ flex: 1, minHeight: 0, overflow: 'auto' }}
            bodyStyle={{ padding: 8 }}>
            {lastIssues.length === 0 && !lastSummary ? (
              <Text type="secondary">{t('loop.review.empty')}</Text>
            ) : (
              <Space direction="vertical" size={8} style={{ width: '100%' }}>
                {lastSummary && (
                  <div style={{ fontSize: 12, color: '#aaa', padding: 4, background: '#1a1a1a', borderRadius: 4 }}>
                    {lastSummary}
                  </div>
                )}
                {lastIssues.map((it, idx) => (
                  <div key={idx} style={{
                    padding: 8, background: '#1a1a1a', borderRadius: 4,
                    borderInlineStart: `3px solid ${
                      it.severity === 'CRITICAL' ? '#ff4d4f'
                      : it.severity === 'MAJOR' ? '#faad14'
                      : it.severity === 'MINOR' ? '#1677ff' : 'tokens.success'
                    }`,
                  }}>
                    <Space size={4} style={{ marginBottom: 4 }}>
                      <Tag color={severityColor[it.severity]} style={{ margin: 0 }}>{it.severity}</Tag>
                      <Text type="secondary" style={{ fontSize: 12 }}>{it.category}</Text>
                    </Space>
                    <div style={{ fontSize: 12, marginBottom: 4 }}>
                      <Text code style={{ fontSize: 12 }}>{it.file}{it.line ? `:${it.line}` : ''}</Text>
                    </div>
                    <div style={{ fontSize: 12, marginBottom: 4 }}>{it.description}</div>
                    <div style={{ fontSize: 12, color: 'tokens.success' }}>
                      <CodeOutlined /> {it.fix_instruction}
                    </div>
                  </div>
                ))}
              </Space>
            )}
          </Card>
        </div>
      </div>
    </div>
  );
};

export default Loop;

