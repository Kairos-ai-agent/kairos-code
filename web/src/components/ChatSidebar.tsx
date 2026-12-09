/**
 * ChatSidebar — left rail of the chat UI.
 *
 * Layout (R44 — projects only):
 *
 *   ┌──────────────────────────────┐
 *   │  [ +  New chat             ]  │  ← primary CTA
 *   │  ──────────────────────────  │
 *   │  PROJECTS    12              │  ← the one section of the rail
 *   │  📌 demo                     │     pinned rows sort first
 *   │    test1                     │
 *   │    test2                     │
 *   │    ...                       │
 *   │  [Show all (15)]             │
 *   │  ──────────────────────────  │  ← footer (R37: moved here from
 *   │  ☰ 菜单                      │     the topbar; R43: ONE row that
 *   │  🌙 深色                      │     opens the menu panel)
 *   └──────────────────────────────┘
 *
 * R44 (user feedback): the per-project SESSIONS list is gone. A session is
 * an implementation detail of a loop run, and listing every run under every
 * project turned the rail into a transcript index — the project is what the
 * user works with. The chat page still loads the project's sessions (the
 * thread needs them); the rail just does not render them.
 *
 * Projects are loaded once at the shell level (see AppLayout) and pushed
 * into the chat store. We render the top 10 by default and add a
 * "Show all (N)" toggle when there are more. The active project is
 * highlighted; clicking another project switches the chat store's
 * currentProject and navigates to /chat.
 *
 * R44: a project can be PINNED (the pin button on the row, or the filled pin
 * that marks an already-pinned row). Pinned ids live in localStorage and
 * sort above everything else — the rail's own ordering, kept out of the
 * backend because it is a view preference, not project data.
 *
 * R37 footer: the menu / appearance controls live at the bottom of the left
 * rail, so the topbar stays minimal.
 */
import React, { useEffect, useMemo, useRef, useState } from 'react';
import { useNavigate, useLocation } from 'react-router-dom';
import { Button, Empty, Tooltip, Popconfirm, Input, Popover, Slider, App as AntdApp } from 'antd';
import {
  MessageOutlined, ThunderboltOutlined,
  DownOutlined, UpOutlined, ProjectOutlined, DeleteOutlined,
  AppstoreOutlined, ToolOutlined, SettingOutlined,
  ShopOutlined,
  HistoryOutlined, DashboardOutlined, BranchesOutlined,
  FieldTimeOutlined, FileTextOutlined, AudioOutlined,
  MobileOutlined, MenuOutlined, PictureOutlined, BgColorsOutlined,
  PushpinOutlined, PushpinFilled, SearchOutlined,
} from '@ant-design/icons';

import { useChatStore } from '../stores/chatStore';
import { useThemeStore } from '../stores/themeStore';
import { LAYOUT } from '../styles/theme';
import { useSettingsStore } from '../stores/settingsStore';
import { useThemeTokens } from '../hooks/useThemeTokens';
import { useT } from '../i18n';
import { useWallpaperStore } from '../stores/wallpaperStore';
import { fileToWallpaper } from '../utils/wallpaper';
import AppearancePanel from './AppearancePanel';
import { VoicePanel } from './SettingsDrawer';
import { WeixinDrawer } from './WeixinPanel';
import api from '../api/client';
import { formatError } from '../utils/formatError';
import { retirePlaceholderChats } from '../utils/retirePlaceholders';
import NewChatButton from './NewChatButton';
import { openCommandPalette } from './CommandPalette';
import { useLiquidPill } from './glass/useLiquidPill';
import type { Project } from '../types';

const DEFAULT_PROJECT_LIMIT = 10;

/**
 * Where the rail keeps the user's pin order. A view preference, not project
 * data: it belongs to this browser, not to the project row on the backend, so
 * it never travels through the API and a shared backend sees no difference.
 */
const PINNED_KEY = 'kairos:pinned-projects';

function readPinned(): string[] {
  try {
    const raw = localStorage.getItem(PINNED_KEY);
    const parsed = raw ? JSON.parse(raw) : [];
    return Array.isArray(parsed)
      ? parsed.filter((x): x is string => typeof x === 'string')
      : [];
  } catch {
    return [];
  }
}

function writePinned(ids: string[]) {
  try {
    localStorage.setItem(PINNED_KEY, JSON.stringify(ids));
  } catch {
    /* private mode / quota — the pin simply does not survive a reload */
  }
}

const ChatSidebar: React.FC = () => {
  const t = useT();
  const tokens = useThemeTokens();
  const navigate = useNavigate();
  const { message: msgApi } = AntdApp.useApp();
  const projects = useChatStore((s) => s.projects);
  const setProjects = useChatStore((s) => s.setProjects);
  const currentProject = useChatStore((s) => s.currentProject);
  const setCurrentProject = useChatStore((s) => s.setCurrentProject);
  const [projectsExpanded, setProjectsExpanded] = useState(false);
  // R44: pinned project ids, most significant first is NOT how they render —
  // see `sortedProjects`; the array is the membership list, ordering is
  // derived from created_at so pinning never reshuffles the rest.
  const [pinnedIds, setPinnedIds] = useState<string[]>(readPinned);

  useEffect(() => { writePinned(pinnedIds); }, [pinnedIds]);

  // Order projects by created_at desc — a FIXED order that does not
  // depend on which one is selected. R38.6.5: the old comparator
  // bubbled the current project to the top, so clicking a project (or
  // auto-opening its latest session) silently reordered the sidebar.
  // The active row is marked with the left bar + highlight instead,
  // which is enough to show where you are without moving anything.
  //
  // R44: pinned projects are hoisted above the rest, keeping the same
  // created_at order inside each half — so pinning one row moves exactly
  // that row, and unpinning puts it back where it was.
  const sortedProjects = useMemo(() => {
    const byCreated = [...projects].sort((a, b) => {
      const dt = (b.created_at || 0) - (a.created_at || 0);
      if (dt !== 0) return dt;
      // Stable tie-breaker: equal timestamps must not shuffle on
      // re-render (Array#sort is not guaranteed stable for ties).
      return (a.id || '').localeCompare(b.id || '');
    });
    if (pinnedIds.length === 0) return byCreated;
    const pinned = new Set(pinnedIds);
    return [
      ...byCreated.filter((p) => pinned.has(p.id)),
      ...byCreated.filter((p) => !pinned.has(p.id)),
    ];
  }, [projects, pinnedIds]);

  const visibleProjects = projectsExpanded
    ? sortedProjects
    : sortedProjects.slice(0, DEFAULT_PROJECT_LIMIT);
  const hiddenCount = sortedProjects.length - visibleProjects.length;

  // The selection highlight is one element that travels between rows, instead
  // of a background that blinks off here and on there. `layoutKey` is the
  // visible order: pinning, renaming, expanding the list or deleting a project
  // all move rows without changing the selection, and the pill has to follow
  // the row it belongs to in every one of those cases.
  const { trackRef, pill: liquidPill } = useLiquidPill(
    currentProject?.id ?? null,
    visibleProjects.map((p) => p.id).join('|'),
  );

  // Pin / unpin. Purely local: the row re-sorts on the next render, and the
  // list is persisted so the order survives a reload.
  const togglePin = (id: string) => {
    setPinnedIds((prev) => (
      prev.includes(id) ? prev.filter((x) => x !== id) : [...prev, id]
    ));
  };

  // Pick a project = switch to it and start on its most recent
  // conversation. Soft navigation (no full page reload — the hard
  // reload here used to flash the page and wipe the thread); the
  // store's setCurrentProject clears the in-memory thread, and
  // Chat.tsx auto-loads the project's most recent session, so
  // history comes back instead of looking lost.
  const selectProject = (p: Project) => {
    if (currentProject?.id === p.id) return;
    setCurrentProject(p);
    // Leaving an untouched "New chat" placeholder (the empty 未命名 project the
    // sidebar's New chat button creates) — choosing a workspace is the answer
    // to "where does this conversation live", so the placeholder goes. Real
    // projects and anything with history are never touched: see
    // utils/retirePlaceholders for the rules.
    void retirePlaceholderChats(p.id);
    navigate('/chat', { replace: true });
  };


  // Delete a project. Backend removes it (plus its sessions and
  // reference files); we update the local store. If the deleted
  // project was the current one, switch to the next available
  // project (or clear if none remain).
  const deleteProject = async (p: Project) => {
    try {
      await api.delete(`/projects/${p.id}`);
      const next = projects.filter((x) => x.id !== p.id);
      setProjects(next);
      if (currentProject?.id === p.id) {
        setCurrentProject(next[0] || null);
        if (next[0]) navigate('/chat');
      }
      msgApi.success(t('shell.sidebar.projectDeleted', { name: p.name || p.id }));
    } catch (e: any) {
      const detail = e?.response?.data?.detail || t('shell.sidebar.deleteFailed');
      msgApi.error(detail);
    }
  };

  // R38.10: rename in place — double-click the name, type, Enter. Optimistic:
  // the list (and the chat header, if it is the current project) update at once
  // and roll back if the write fails.
  const renameProject = async (p: Project, name: string) => {
    const previous = projects;
    setProjects(projects.map((x) => (x.id === p.id ? { ...x, name } : x)));
    if (currentProject?.id === p.id) setCurrentProject({ ...currentProject, name });
    try {
      await api.patch(`/projects/${p.id}`, { name });
    } catch (e: any) {
      setProjects(previous);
      if (currentProject?.id === p.id) setCurrentProject(currentProject);
      msgApi.error(e?.response?.data?.detail || t('shell.sidebar.renameFailed'));
    }
  };

  return (
    <div style={{
      // The shell owns the definite height of this slot (see AppLayout): the
      // sidebar must never compute viewport units itself — the shell column also
      // holds the update banner, so `100vh - <constant>` is taller than the real
      // slot and gets clipped. tests/test_chat_thread_fills_its_slot.py pins this.
      height: '100%',
      minHeight: 0,
      display: 'flex', flexDirection: 'column',
      padding: '10px 8px',
      boxSizing: 'border-box',
    }}>
      {/* Keyframes for the project-selection flourish: the indicator bar
          springs in with a small overshoot, a soft ring pulses once around
          the row, and the icon does a little bounce. All one-shot — they run
          only when a row BECOMES active (React mounts the bar / flips the
          animation property at that moment), never on hover or re-render. */}
      <style>{`@keyframes kairos-proj-bar{0%{transform:scaleY(0);opacity:0}55%{transform:scaleY(1.3);opacity:1}100%{transform:scaleY(1)}}@keyframes kairos-proj-glow{0%{box-shadow:0 0 0 0 transparent}30%{box-shadow:0 0 0 4px ${tokens.borderStrong}}100%{box-shadow:0 0 0 9px transparent}}@keyframes kairos-proj-icon{0%{transform:scale(.65)}55%{transform:scale(1.2)}100%{transform:scale(1)}}`}</style>
      <NewChatButton />

      <div style={{ flex: 1, overflowY: 'auto', padding: '0 4px', minHeight: 0 }}>
        {/* ------------------- Projects list ------------------- */}
        {projects.length > 0 && (
          <div
            data-testid="project-list"
            ref={trackRef}
            style={{ marginBottom: 8, position: 'relative' }}
          >
            {liquidPill}
            <div data-testid="project-list-header" style={{
              display: 'flex', alignItems: 'center', gap: 6,
              padding: '6px 8px 4px',
            }}>
              <span style={{
                fontSize: 12, fontWeight: 600, color: tokens.labelTertiary,
                letterSpacing: '0.04em', textTransform: 'uppercase',
              }}>
                {t('common.projects')}
              </span>
              <span style={{
                fontSize: 12, color: tokens.labelTertiary,
              }}>
                {projects.length}
              </span>
            </div>
            {visibleProjects.map((p) => (
              <ProjectRow
                key={p.id}
                project={p}
                active={currentProject?.id === p.id}
                pinned={pinnedIds.includes(p.id)}
                onClick={() => selectProject(p)}
                onDelete={() => deleteProject(p)}
                onRename={(name) => renameProject(p, name)}
                onTogglePin={() => togglePin(p.id)}
              />
            ))}
            {hiddenCount > 0 && !projectsExpanded && (
              <Button
                type="text" block size="small"
                icon={<DownOutlined />}
                onClick={() => setProjectsExpanded(true)}
                style={{ color: tokens.labelTertiary, fontSize: 12,
                          height: 28, marginTop: 2 }}
              >
                {t('shell.sidebar.showAll', { n: sortedProjects.length })}
              </Button>
            )}
            {projectsExpanded && sortedProjects.length > DEFAULT_PROJECT_LIMIT && (
              <Button
                type="text" block size="small"
                icon={<UpOutlined />}
                onClick={() => setProjectsExpanded(false)}
                style={{ color: tokens.labelTertiary, fontSize: 12,
                          height: 28, marginTop: 2 }}
              >
                {t('shell.sidebar.showLess')}
              </Button>
            )}
          </div>
        )}

        {/* ------------------- Sessions: deliberately absent -------------------
            R44 (user request): the per-project session list was removed. A
            session is a loop run, not a thing to browse; listing them under
            every project turned the rail into a transcript index and buried
            the projects. The chat page still loads the project's sessions for
            its own thread (pages/Chat.tsx) — the rail simply does not show
            them any more. */}

        {!currentProject && projects.length === 0 && (
          <Empty
            image={<ProjectOutlined style={{ fontSize: 28,
                                            color: tokens.labelTertiary }} />}
            styles={{ image: { height: 40 } }}
            description={
              <span style={{ color: tokens.labelTertiary, fontSize: 12 }}>
                {t('shell.sidebar.addFolderToStart')}
              </span>
            }
            style={{ marginTop: 32 }}
          />
        )}
      </div>

      {/* ------------------- Footer (R37) ------------------- */}
      <SidebarFooter />
    </div>
  );
};


// ---------------------------------------------------------------------------
// SidebarFooter — the rail's bottom-left: a menu, and the theme
// ---------------------------------------------------------------------------
//
// R37: these used to be icons in the topbar. The user requested they all move
// to the bottom-left (minimax-code style). They sit at the very bottom of the
// ChatSidebar so the active project's history stays visually anchored above
// them.
//
// R43: the reference design puts the rail's destinations behind ONE row — a
// menu that opens a grouped panel — and leaves a single flat row at the very
// bottom for the theme, the same shape as the reference's left column. The
// previous footers spread sixteen destinations across the bottom of the rail
// (first as a 3-column grid of icon-over-label cells, then as a tall list of
// rows), which is what made the bottom-left the busiest part of the window.
//
// Nothing is hidden behind a disclosure: the menu opens with one click and
// shows every entry, grouped, in the reference's panel style — a section label
// with a hairline running to the edge, then tiles.

// Exported so the vitest tests can mount it in isolation. Production
// code uses it via ChatSidebar's render tree.
/**
 * Route match for a rail cell: the route itself, or a child of it
 * (`/trace/<project>` keeps Trace lit). `/` is not a destination — the
 * router redirects it to `/run`.
 */
function isActive(to: string, pathname: string): boolean {
  return pathname === to || pathname.startsWith(`${to}/`);
}

/**
 * A section of the menu panel: a small label with a hairline running to the
 * panel's right edge, then its entries.
 *
 * The label is what turns twelve equal-weight tiles into four readable
 * questions ("where do I work / what is installed / what is the state of
 * things / what do I prefer"), and the hairline is what makes the panel read
 * as four groups instead of one long list.
 */
const NavGroup: React.FC<{
  label: string;
  hint?: string;
  children: React.ReactNode;
}> = ({ label, hint, children }) => {
  const tokens = useThemeTokens();
  return (
    <div data-testid="footer-group" style={{ padding: '8px 0 2px' }}>
      <div style={{
        display: 'flex', alignItems: 'center', gap: 10,
        padding: '0 14px 8px',
      }}>
        <span
          data-testid="footer-group-label"
          title={hint}
          style={{
            fontSize: 12,
            letterSpacing: '0.06em',
            textTransform: 'uppercase',
            color: tokens.labelTertiary,
            whiteSpace: 'nowrap',
            userSelect: 'none',
          }}
        >
          {label}
        </span>
        <span style={{ flex: 1, height: 1, background: tokens.border }} />
      </div>
      <div
        data-testid="footer-group-rows"
        // One column of pills, not a grid of tiles. The reference menu is a
        // vertical stack where the *current* entry wears a glass capsule — a
        // 3×4 grid of squares cannot express "you are here" without inventing
        // a second highlight, which is what the old tiles did.
        style={{
          display: 'flex',
          flexDirection: 'column',
          gap: 2,
          padding: '0 6px',
        }}
      >
        {children}
      </div>
    </div>
  );
};

/**
 * One entry of the menu panel: a glass capsule, icon · name · current marker.
 *
 * This used to be a soft square tile with the label underneath it, in a 3×4
 * grid. Two things were wrong with that against the reference: the menu had no
 * single "current" affordance (a filled square reads the same whether it is
 * hovered or selected), and twelve equal squares gave the panel no reading
 * order. A row is the shape the reference uses — a capsule that slides behind
 * the current item — and it is also the only shape that lets a long label stay
 * on one line.
 *
 * All colour comes from `.kc-menu-row` in glass.css, so the palette switch
 * re-tints the menu without touching this file.
 */
const MenuTile: React.FC<{
  testId: string;
  icon: React.ReactNode;
  label: string;
  active?: boolean;
  onClick: () => void;
}> = ({ testId, icon, label, active, onClick }) => {
  return (
    <button
      type="button"
      data-testid={testId}
      title={label}
      aria-current={active ? 'page' : undefined}
      onClick={onClick}
      className={`kc-menu-row${active ? ' is-active' : ''}`}
      style={{
        display: 'flex',
        flexDirection: 'row',
        alignItems: 'center',
        gap: 10,
        width: '100%',
        height: 38,
        padding: '0 12px 0 11px',
        borderRadius: 999,
        border: '1px solid transparent',
        // No `background` here on purpose: this is a shorthand, and an inline
        // shorthand resets `background-image` as well — it was blanking the
        // active capsule's gradient from glass.css. The transparent base fill
        // is declared on `.kc-menu-row` instead.
        cursor: 'pointer',
        color: 'inherit',
        fontSize: 13,
        lineHeight: 1.2,
        textAlign: 'left',
        minWidth: 0,
      }}
    >
      <span
        aria-hidden="true"
        style={{
          flex: '0 0 18px',
          display: 'flex',
          alignItems: 'center',
          justifyContent: 'center',
          fontSize: 16,
        }}
      >
        {icon}
      </span>
      <span style={{
        flex: 1,
        minWidth: 0,
        whiteSpace: 'nowrap',
        overflow: 'hidden',
        textOverflow: 'ellipsis',
        fontWeight: active ? 600 : 400,
      }}>
        {label}
      </span>
      <span aria-hidden="true" className="kc-menu-row-dot" />
    </button>
  );
};

export const SidebarFooter: React.FC = () => {
  const t = useT();
  const tokens = useThemeTokens();
  const navigate = useNavigate();
  const { pathname } = useLocation();
  const openSettings = useSettingsStore((s) => s.openDrawer);
  // The WeChat channel opens as a right-hand drawer (unlike voice, which
  // lives inside the menu panel): its QR is something you hold a phone up to,
  // and the account list grows, so it wants the full height of the window.
  const [weixinOpen, setWeixinOpen] = useState(false);
  // The menu: closed by default, and it opens on the rail's one row. The
  // second view is the voice panel, which lives INSIDE the menu (a popover
  // inside a popover loses its anchor the moment the outer one closes).
  const [menuOpen, setMenuOpen] = useState(false);
  const [menuView, setMenuView] = useState<'menu' | 'voice'>('menu');
  // The appearance panel: the five rooms, picked from the dock. It lives here
  // rather than in the settings drawer because choosing a room is a judgement
  // you make while looking at the canvas — a drawer covers the thing you are
  // changing.
  const [appearOpen, setAppearOpen] = useState(false);
  // The background panel: upload a wallpaper image and dial its opacity.
  const [bgOpen, setBgOpen] = useState(false);
  const [bgBusy, setBgBusy] = useState(false);
  const [bgError, setBgError] = useState<string | null>(null);

  // The panels are flyouts of the rail, not separate windows: they take the
  // rail's own width and hang ABOVE the row that opened them, so a click never
  // drops a panel on top of the button you just pressed. AntD aligns a
  // "right*" popup to the trigger's RIGHT edge and its bottom edge to the
  // trigger's bottom; the offsets below pull the panel's left edge back onto
  // the rail's left edge and lift its bottom edge clear of the button.
  // Measured, not guessed: the rail's width and padding are not ours to
  // hardcode.
  const POPOVER_PADDING = 8;
  const PANEL_GAP = 8;
  const menuBtnRef = useRef<HTMLButtonElement | null>(null);
  const appearBtnRef = useRef<HTMLButtonElement | null>(null);
  const bgBtnRef = useRef<HTMLButtonElement | null>(null);
  const [menuAlign, setMenuAlign] = useState<{ offset: [number, number] }>({
    offset: [0, -46],
  });
  const [bgAlign, setBgAlign] = useState<{ offset: [number, number] }>({
    offset: [0, -46],
  });
  const [appearAlign, setAppearAlign] = useState<{ offset: [number, number] }>({
    offset: [0, -46],
  });
  // The appearance list needs a row worth of width — swatch, name, blurb,
  // leaning tag and the tick — and a rail-width panel would squeeze the blurb
  // into one character per line. It therefore overhangs the rail to the right,
  // which is fine for a flyout but must not be reused for the menu.
  const APPEARANCE_WIDTH = 464;
  // The panel's own box, measured from the rail when it opens: the same width
  // as the column (so the flyout reads as the column, not as a wider box
  // hanging off it) and no taller than the space above the button it came
  // from — a panel that overflows gets pushed back down by the popup's
  // viewport adjustment, which is exactly how it ended up covering its own
  // trigger.
  const [panelWidth, setPanelWidth] = useState(
    LAYOUT.sidebarWidth - POPOVER_PADDING * 2,
  );
  const [panelMaxHeight, setPanelMaxHeight] = useState(520);
  const [appearWidth, setAppearWidth] = useState(464);

  const alignToRail = (ref: React.RefObject<HTMLButtonElement | null>) => {
    const el = ref.current;
    if (!el) return;
    const rail = el.closest('.ant-layout-sider') as HTMLElement | null;
    const trigger = el.getBoundingClientRect();
    const column = rail?.getBoundingClientRect();
    const railWidth = column && column.width > 0
      ? column.width : LAYOUT.sidebarWidth;
    const viewport = window.innerHeight || 800;

    // The menu and the wallpaper sheet are the rail's width; the appearance
    // list is wider on purpose (see APPEARANCE_WIDTH).
    if (ref === appearBtnRef) setAppearWidth(APPEARANCE_WIDTH);
    else setPanelWidth(Math.max(220, Math.round(railWidth) - POPOVER_PADDING * 2));

    // Everything above the button is available; keep a margin at the top of
    // the window so the panel never clips against it.
    const above = trigger.top > 0 ? trigger.top - PANEL_GAP * 2 : viewport * 0.7;
    setPanelMaxHeight(
      Math.max(240, Math.min(above - POPOVER_PADDING * 2, viewport - 40)),
    );

    const dx = column && column.width > 0
      ? Math.round(column.left - trigger.right) : 0;
    // Lift by the row's height plus a gap: the panel's bottom edge lands
    // PANEL_GAP above the button's top edge, so the trigger stays visible and
    // clickable while the panel is open.
    const dy = -(Math.round(trigger.height || 38) + PANEL_GAP);
    const align = { offset: [dx, dy] as [number, number] };
    if (ref === menuBtnRef) setMenuAlign(align);
    else if (ref === appearBtnRef) setAppearAlign(align);
    else setBgAlign(align);
  };

  const closeMenu = () => { setMenuOpen(false); setMenuView('menu'); };

  // The rail dock's magnifier. Distance 0 is the hovered icon; 1 and 2 are its
  // neighbours, and everything past that stays put. The falloff (and not a
  // uniform scale) is what makes the bar read as a lens sliding along it
  // rather than five buttons that happen to grow.
  const [dockHover, setDockHover] = useState<number | null>(null);
  const DOCK_SCALE = [1.34, 1.14, 1.04, 1] as const;
  const DOCK_LIFT = [5, 2, 0, 0] as const;
  const dockStyle = (index: number): React.CSSProperties => {
    const d = dockHover === null ? 3 : Math.min(Math.abs(index - dockHover), 3);
    return {
      '--kc-dock-scale': DOCK_SCALE[d],
      '--kc-dock-lift': `${DOCK_LIFT[d]}px`,
    } as React.CSSProperties;
  };

  /** A destination in the menu panel: navigating closes the menu. */
  const tile = (
    testId: string,
    icon: React.ReactNode,
    label: string,
    to: string | null,
    onClick?: () => void,
  ) => (
    <MenuTile
      testId={testId}
      icon={icon}
      label={label}
      active={to !== null && isActive(to, pathname)}
      onClick={() => {
        onClick?.();
        if (to) { navigate(to); closeMenu(); }
      }}
    />
  );

  // The panel: the reference's grouped menu, sized to the rail it hangs from
  // and scrolled inside that box when the groups do not fit.
  const menuPanel = (
    <div
      data-testid="footer-menu-panel"
      className="kc-menu-panel"
      style={{
        width: panelWidth,
        maxHeight: panelMaxHeight,
        overflowY: 'auto',
      }}
    >
      <NavGroup label={t('nav.sectionNavigate')} hint={t('nav.sectionNavigateHint')}>
        {tile('footer-run', <ThunderboltOutlined />, t('nav.run'), '/run')}
        {tile('footer-history', <HistoryOutlined />, t('nav.history'), '/history')}
        {tile('footer-chat', <MessageOutlined />, t('nav.chat'), '/chat')}
        {tile('footer-tasks', <FieldTimeOutlined />, t('nav.tasks'), '/tasks')}
        {tile('footer-artifacts', <FileTextOutlined />, t('nav.artifacts'), '/artifacts')}
      </NavGroup>

      <NavGroup label={t('nav.sectionExtensions')} hint={t('nav.sectionExtensionsHint')}>
        {tile('footer-tools', <ToolOutlined />, t('shell.sidebar.tools'), '/tools')}
        {tile('footer-marketplace', <ShopOutlined />, t('nav.marketplace'), '/marketplace')}
        {tile('footer-trace', <BranchesOutlined />, t('nav.trace'), '/trace')}
      </NavGroup>

      <NavGroup label={t('nav.sectionSystem')} hint={t('nav.sectionSystemHint')}>
        {tile('footer-today', <AppstoreOutlined />, t('shell.sidebar.today'), '/today')}
        {tile('footer-projects', <ProjectOutlined />, t('nav.projects'), '/projects')}
        {/* The legacy Loop Review page is intentionally not listed here: a loop
            is a background implementation detail, not a destination. The route
            still exists for direct links and recovery, but the nav must not
            advertise it as part of the normal chat workflow. */}
        {tile('footer-dashboard', <DashboardOutlined />, t('nav.dashboard'), '/dashboard')}
      </NavGroup>

      <NavGroup label={t('nav.sectionPreferences')} hint={t('nav.sectionPreferencesHint')}>
        {/* Voice mode opens inside the menu, not in a popover of its own: a
            popover nested in a popover loses its anchor the moment the
            outer one closes, and the panel was going to close anyway. */}
        {tile('footer-voice', <AudioOutlined />, t('settings.voiceMode'), null,
              () => setMenuView('voice'))}
        {tile('footer-weixin', <MobileOutlined />, t('weixin.title'), null,
              () => { closeMenu(); setWeixinOpen(true); })}
        {tile('footer-settings', <SettingOutlined />, t('common.settings'), null,
              () => { closeMenu(); openSettings(); })}
      </NavGroup>
    </div>
  );

  // The voice view, inside the same panel.
  const voicePanel = (
    <div data-testid="footer-voice-panel"
         style={{ width: panelWidth, maxHeight: panelMaxHeight, overflowY: 'auto' }}>
      <button
        type="button"
        data-testid="footer-voice-back"
        onClick={() => setMenuView('menu')}
        style={{
          background: 'transparent', border: 'none', padding: '2px 4px 10px',
          cursor: 'pointer', color: tokens.labelSecondary, fontSize: 13,
          display: 'flex', alignItems: 'center', gap: 6,
        }}
      >
        <span aria-hidden="true">‹</span>
        {t('common.back')}
      </button>
      <VoicePanel />
    </div>
  );

  // The background panel: pick a wallpaper image and dial how strongly it
  // shows through the whole app. The image is downscaled + re-encoded before
  // it is stored (see fileToWallpaper) so a phone photo can't blow the
  // localStorage quota.
  const bgImage = useWallpaperStore((s) => s.image);
  const bgOpacity = useWallpaperStore((s) => s.opacity);
  const setBgImage = useWallpaperStore((s) => s.setImage);
  const setBgOpacity = useWallpaperStore((s) => s.setOpacity);
  const clearBg = useWallpaperStore((s) => s.clear);

  const onPickFile = async (file: File | undefined) => {
    if (!file) return;
    setBgBusy(true);
    setBgError(null);
    try {
      const dataUrl = await fileToWallpaper(file);
      setBgImage(dataUrl);
    } catch {
      setBgError(t('shell.sidebar.backgroundError'));
    } finally {
      setBgBusy(false);
    }
  };

  const bgPanel = (
    <div data-testid="footer-bg-panel" style={{ width: panelWidth, padding: 4 }}>
      <div style={{
        display: 'flex', alignItems: 'center', justifyContent: 'space-between',
        marginBottom: 8,
      }}>
        <span style={{ fontSize: 13, fontWeight: 600, color: tokens.labelPrimary }}>
          {t('shell.sidebar.background')}
        </span>
        {bgImage && (
          <Button
            size="small" type="text" danger
            data-testid="footer-bg-clear"
            onClick={() => { clearBg(); setBgError(null); }}
          >
            {t('shell.sidebar.backgroundClear')}
          </Button>
        )}
      </div>

      <label
        data-testid="footer-bg-dropzone"
        onDragOver={(e) => { e.preventDefault(); }}
        onDrop={(e) => {
          e.preventDefault();
          onPickFile(e.dataTransfer.files?.[0]);
        }}
        style={{
          display: 'block', cursor: 'pointer',
          border: `1px dashed ${tokens.borderStrong}`,
          borderRadius: 10, padding: 14, textAlign: 'center',
          background: tokens.bgLay1,
          color: tokens.labelSecondary, fontSize: 12, lineHeight: 1.5,
        }}
      >
        {bgImage && (
          <img
            src={bgImage} alt=""
            style={{
              width: '100%', height: 78, objectFit: 'cover',
              borderRadius: 8, display: 'block', marginBottom: 8,
            }}
          />
        )}
        <div>{bgBusy ? t('shell.sidebar.backgroundBusy') : t('shell.sidebar.backgroundHint')}</div>
        <input
          type="file" accept="image/*" data-testid="footer-bg-input"
          style={{ display: 'none' }}
          onChange={(e) => {
            onPickFile(e.target.files?.[0]);
            e.target.value = '';
          }}
        />
      </label>

      {bgError && (
        <div style={{ color: '#d94646', fontSize: 12, marginTop: 6 }}>{bgError}</div>
      )}

      {bgImage && (
        <div style={{ marginTop: 12 }}>
          <div style={{
            display: 'flex', justifyContent: 'space-between', fontSize: 12,
            color: tokens.labelSecondary, marginBottom: 4,
          }}>
            <span>{t('shell.sidebar.backgroundOpacity')}</span>
            <span>{Math.round(bgOpacity * 100)}%</span>
          </div>
          <Slider
            min={10} max={100} step={1}
            value={Math.round(bgOpacity * 100)}
            onChange={(v) => setBgOpacity((v as number) / 100)}
            data-testid="footer-bg-opacity"
          />
        </div>
      )}
    </div>
  );

  return (
    <div
      data-testid="sidebar-footer"
      style={{
        borderTop: `1px solid ${tokens.border}`,
        marginTop: 6,
        paddingTop: 6,
      }}
    >
      {/* One row: menu, command palette, appearance, background, settings.
          The material is fixed (frosted glass) and light/dark follows the OS,
          so the only design axis left is the room — and that is the appearance
          flyout's job here, not a tab buried in the settings drawer. */}
      {/* The rail's dock: a floating glass bar of icons, not a row of labelled
          buttons. This is the reference's sixth interaction — icons only, the
          hovered one grows, its neighbours follow by distance, and the name
          floats above the bar. The menu still opens the full grouped panel;
          the dock is the fast path to what is used every minute. */}
      <div
        data-testid="sidebar-dock"
        className="kc-dock is-rail"
        role="toolbar"
        aria-label={t('shell.sidebar.menu')}
        onMouseLeave={() => setDockHover(null)}
      >
        <Popover
          open={menuOpen}
          onOpenChange={(open) => {
            // One dock popover at a time. Without this the menu and the
            // background sheet both stayed mounted, so clicking the second
            // icon opened it *behind* / on top of the first and the rail lit
            // two icons at once.
            if (open) {
              setMenuView('menu');
              setBgOpen(false);
              setAppearOpen(false);
              alignToRail(menuBtnRef);
            }
            setMenuOpen(open);
          }}
          trigger="click"
          placement="rightBottom"
          arrow={false}
          align={menuAlign}
          // A 24px radius and a deeper shadow than an ordinary popover: this
          // panel is the app's main navigation, not a hint bubble, and the
          // reference's menu is the roundest surface on screen.
          overlayClassName="kc-menu-popover"
          // The panel is torn down when the menu closes: a closed menu must
          // not leave twelve buttons (and a voice panel) alive in the DOM.
          destroyOnHidden
          // Zero-bleed chrome: the panel's width is already the rail's width,
          // so the body padding is the only thing between the panel and the
          // column edges — and it is the same number `panelWidth` subtracts.
          styles={{ body: { padding: POPOVER_PADDING } }}
          content={menuView === 'voice' ? voicePanel : menuPanel}
        >
          <button
            type="button"
            data-testid="footer-menu"
            ref={menuBtnRef}
            title={t('shell.sidebar.menu')}
            aria-label={t('shell.sidebar.menu')}
            className={`kc-dock-item${menuOpen && menuView === 'menu' ? ' is-open' : ''}`}
            style={dockStyle(0)}
            onMouseEnter={() => setDockHover(0)}
            onFocus={() => setDockHover(0)}
            onBlur={() => setDockHover(null)}
          >
            <span aria-hidden="true" className="kc-dock-glyph"><MenuOutlined /></span>
            <span className="kc-dock-tip" role="tooltip">{t('shell.sidebar.menu')}</span>
          </button>
        </Popover>

        <button
          type="button"
          data-testid="dock-command"
          title={t('cmd.open')}
          aria-label={t('cmd.open')}
          className="kc-dock-item"
          style={dockStyle(1)}
          onMouseEnter={() => setDockHover(1)}
          onFocus={() => setDockHover(1)}
          onBlur={() => setDockHover(null)}
          onClick={openCommandPalette}
        >
          <span aria-hidden="true" className="kc-dock-glyph"><SearchOutlined /></span>
          <span className="kc-dock-tip" role="tooltip">{t('cmd.hint')}</span>
        </button>

        <Popover
          open={appearOpen}
          onOpenChange={(open) => {
            // One dock popover at a time (see the menu's handler).
            if (open) {
              setMenuOpen(false);
              setBgOpen(false);
              alignToRail(appearBtnRef);
            }
            setAppearOpen(open);
          }}
          trigger="click"
          placement="rightBottom"
          arrow={false}
          align={appearAlign}
          destroyOnHidden
          overlayClassName="kc-menu-popover"
          styles={{ body: { padding: POPOVER_PADDING } }}
          content={
            <div
              data-testid="footer-appearance-panel"
              style={{
                width: appearWidth,
                maxHeight: panelMaxHeight,
                overflowY: 'auto',
              }}
            >
              <AppearancePanel compact />
            </div>
          }
        >
          <button
            type="button"
            data-testid="dock-appearance"
            ref={appearBtnRef}
            title={t('appearance.tab')}
            aria-label={t('appearance.tab')}
            className={`kc-dock-item${appearOpen ? ' is-open' : ''}`}
            style={dockStyle(2)}
            onMouseEnter={() => setDockHover(2)}
            onFocus={() => setDockHover(2)}
            onBlur={() => setDockHover(null)}
          >
            <span aria-hidden="true" className="kc-dock-glyph"><BgColorsOutlined /></span>
            <span className="kc-dock-tip" role="tooltip">{t('appearance.tab')}</span>
          </button>
        </Popover>

        <Popover
          open={bgOpen}
          onOpenChange={(open) => {
            if (open) {
              setMenuOpen(false);
              setAppearOpen(false);
              alignToRail(bgBtnRef);
            }
            setBgOpen(open);
          }}
          trigger="click"
          placement="rightBottom"
          arrow={false}
          align={bgAlign}
          destroyOnHidden
          styles={{ body: { padding: POPOVER_PADDING } }}
          content={bgPanel}
        >
          <button
            type="button"
            data-testid="footer-bg"
            ref={bgBtnRef}
            title={t('shell.sidebar.background')}
            aria-label={t('shell.sidebar.background')}
            className={`kc-dock-item${bgOpen ? ' is-open' : ''}`}
            style={dockStyle(3)}
            onMouseEnter={() => setDockHover(3)}
            onFocus={() => setDockHover(3)}
            onBlur={() => setDockHover(null)}
          >
            <span aria-hidden="true" className="kc-dock-glyph"><PictureOutlined /></span>
            <span className="kc-dock-tip" role="tooltip">{t('shell.sidebar.background')}</span>
          </button>
        </Popover>

        <button
          type="button"
          data-testid="dock-settings"
          title={t('common.settings')}
          aria-label={t('common.settings')}
          className="kc-dock-item"
          style={dockStyle(4)}
          onMouseEnter={() => setDockHover(4)}
          onFocus={() => setDockHover(4)}
          onBlur={() => setDockHover(null)}
          onClick={() => {
            // A drawer is not a dock popover; it would sit on top of one and
            // neither would know how to close.
            setMenuOpen(false);
            setBgOpen(false);
            setAppearOpen(false);
            openSettings();
          }}
        >
          <span aria-hidden="true" className="kc-dock-glyph"><SettingOutlined /></span>
          <span className="kc-dock-tip" role="tooltip">{t('common.settings')}</span>
        </button>
      </div>

      <WeixinDrawer open={weixinOpen} onClose={() => setWeixinOpen(false)} />
    </div>
  );
};


const ProjectRow: React.FC<{
  project: Project;
  active: boolean;
  /** R44: the project is pinned to the top of the rail. */
  pinned: boolean;
  onClick: () => void;
  onDelete: () => void;
  /** R38.10: double-click the name to edit it in place. */
  onRename: (name: string) => void;
  /** R44: pin / unpin this row. */
  onTogglePin: () => void;
}> = ({ project, active, pinned, onClick, onDelete, onRename, onTogglePin }) => {
  const t = useT();
  const tokens = useThemeTokens();
  const [hover, setHover] = useState(false);
  const [editing, setEditing] = useState(false);
  const [draft, setDraft] = useState(project.name || '');
  // stopPropagation so clicking the delete icon doesn't also
  // select the project. Popconfirm handles the confirm UI.
  // The signature accepts both React.MouseEvent (Button onClick) and
  // MouseEvent (Popconfirm's onConfirm) since antd v5 uses the native
  // type for the latter.
  const stop = (e?: unknown) => {
    const evt = e as { stopPropagation?: () => void } | undefined;
    if (evt && typeof evt.stopPropagation === 'function') {
      evt.stopPropagation();
    }
  };
  const startEdit = () => {
    setDraft(project.name || '');
    setEditing(true);
  };
  const commit = () => {
    if (!editing) return;
    setEditing(false);
    const next = draft.trim();
    if (!next || next === (project.name || '')) return;   // nothing to do
    onRename(next);
  };
  const cancel = () => {
    setEditing(false);
    setDraft(project.name || '');
  };
  // The pin / delete pair appears on hover, on the active row, and whenever a
  // pin is actually set — a pinned row must keep its filled pin visible, or
  // the order of the list stops being explainable.
  const actionsVisible = hover || active || pinned;
  return (
    <Tooltip
      title={project.description && project.description !== project.name
             ? project.description : undefined}
      placement="right"
    >
      <div
        onClick={onClick}
        onDoubleClick={(e) => { stop(e); startEdit(); }}
        role="button"
        tabIndex={0}
        onKeyDown={(e) => { if (e.key === 'Enter' && !editing) onClick(); }}
        onMouseEnter={() => setHover(true)}
        onMouseLeave={() => setHover(false)}
        data-testid={`project-row-${project.id}`}
        data-liquid-key={project.id}
        className="kc-liquid-row"
        style={{
          position: 'relative',
          display: 'flex', alignItems: 'center', gap: 8,
          // 6/8 + radius 10 matches the menu capsules: the rail now has one
          // row rhythm instead of a 8px project chip next to a 999px capsule.
          padding: '6px 8px', borderRadius: 10,
          cursor: 'pointer',
          // The highlighted wash is no longer painted per row for the active
          // one: it is the travelling pill rendered by `useLiquidPill`.
          // Hovering an inactive row still needs its own cue, and it must not
          // appear under the active row (that would be a second rectangle).
          background: hover && !active ? 'var(--kc-item-hover)' : 'transparent',
          color: active ? tokens.labelPrimary : tokens.labelSecondary,
          // Selection flourish: the one-shot ring pulse runs only when this
          // row BECOMES the active one (the property flips from undefined),
          // so hover / re-renders never replay it.
          transition: 'color 0.18s ease, background 0.14s ease',
          animation: active ? 'kairos-proj-glow 0.7s ease-out' : undefined,
        }}
      >
        <ProjectOutlined style={{
          flex: '0 0 auto',
          // The active row's icon takes the room's copper, the same "this one
          // is lit" language as the menu capsule.
          color: active ? tokens.brand : tokens.labelTertiary,
          animation: active
            ? 'kairos-proj-icon 0.35s cubic-bezier(0.34, 1.56, 0.64, 1)'
            : undefined,
        }} />
        {editing ? (
          <Input
            autoFocus
            size="small"
            value={draft}
            maxLength={120}
            data-testid={`project-rename-input-${project.id}`}
            onClick={stop}
            onDoubleClick={stop}
            onChange={(e) => setDraft(e.target.value)}
            onPressEnter={commit}
            onBlur={commit}
            onKeyDown={(e) => {
              if (e.key === 'Escape') { e.stopPropagation(); cancel(); }
            }}
            style={{ flex: 1, minWidth: 0, fontSize: 13, height: 24 }}
          />
        ) : (
          <div
            data-testid={`project-name-${project.id}`}
            title={t('shell.sidebar.renameHint')}
            style={{
              flex: 1, minWidth: 0,
              fontSize: 13, fontWeight: active ? 600 : 500,
              whiteSpace: 'nowrap', overflow: 'hidden',
              textOverflow: 'ellipsis',
              // The actions float over the row instead of sitting in its flex
              // line, so the name keeps the full width until something is
              // hovered. A mask (not padding) fades the tail under them —
              // padding would re-truncate the label on every hover.
              maskImage: actionsVisible
                ? 'linear-gradient(to right, #000 calc(100% - 30px), transparent)'
                : undefined,
              WebkitMaskImage: actionsVisible
                ? 'linear-gradient(to right, #000 calc(100% - 30px), transparent)'
                : undefined,
              transition: 'color 0.18s ease',
            }}
          >
            {project.name || project.id}
          </div>
        )}
        {/* One cluster, floated over the row's right edge. It used to be two
            in-flow buttons, which cost 52px of a 180px rail on every row —
            long project names were truncated for buttons nobody was hovering. */}
        <div
          className="kc-proj-actions"
          style={{
            position: 'absolute', right: 6, top: '50%',
            transform: 'translateY(-50%)',
            display: 'flex', alignItems: 'center', gap: 2,
            opacity: actionsVisible ? 1 : 0,
            pointerEvents: actionsVisible ? 'auto' : 'none',
            transition: 'opacity 0.12s ease',
          }}
        >
        {/* Pin button — a pinned row keeps its filled pin visible, so the
            order of the list is always explainable at a glance. Unpinned rows
            only offer it on hover, like the delete button. */}
        <Tooltip
          title={pinned ? t('shell.sidebar.unpinProject') : t('shell.sidebar.pinProject')}
          placement="right"
        >
          <Button
            type="text"
            size="small"
            icon={pinned ? <PushpinFilled /> : <PushpinOutlined />}
            onClick={(e) => { stop(e); onTogglePin(); }}
            data-testid={`project-pin-${project.id}`}
            aria-pressed={pinned}
            aria-label={pinned
              ? t('shell.sidebar.unpinProject')
              : t('shell.sidebar.pinProject')}
            style={{
              color: pinned ? tokens.labelPrimary : tokens.labelTertiary,
              opacity: pinned || hover || active ? 1 : 0,
              transition: 'opacity 0.12s, color 0.12s',
              padding: '0 4px', height: 22, minWidth: 22,
            }}
            onMouseEnter={(e) => { e.currentTarget.style.color = tokens.labelPrimary; }}
            onMouseLeave={(e) => {
              e.currentTarget.style.color = pinned
                ? tokens.labelPrimary : tokens.labelTertiary;
            }}
          />
        </Tooltip>
        {/* Delete button — only visible on hover (or when active).
            Uses Popconfirm so the user gets one extra click before
            the project is gone. */}
        <Popconfirm
          title={t('shell.sidebar.deleteProjectTitle', { name: project.name || project.id })}
          description={t('shell.sidebar.deleteProjectDescription')}
          okText={t('common.delete')}
          okType="danger"
          cancelText={t('common.cancel')}
          onConfirm={(e) => { stop(e); onDelete(); }}
          onCancel={stop}
        >
          <Button
            type="text"
            size="small"
            icon={<DeleteOutlined />}
            onClick={stop}
            data-testid={`project-delete-${project.id}`}
            aria-label={t('shell.sidebar.deleteProjectAria', { name: project.name || project.id })}
            style={{
              color: tokens.labelTertiary,
              opacity: hover || active ? 1 : 0,
              transition: 'opacity 0.12s, color 0.12s',
              padding: '0 4px', height: 22, minWidth: 22,
            }}
            onMouseEnter={(e) => { e.currentTarget.style.color = tokens.danger; }}
            onMouseLeave={(e) => { e.currentTarget.style.color = tokens.labelTertiary; }}
          />
        </Popconfirm>
        </div>
      </div>
    </Tooltip>
  );
};

export default ChatSidebar;

