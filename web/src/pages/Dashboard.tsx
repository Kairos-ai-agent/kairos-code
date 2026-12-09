import React, { useEffect, useState } from 'react';
import { useNavigate } from 'react-router-dom';
import { Card, Row, Col, Statistic, Tag, List, Typography, Space, Empty, Button } from 'antd';
import {
  TeamOutlined, ProjectOutlined, MessageOutlined, ThunderboltOutlined,
  DashboardOutlined, RightOutlined,
} from '@ant-design/icons';
import api from '../api/client';
import { useAgentStore } from '../stores/agentStore';
import { useChatStore } from '../stores/chatStore';
import { useT } from '../i18n';
import type { DashboardData, AgentState, Project } from '../types';
import PageShell from '../components/PageShell';
import ZoomModules from '../components/glass/ZoomModules';
import type { ZoomModule } from '../components/glass/ZoomModules';
import { useThemeTokens } from '../hooks/useThemeTokens';

const { Title, Text } = Typography;

const statusColors: Record<string, string> = {
  idle: 'default',
  thinking: 'processing',
  acting: 'processing',
  error: 'error',
};

const roleColors: Record<string, string> = {
  team_leader: 'blue',
  product_manager: 'green',
  architect: 'purple',
  frontend_dev: 'cyan',
  backend_dev: 'orange',
  qa_engineer: 'magenta',
  code_reviewer: 'red',
  devops: 'lime',
};

/**
 * Dashboard — four modules, each of which opens where it stands.
 *
 * The page used to be a static wall of cards: a stats row, an agent grid and a
 * message list, all shouting at the same volume. Now the wall is an index —
 * each module shows a summary, clicking it flies that module open (see
 * `ZoomModules`), and the rest collapse into the dock at the bottom. The data
 * is unchanged; what changed is that the page has one thing in focus at a
 * time instead of four.
 */
const Dashboard: React.FC = () => {
  const [data, setData] = useState<DashboardData | null>(null);
  const [loading, setLoading] = useState(true);
  const { setAgents, setMessages } = useAgentStore();
  const projects = useChatStore((s) => s.projects);
  const setCurrentProject = useChatStore((s) => s.setCurrentProject);
  const navigate = useNavigate();
  const t = useT();
  const tokens = useThemeTokens();

  useEffect(() => {
    const fetchData = async () => {
      try {
        const res = await api.get('/dashboard');
        setData(res.data);
        setAgents(res.data.agents);
        setMessages(res.data.recent_messages);
      } catch (e) {
        if (window.location.hostname === 'localhost') console.error('Failed to load dashboard:', e);
      } finally {
        setLoading(false);
      }
    };
    fetchData();
  }, []);

  const agents: AgentState[] = data?.agents ?? [];
  const messages = data?.recent_messages ?? [];

  const openProject = (p: Project) => {
    setCurrentProject(p);
    navigate('/chat');
  };

  const overviewDetail = (
    <Row gutter={[16, 16]}>
      <Col xs={24} sm={12}>
        <Card>
          <Statistic title={t('common.projects')} value={data?.project_count ?? 0}
                     prefix={<ProjectOutlined />} />
        </Card>
      </Col>
      <Col xs={24} sm={12}>
        <Card>
          <Statistic title={t('dashboard.stat.activeAgents')} value={data?.agent_count ?? 0}
                     prefix={<TeamOutlined />} />
        </Card>
      </Col>
      <Col xs={24} sm={12}>
        <Card>
          <Statistic title={t('dashboard.stat.messages')} value={messages.length}
                     prefix={<MessageOutlined />} />
        </Card>
      </Col>
      <Col xs={24} sm={12}>
        <Card>
          <Statistic title={t('dashboard.stat.systemStatus')}
                     value={t('dashboard.stat.online')}
                     prefix={<ThunderboltOutlined />}
                     valueStyle={{ color: tokens.success }} />
        </Card>
      </Col>
    </Row>
  );

  const projectDetail = projects.length === 0 ? (
    <Empty description={t('dashboard.noProjects')} />
  ) : (
    <List
      dataSource={projects}
      renderItem={(p) => (
        <List.Item
          actions={[
            <Button key="open" type="link" onClick={() => openProject(p)}>
              {t('dashboard.openProject')}
            </Button>,
          ]}
        >
          <List.Item.Meta
            avatar={<ProjectOutlined style={{ color: tokens.labelTertiary }} />}
            title={p.name || p.id}
            description={
              <span style={{ fontSize: 12, color: tokens.labelTertiary }}>
                {p.work_dir || p.workspace || '—'}
              </span>
            }
          />
        </List.Item>
      )}
    />
  );

  const agentDetail = agents.length === 0 ? (
    <Empty description={t('dashboard.noAgents')} />
  ) : (
    <Row gutter={[12, 12]}>
      {agents.map((agent) => (
        <Col xs={24} sm={12} key={agent.agent_id}>
          <Card size="small" hoverable>
            <Space direction="vertical" size={4} style={{ width: '100%' }}>
              <Space wrap>
                <Text strong>{agent.name}</Text>
                <Tag color={roleColors[agent.role] || 'default'}>{agent.role}</Tag>
              </Space>
              <Space wrap>
                <Tag color={statusColors[agent.status]}>{agent.status}</Tag>
                {agent.current_turn && agent.total_turns ? (
                  <Tag color="cyan">{agent.current_turn}/{agent.total_turns}</Tag>
                ) : null}
                {agent.current_tool ? (
                  <Tag color="geekblue">{agent.current_tool}</Tag>
                ) : null}
                <Text type="secondary" style={{ fontSize: 12 }}>{agent.model}</Text>
              </Space>
              {agent.current_task && (
                <Text type="secondary" style={{ fontSize: 12 }}>
                  {t('dashboard.task', { task: agent.current_task })}
                </Text>
              )}
            </Space>
          </Card>
        </Col>
      ))}
    </Row>
  );

  const messageDetail = messages.length === 0 ? (
    <Empty description={t('dashboard.noMessages')} />
  ) : (
    <List
      size="small"
      dataSource={[...messages].slice(-40).reverse()}
      renderItem={(msg: any) => (
        <List.Item>
          <Space direction="vertical" size={0} style={{ width: '100%' }}>
            <Space>
              <Tag color="blue">{msg.sender}</Tag>
              <Text type="secondary" style={{ fontSize: 12 }}>
                {new Date(msg.timestamp * 1000).toLocaleTimeString()}
              </Text>
            </Space>
            <Text style={{ fontSize: 13 }}>
              {typeof msg.content === 'string'
                ? msg.content.slice(0, 400)
                : JSON.stringify(msg.content).slice(0, 400)}
            </Text>
          </Space>
        </List.Item>
      )}
    />
  );

  const lastMessage = messages.length > 0 ? messages[messages.length - 1] : null;
  const modules: ZoomModule[] = [
    {
      key: 'overview',
      title: t('dashboard.overview'),
      icon: <DashboardOutlined />,
      summary: (
        <span>
          {(data?.project_count ?? 0)} {t('common.projects')} · {(data?.agent_count ?? 0)}{' '}
          {t('dashboard.stat.activeAgents')} · {messages.length} {t('dashboard.stat.messages')}
        </span>
      ),
      detail: overviewDetail,
    },
    {
      key: 'projects',
      title: t('common.projects'),
      icon: <ProjectOutlined />,
      summary: (
        <span>
          {projects.slice(0, 3).map((p) => p.name || p.id).join(' · ')
            || t('dashboard.noProjects')}
        </span>
      ),
      detail: projectDetail,
    },
    {
      key: 'agents',
      title: t('dashboard.agentTeam'),
      icon: <TeamOutlined />,
      summary: (
        <span>
          {agents.length} · {t('dashboard.stat.activeAgents')}
        </span>
      ),
      detail: agentDetail,
    },
    {
      key: 'messages',
      title: t('dashboard.recentMessages'),
      icon: <MessageOutlined />,
      // The anchor pane: one dark tile in a grid of light glass.
      tone: 'dark',
      summary: (
        <span>
          {lastMessage
            ? String(
                typeof lastMessage.content === 'string'
                  ? lastMessage.content
                  : JSON.stringify(lastMessage.content),
              ).slice(0, 60)
            : t('dashboard.noMessages')}
        </span>
      ),
      detail: messageDetail,
    },
  ];

  return (
    <PageShell testId="dashboard-page">
      <Title level={3} style={{ marginBottom: 4 }}>{t('dashboard.title')}</Title>
      <div style={{ fontSize: 13, color: tokens.labelTertiary, marginBottom: 20 }}>
        {t('dashboard.subtitle')}
      </div>

      {loading ? (
        <div style={{ display: 'flex', justifyContent: 'center', padding: 40 }}>
          <ThunderboltOutlined spin style={{ fontSize: 22, opacity: 0.5 }} />
        </div>
      ) : (
        <ZoomModules modules={modules} testId="dashboard-modules" />
      )}

      {!loading && (
        <div style={{ marginTop: 20, display: 'flex', justifyContent: 'flex-end' }}>
          <Button type="link" onClick={() => navigate('/chat')} icon={<RightOutlined />}>
            {t('today.openChat')}
          </Button>
        </div>
      )}
    </PageShell>
  );
};

export default Dashboard;
