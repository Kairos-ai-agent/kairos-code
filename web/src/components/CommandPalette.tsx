/**
 * CommandPalette — ⌘K / Ctrl+K, the one search box over everything.
 *
 * Not an AntD <Modal>. Two reasons, both visible:
 *   - the scrim has to be a *blurred* pane (the room behind must defocus), and
 *     AntD's mask fades opacity only — the blur would arrive with the panel
 *     instead of before it;
 *   - the panel is a glass surface with its own sheen and rim, which Modal's
 *     content box would fight (padding, radius, header).
 *
 * Behaviour: live filter across pages, projects and actions; the matched span
 * is highlighted; ↑/↓ move, Enter runs, Esc closes; focus returns to whatever
 * had it. Everything is keyboard-first — the mouse is a fallback, not the
 * path.
 *
 * The skill search palette is reachable *from* here (and keeps its own
 * Ctrl+Shift+K), so ⌘K is a single doorway rather than two overlapping modals.
 */
import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import { useNavigate } from 'react-router-dom';
import {
  AppstoreOutlined, BranchesOutlined, DashboardOutlined, FieldTimeOutlined,
  FileTextOutlined, HistoryOutlined, MessageOutlined, ProjectOutlined,
  SearchOutlined, SettingOutlined, ShopOutlined, ThunderboltOutlined,
  ToolOutlined, EnterOutlined,
} from '@ant-design/icons';

import { useT } from '../i18n';
import { useChatStore } from '../stores/chatStore';
import { useSettingsStore } from '../stores/settingsStore';
import { openSkillSearchPalette } from './SkillSearchPalette';

export const COMMAND_PALETTE_EVENT = 'kairos:open_command_palette';

export const openCommandPalette = () => {
  window.dispatchEvent(new CustomEvent(COMMAND_PALETTE_EVENT));
};

type Group = 'pages' | 'projects' | 'actions';

interface Command {
  id: string;
  label: string;
  group: Group;
  icon: React.ReactNode;
  /** Extra search terms: route, English words, aliases. */
  keywords: string;
  run: () => void;
}

/** Case-insensitive substring match; `-1` means "no match". */
function matchIndex(text: string, query: string): number {
  if (!query) return 0;
  return text.toLowerCase().indexOf(query.toLowerCase());
}

/** Highlight the first matched span without parsing HTML. */
function highlighted(label: string, query: string): React.ReactNode {
  const at = matchIndex(label, query);
  if (!query || at < 0) return label;
  return (
    <>
      {label.slice(0, at)}
      <mark>{label.slice(at, at + query.length)}</mark>
      {label.slice(at + query.length)}
    </>
  );
}

const CommandPalette: React.FC = () => {
  const t = useT();
  const navigate = useNavigate();
  const projects = useChatStore((s) => s.projects);
  const setCurrentProject = useChatStore((s) => s.setCurrentProject);
  const openSettings = useSettingsStore((s) => s.openDrawer);

  const [open, setOpen] = useState(false);
  const [query, setQuery] = useState('');
  const [active, setActive] = useState(0);
  const inputRef = useRef<HTMLInputElement>(null);
  const listRef = useRef<HTMLDivElement>(null);
  const restoreFocus = useRef<HTMLElement | null>(null);

  const close = useCallback(() => {
    setOpen(false);
    setQuery('');
    setActive(0);
    restoreFocus.current?.focus?.();
  }, []);

  const run = useCallback((cmd: Command) => {
    setOpen(false);
    setQuery('');
    setActive(0);
    // Navigation unmounts nothing here, but running before the state settles
    // keeps the palette from flashing back open on a slow route.
    cmd.run();
  }, []);

  const commands = useMemo<Command[]>(() => {
    const go = (path: string) => () => navigate(path);
    return [
      { id: 'page-chat', label: t('nav.chat'), group: 'pages',
        icon: <MessageOutlined />, keywords: '/chat chat 对话', run: go('/chat') },
      { id: 'page-today', label: t('shell.sidebar.today'), group: 'pages',
        icon: <AppstoreOutlined />, keywords: '/today today 今天', run: go('/today') },
      { id: 'page-run', label: t('nav.run'), group: 'pages',
        icon: <ThunderboltOutlined />, keywords: '/run run 运行', run: go('/run') },
      { id: 'page-history', label: t('nav.history'), group: 'pages',
        icon: <HistoryOutlined />, keywords: '/history history 历史', run: go('/history') },
      { id: 'page-tasks', label: t('nav.tasks'), group: 'pages',
        icon: <FieldTimeOutlined />, keywords: '/tasks tasks 任务', run: go('/tasks') },
      { id: 'page-artifacts', label: t('nav.artifacts'), group: 'pages',
        icon: <FileTextOutlined />, keywords: '/artifacts 产物', run: go('/artifacts') },
      { id: 'page-tools', label: t('shell.sidebar.tools'), group: 'pages',
        icon: <ToolOutlined />, keywords: '/tools tools 工具', run: go('/tools') },
      { id: 'page-marketplace', label: t('nav.marketplace'), group: 'pages',
        icon: <ShopOutlined />, keywords: '/marketplace market 市场 插件', run: go('/marketplace') },
      { id: 'page-trace', label: t('nav.trace'), group: 'pages',
        icon: <BranchesOutlined />, keywords: '/trace trace 追踪', run: go('/trace') },
      { id: 'page-projects', label: t('nav.projects'), group: 'pages',
        icon: <ProjectOutlined />, keywords: '/projects 项目', run: go('/projects') },
      { id: 'page-dashboard', label: t('nav.dashboard'), group: 'pages',
        icon: <DashboardOutlined />, keywords: '/dashboard 仪表盘', run: go('/dashboard') },
      { id: 'action-skills', label: t('cmd.action.skills'), group: 'actions',
        icon: <SearchOutlined />, keywords: 'skill 技能 搜索 ctrl shift k',
        run: openSkillSearchPalette },
      { id: 'action-settings', label: t('cmd.action.settings'), group: 'actions',
        icon: <SettingOutlined />, keywords: 'settings 设置 配置 模型 llm',
        run: openSettings },
      ...projects.map((p) => ({
        id: `project-${p.id}`,
        label: p.name || p.id,
        group: 'projects' as Group,
        icon: <MessageOutlined />,
        keywords: `${p.name ?? ''} ${p.work_dir ?? p.workspace ?? ''} project 项目`,
        run: () => {
          setCurrentProject(p);
          navigate('/chat');
        },
      })),
    ];
  }, [navigate, openSettings, projects, setCurrentProject, t]);

  const results = useMemo(() => {
    const q = query.trim();
    const order: Group[] = ['pages', 'projects', 'actions'];
    return commands
      .map((cmd) => {
        const at = matchIndex(cmd.label, q);
        const inKeywords = q ? cmd.keywords.toLowerCase().includes(q.toLowerCase()) : true;
        if (q && at < 0 && !inKeywords) return null;
        // Label matches beat keyword matches, prefix matches beat interior.
        const score = at === 0 ? 0 : at > 0 ? 1 : 2;
        return { cmd, score };
      })
      .filter((x): x is { cmd: Command; score: number } => x !== null)
      .sort((a, b) => order.indexOf(a.cmd.group) - order.indexOf(b.cmd.group) || a.score - b.score)
      .map((x) => x.cmd);
  }, [commands, query]);

  // Keep the active row valid as the result set shrinks.
  useEffect(() => {
    setActive((i) => (i >= results.length ? Math.max(0, results.length - 1) : i));
  }, [results.length]);

  // Open / toggle from the keyboard, and from the topbar's hint chip.
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      const mod = e.ctrlKey || e.metaKey;
      if (!mod || e.shiftKey || e.altKey) return;
      if (e.key.toLowerCase() !== 'k') return;
      e.preventDefault();
      setOpen((wasOpen) => {
        if (wasOpen) {
          setQuery('');
          setActive(0);
          return false;
        }
        restoreFocus.current = document.activeElement as HTMLElement | null;
        return true;
      });
    };
    const onEvent = () => {
      restoreFocus.current = document.activeElement as HTMLElement | null;
      setOpen(true);
    };
    window.addEventListener('keydown', onKey);
    window.addEventListener(COMMAND_PALETTE_EVENT, onEvent);
    return () => {
      window.removeEventListener('keydown', onKey);
      window.removeEventListener(COMMAND_PALETTE_EVENT, onEvent);
    };
  }, []);

  useEffect(() => {
    if (!open) return;
    const id = window.setTimeout(() => inputRef.current?.focus(), 30);
    const previous = document.body.style.overflow;
    document.body.style.overflow = 'hidden';
    return () => {
      window.clearTimeout(id);
      document.body.style.overflow = previous;
    };
  }, [open]);

  // The active row must stay in view when arrowing past the fold.
  useEffect(() => {
    if (!open) return;
    const row = listRef.current?.querySelector<HTMLElement>('[data-active="true"]');
    // `scrollIntoView` is not implemented in jsdom; the optional call keeps the
    // component testable without a layout engine.
    row?.scrollIntoView?.({ block: 'nearest' });
  }, [active, open]);

  if (!open) return null;

  const onKeyDown = (e: React.KeyboardEvent) => {
    if (e.key === 'ArrowDown') {
      e.preventDefault();
      setActive((i) => (results.length ? (i + 1) % results.length : 0));
    } else if (e.key === 'ArrowUp') {
      e.preventDefault();
      setActive((i) => (results.length ? (i - 1 + results.length) % results.length : 0));
    } else if (e.key === 'Enter') {
      e.preventDefault();
      const cmd = results[active];
      if (cmd) run(cmd);
    } else if (e.key === 'Escape') {
      e.preventDefault();
      close();
    }
  };

  return createPortal(
    <>
      <div className="kc-cmd-scrim" data-testid="cmd-scrim" onClick={close} />
      <div
        className="kc-cmd"
        data-testid="command-palette"
        role="dialog"
        aria-modal="true"
        aria-label={t('cmd.aria')}
        onKeyDown={onKeyDown}
      >
        <div className="kc-cmd-input-row">
          <SearchOutlined style={{ opacity: 0.6 }} />
          <input
            ref={inputRef}
            className="kc-cmd-input"
            data-testid="cmd-input"
            placeholder={t('cmd.placeholder')}
            value={query}
            onChange={(e) => { setQuery(e.target.value); setActive(0); }}
            aria-controls="kc-cmd-list"
            aria-autocomplete="list"
          />
          <span className="kc-cmd-kbd">Esc</span>
        </div>

        <div className="kc-cmd-list" id="kc-cmd-list" ref={listRef} role="listbox">
          {results.length === 0 && (
            <div className="kc-cmd-empty" data-testid="cmd-empty">{t('cmd.empty')}</div>
          )}
          {(['pages', 'projects', 'actions'] as Group[]).map((group) => {
            const rows = results.filter((r) => r.group === group);
            if (rows.length === 0) return null;
            return (
              <div key={group}>
                <div className="kc-cmd-group">{t(`cmd.group.${group}`)}</div>
                {rows.map((cmd) => {
                  const index = results.indexOf(cmd);
                  const isActive = index === active;
                  return (
                    <button
                      key={cmd.id}
                      type="button"
                      role="option"
                      aria-selected={isActive}
                      data-active={isActive ? 'true' : 'false'}
                      data-testid={`cmd-row-${cmd.id}`}
                      className={`kc-cmd-row${isActive ? ' is-active' : ''}`}
                      onMouseEnter={() => setActive(index)}
                      onClick={() => run(cmd)}
                    >
                      <span style={{ display: 'grid', placeItems: 'center', opacity: 0.75 }}
                            aria-hidden="true">
                        {cmd.icon}
                      </span>
                      <span style={{ flex: 1, minWidth: 0, overflow: 'hidden',
                                      textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
                        {highlighted(cmd.label, query.trim())}
                      </span>
                      {isActive && <EnterOutlined style={{ opacity: 0.45 }} />}
                    </button>
                  );
                })}
              </div>
            );
          })}
        </div>

        <div className="kc-cmd-foot">
          <span><span className="kc-cmd-kbd">↑</span> <span className="kc-cmd-kbd">↓</span> {t('cmd.foot.move')}</span>
          <span><span className="kc-cmd-kbd">↵</span> {t('cmd.foot.open')}</span>
        </div>
      </div>
    </>,
    document.body,
  );
};

export default CommandPalette;
