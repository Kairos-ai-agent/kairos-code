/**
 * AppLayout — the top-level shell (R37 update: bottom-left controls).
 *
 * Layout (minimax-code inspired):
 *
 *   ┌──────────────────────────────────────────────────────────┐
 *   │  ☰  K  Kairos                                            │  ← topbar (minimal)
 *   ├────────────┬─────────────────────────────────────────────┤
 *   │            │                                             │
 *   │  Sidebar   │              Main (Outlet)                  │
 *   │  (chat     │                                             │
 *   │  history)  │                                             │
 *   │            │                                             │
 *   │            │                                             │
 *   ├────────────┴─────────────────────────────────────────────┤
 *   │  Today  Tools                                            │  ← bottom-left footer
 *   │  ⚙ Settings  ☀ Theme                                    │  (continued)
 *   └──────────────────────────────────────────────────────────┘
 *
 * R37 changes (from user feedback):
 *   1. The topbar is now MINIMAL — sidebar toggle + logo only. The
 *      Today / Tools / Settings / Theme controls are moved to a
 *      footer at the bottom of the LEFT rail (so they live in the
 *      same column as the chat history — minimax-code style).
 *   2. The avatar / settings dropdown is GONE from the topbar.
 *   3. The FolderPicker is GONE from the topbar. The project picker
 *      now lives in the bottom-left of the chat composer (see
 *      `ChatComposer.tsx`) — in the action row, next to the
 *      intent-preview chip. This was a dedup pass: rendering the
 *      picker in two places was confusing, so the composer is the
 *      canonical location.
 *
 * The footer is implemented in ChatSidebar (it has the full
 * sidebar context including flex / theming).
 */
import React, { useEffect, useState } from 'react';
import { Outlet, useNavigate } from 'react-router-dom';
import { Layout, Button, Tooltip } from 'antd';
import {
  MenuFoldOutlined, MenuUnfoldOutlined, AppstoreOutlined, SearchOutlined,
} from '@ant-design/icons';

import { useChatStore } from '../stores/chatStore';
import { useSettingsStore } from '../stores/settingsStore';
import { useThemeTokens } from '../hooks/useThemeTokens';
import { useBreakpoint } from '../hooks/useBreakpoint';
import { useT } from '../i18n';
import { LAYOUT } from '../styles/theme';
import api, { onWebSocketMessage } from '../api/client';
import { maybeRefreshProjectsForActivity, syncProjectsFromBackend } from '../utils/projectSync';
import ChatSidebar from './ChatSidebar';
import CommandPalette, { openCommandPalette } from './CommandPalette';
import { SettingsDrawer } from './SettingsDrawer';
import WorkbenchPanel from './WorkbenchPanel';
import TaskTracker from './TaskTracker';
import UpdateBanner from './UpdateBanner';

const { Header, Sider, Content } = Layout;

/**
 * R38.6 §21: detect whether a provider config looks like the user
 * has actually set it (vs. the default placeholder values shipped
 * in DEFAULT). Used by the AppLayout settings mount-load to
 * decide whether to trust localStorage over a possibly-stale
 * backend response.
 *
 * "Configured" = any of:
 *   - any provider has a non-empty apiKey (the strongest signal)
 *   - any provider has a model that differs from the DEFAULT
 *     (catches users who have set the model but not yet the key)
 *   - any provider has an endpointUrl that differs from the
 *     DEFAULT (catches users pointing at a custom proxy)
 *
 * If none of these hold, the localStorage is just the DEFAULT
 * and the backend should win.
 */
const isProviderConfigured = (p: {
  openai: { apiKey: string; model: string; endpointUrl: string };
  anthropic: { apiKey: string; model: string; endpointUrl: string };
}): boolean => {
  if (p.openai?.apiKey && p.openai.apiKey.length > 0) return true;
  if (p.anthropic?.apiKey && p.anthropic.apiKey.length > 0) return true;
  if (p.openai?.model && p.openai.model !== 'gpt-4o') return true;
  if (p.anthropic?.model && p.anthropic.model !== 'claude-3-5-sonnet-latest') return true;
  if (p.openai?.endpointUrl && p.openai.endpointUrl !== 'https://api.openai.com/v1/chat/completions') return true;
  if (p.anthropic?.endpointUrl && p.anthropic.endpointUrl !== 'https://api.anthropic.com/v1/messages') return true;
  return false;
};

const AppLayout: React.FC = () => {
  const t = useT();
  const navigate = useNavigate();
  const tokens = useThemeTokens();
  const projects = useChatStore((s) => s.projects);
  // The list is written through `syncProjectsFromBackend` (utils/projectSync),
  // which merges instead of replacing — the shell no longer speaks to
  // `setProjects` directly.
  const currentProject = useChatStore((s) => s.currentProject);
  const setCurrentProject = useChatStore((s) => s.setCurrentProject);
  const sidebarCollapsed = useChatStore((s) => s.sidebarCollapsed);
  const toggleSidebar = useChatStore((s) => s.toggleSidebar);
  const workbenchOpen = useChatStore((s) => s.workbenchOpen);
  const toggleWorkbench = useChatStore((s) => s.toggleWorkbench);
  const settingsOpen = useSettingsStore((s) => s.drawerOpen);
  const openSettings = useSettingsStore((s) => s.openDrawer);
  const closeSettings = useSettingsStore((s) => s.closeDrawer);
  const setProvider = useSettingsStore((s) => s.setProvider);

  // First-time projects load, done once at mount.
  //
  // R38.6 §19 / R41: localStorage is the user's instant-render cache; the
  // backend is the source of truth for WHICH projects exist. The old merge
  // compared list *lengths* and, whenever the local list was shorter, kept
  // only the ids it already had:
  //     merged = backendList.filter((p) => localIds.has(p.id));
  // A project that was born in the backend — a WeChat / IM conversation
  // creates one the moment someone messages the bot (`微信 · <id>@im.b`), no
  // browser involved — is never in localStorage, so it was filtered out on
  // every single load. Not even F5 brought it back; that is the reported bug
  // ("微信 chatbot 对话后 UI 里看不到新项目").
  //
  // The rule now (see `mergeProjectLists`): every project the backend returns
  // is in the result, local-only entries are gone (deleted / archived), and
  // for ids in both the local copy wins so a rename the user typed is never
  // undone by a stale read. A read that FAILS (or answers with a payload we
  // cannot read) changes nothing — the cache is the only copy left.
  useEffect(() => {
    let alive = true;
    syncProjectsFromBackend().then((merged) => {
      if (!alive || merged === null) return;   // nothing trustworthy arrived
      // R38.6: reconcile stale localStorage state. If the persisted
      // currentProject no longer exists on the backend (because the
      // user moved to a new data dir / new backend), clear it so
      // the composer doesn't fire requests against a 404 project.
      const persisted = useChatStore.getState().currentProject;
      if (persisted && !merged.find((p) => p.id === persisted.id)) {
        setCurrentProject(null);
      }
      // Auto-pick the first project only when there's truly no
      // current selection (after the reconciliation above).
      if (merged.length > 0 && !useChatStore.getState().currentProject) {
        setCurrentProject(merged[0]);
      }
    });
    return () => { alive = false; };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  // A project can also appear *while the app is open*: the WeChat / IM lane
  // creates it server-side and only announces it on the activity stream, so
  // the sidebar kept showing whatever it had read at boot until the user
  // reloaded. The shell owns the list, so it listens here (the chat page's
  // activity chain calls the same helper, and the throttle in `projectSync` is
  // shared — a burst of events, or the same event seen by both listeners,
  // costs at most one GET /projects per second). A failed read is silent and
  // never clears the list.
  useEffect(() => {
    const off = onWebSocketMessage((data) => {
      if (!data || (data.type || '') !== 'activity' || !data.message) return;
      maybeRefreshProjectsForActivity(data.message);
    });
    return off;
  }, []);

  // R38.6 §21: load LLM provider settings on mount so the composer
  // model chip shows the user's actual configured model (not the
  // store default) right after page load. Without this, the user
  // sees "gpt-4o" in the chip until they open the Settings
  // drawer, even though their saved setting is "example-model".
  //
  // The SettingsDrawer also loads these on open, but that path
  // doesn't help the composer on the chat page. Doing it here
  // at the app-shell level means every page sees the right
  // model from the start.
  //
  // The fetch is best-effort: if the backend is unreachable
  // (offline / first paint), the store keeps its defaults and
  // the user can retry by opening the Settings drawer.
  //
  // R38.6 §21: localStorage-first merge — the same pattern as
  // the projects load above. The user reported
  // "llm model设置又丢失了" (LLM model lost again after refresh):
  //   - zustand persist restores from localStorage (good)
  //   - AppLayout mount fetches /api/projects/settings
  //   - if the backend is stale (pre-§14 code) or returning
  //     default-looking data, the setProvider(...) call can
  //     overwrite the user's localStorage with default values,
  //     making the chip flip from "example-model" back to
  //     "gpt-4o" after the user has already configured it.
  // We defend against this by preferring localStorage whenever
  // it has a configured provider (non-empty apiKey OR non-default
  // model). The backend is only used as the source of truth for
  // fresh installs (no localStorage data yet).
  useEffect(() => {
    api.get('/projects/settings').then((r) => {
      const d = r.data || {};
      if (!d.provider) return;
      // The store was already rehydrated by zustand persist at
      // module load. Compare the localStorage value to the
      // backend's.
      const local = useSettingsStore.getState().provider;
      const localLooksConfigured = isProviderConfigured(local);
      if (localLooksConfigured) {
        // User has explicit config in localStorage. Don't
        // overwrite with a possibly-stale backend response.
        // This is the same defensive pattern as the projects
        // load above: trust the user's most recent state.
        return;
      }
      // No local config (first visit, or user cleared
      // localStorage). Adopt the backend's provider.
      setProvider(d.provider);
    }).catch(() => { /* offline / first paint — keep localStorage */ });
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  // Watch for new projects (e.g. user just created one) and promote
  // them to current when the user is on the new-chat landing page.
  useEffect(() => {
    if (!currentProject && projects.length > 0) {
      setCurrentProject(projects[0]);
    }
  }, [projects, currentProject, setCurrentProject]);

  // ----- Responsive shell -------------------------------------------------  //
  // Every width below used to be a hardcoded constant, so the content column
  // was simply "whatever is left": 800px at 1440, 384px at 1024, 128px at 768.
  // The three forms (see BREAKPOINTS in styles/theme.ts) fix that by deciding
  // *who gives way* at each width:
  //
  //   sidebar   docks (280 at xl, 240 below) · drawer below lg
  //   workbench takes flow space (pushes the page) whenever the three columns
  //             still fit — WORKBENCH_DOCK_MIN_WIDTH, not `xl`; covers the
  //             page only in a genuinely narrow window
  //
  // The workbench gate is width-based, not bucket-based, because the default
  // desktop window (1440×900) has a client width just under 1440: gating on xl
  // made the panel float *over* the chat on every stock window.
  const bp = useBreakpoint();
  // The drawer state for the `sm` form. The docked form keeps using the
  // persisted `sidebarCollapsed`; they are deliberately separate so shrinking
  // the window does not silently overwrite the user's docked preference.
  const [overlayNavOpen, setOverlayNavOpen] = useState(false);
  const navCollapsed = bp.sidebarDocked ? sidebarCollapsed : !overlayNavOpen;
  const toggleNav = () => {
    if (bp.sidebarDocked) toggleSidebar();
    else setOverlayNavOpen((open) => !open);
  };
  // The workbench has the same two forms as the nav. In a narrow window it
  // covers the page instead of squeezing it — and a 360px cover on a 1024
  // window swallows the composer's send button (measured at 768: the button
  // was fully hidden). So the covering form starts *closed* and opens only on
  // request, exactly like the nav drawer.
  const [overlayWorkbenchOpen, setOverlayWorkbenchOpen] = useState(false);
  useEffect(() => {
    // Widening into the pushing range hands control back to the docked
    // preference (and drops the scrim of the covering form).
    if (bp.workbenchPushes) setOverlayWorkbenchOpen(false);
  }, [bp.workbenchPushes]);

  const dockedSidebarWidth = bp.size === 'xl'
    ? LAYOUT.sidebarWidth
    : LAYOUT.sidebarWidthCompact;
  const resolvedSidebarWidth = navCollapsed ? LAYOUT.sidebarCollapsedWidth : dockedSidebarWidth;

  // R38.6 §26: right-side Workbench panel width. The Content area
  // shrinks to accommodate it; we don't overlay (which would hide
  // the chat) — minimax-code's right panel pushes the main area.
  //
  // One control, one place: the shell topbar owns the only show/hide
  // button (see the Header below). The panel header and the collapsed
  // rail used to carry their own copies, so two identical buttons were
  // on screen at once — topbar + header toggle while open, topbar +
  // rail button while closed. Both copies are gone, and "closed" now
  // means collapsed to 0 instead of leaving an empty 44px rail whose
  // only content was the duplicate button.
  //
  // P0 fix: the panel only exists when there is a project to show. It used to
  // be rendered — and push 360px — on a first run with zero projects, which is
  // how one screen ended up with four empty states and an 800px content column.
  // With no project the workbench is gone entirely (not even the rail): there
  // is nothing behind it, so a reopen affordance would be a dead end.
  const workbenchVisible = Boolean(currentProject);
  // Docked form → the persisted preference decides. Covering form → the local
  // drawer state decides; the two are kept apart so that resizing the window
  // never silently rewrites the user's docked choice.
  const workbenchPaneOpen = bp.workbenchPushes ? workbenchOpen : overlayWorkbenchOpen;
  const toggleWorkbenchPane = () => {
    if (bp.workbenchPushes) toggleWorkbench();
    else setOverlayWorkbenchOpen((open) => !open);
  };
  const workbenchWidth = workbenchPaneOpen
    ? (bp.workbenchPushes ? LAYOUT.workbenchWidth : LAYOUT.workbenchWidthOverlay)
    : 0;

  // Below lg the sidebar stops taking flow space and floats instead: at 1200
  // and under, a docked 240px rail would eat the column the page needs.
  const overlaySidebarStyle: React.CSSProperties = bp.sidebarDocked
    ? {}
    : {
        position: 'absolute', top: 0, insetInlineStart: 0, bottom: 0, zIndex: 92,
        boxShadow: navCollapsed ? 'none' : '0 12px 32px rgb(0 0 0 / 18%)',
      };
  // The workbench only pushes the content at xl. Between lg and xl it would
  // leave the page 560px, so it floats over the right edge instead.
  const overlayWorkbenchStyle: React.CSSProperties = bp.workbenchPushes
    ? {}
    : {
        position: 'absolute', top: 0, insetInlineEnd: 0, bottom: 0, zIndex: 95,
        boxShadow: '-12px 0 32px rgb(0 0 0 / 16%)',
      };

  return (
    <Layout style={{ minHeight: '100vh', background: 'transparent' }}>
      {/* ----- Topbar: minimal — sidebar toggle + logo only ----- */}
      <Header
        style={{
          position: 'sticky', top: 0, zIndex: 100,
          height: LAYOUT.topbarHeight, lineHeight: `${LAYOUT.topbarHeight}px`,
          padding: '0 16px',
          display: 'flex', alignItems: 'center', gap: 12,
          background: tokens.bgElevated,
          borderBottom: `1px solid ${tokens.border}`,
        }}
      >
        <Button
          type="text"
          icon={navCollapsed ? <MenuUnfoldOutlined /> : <MenuFoldOutlined />}
          onClick={toggleNav}
          aria-label={t('shell.appLayout.toggleSidebar')}
          style={{ color: tokens.labelSecondary }}
        />
        <div
          onClick={() => navigate('/')}
          style={{
            display: 'flex', alignItems: 'center', gap: 8,
            cursor: 'pointer', userSelect: 'none',
            fontWeight: 600, fontSize: 15,
            color: tokens.labelPrimary,
          }}
        >
          {/* R38.6 §34: brand K icon. The topbar logo is
              24×24 to fit comfortably next to the 16px
              "Kairos Code" wordmark. The img element lets the
              browser cache it; we set width/height explicitly
              so the layout doesn't reflow when the image loads. */}
          <img
            src="/branding/kairos-icon-64.png"
            alt={t('shell.brandName')}
            width={24}
            height={24}
            style={{
              borderRadius: 8,
              display: 'block',
              objectFit: 'cover',
            }}
          />
          {t('shell.brandName')}
        </div>
        <div style={{ flex: 1 }} />
        {/* Command palette entry point. The shortcut is what people use; this
            chip exists so the shortcut is *discoverable* — a keyboard-only
            feature that nobody knows about is a feature nobody has. */}
        <button
          type="button"
          className="kc-cmd-hint"
          data-testid="topbar-command-hint"
          onClick={openCommandPalette}
          aria-label={t('cmd.open')}
          title={t('cmd.open')}
        >
          <SearchOutlined style={{ fontSize: 12 }} />
          <span>{t('cmd.hint')}</span>
          <span className="kc-cmd-kbd">⌘K</span>
        </button>
        {/* The workbench's entry point always lives here, in the shell's own
            topbar — not pinned to the content's top-right corner, where it
            used to land on a page's own header controls.

            It is shown in *both* forms on purpose. It used to be hidden once
            the panel was docked (the rail next to the panel was the only way
            in), which meant the "open the workbench" button vanished exactly
            when the user's window was wide enough. One control, one place,
            every width. */}
        {workbenchVisible && (
          <Tooltip
            title={workbenchPaneOpen
              ? t('bench.workbench.hide')
              : t('bench.workbench.show')}
            placement="bottomRight"
          >
            <Button
              type="text"
              icon={<AppstoreOutlined />}
              onClick={toggleWorkbenchPane}
              data-testid="workbench-topbar-toggle"
              aria-label={workbenchPaneOpen
                ? t('bench.workbench.hide')
                : t('bench.workbench.show')}
              aria-pressed={workbenchPaneOpen}
              style={{ color: workbenchPaneOpen ? tokens.labelPrimary : tokens.labelSecondary }}
            />
          </Tooltip>
        )}
      </Header>

      {/* `position: relative` is what the floating sidebar / workbench anchor
          to below xl — they are absolutely positioned inside this box. */}
      <Layout style={{ position: 'relative' }}>
        {/* Scrim for the drawer form: tapping outside closes the nav. It only
            exists when the sidebar is floating AND open. */}
        {!bp.sidebarDocked && overlayNavOpen && (
          <div
            data-testid="nav-scrim"
            onClick={() => setOverlayNavOpen(false)}
            style={{
              position: 'absolute', inset: 0, zIndex: 90,
              background: 'rgb(0 0 0 / 28%)',
            }}
          />
        )}
        <Sider
          width={resolvedSidebarWidth}
          collapsedWidth={0}
          collapsible={false}
          trigger={null}
          style={{
            background: tokens.bgElevated,
            borderInlineEnd: `1px solid ${tokens.border}`,
            transition: 'width 0.18s ease',
            overflow: 'hidden',
            ...overlaySidebarStyle,
            // The outer Layout only carries `minHeight: 100vh`, i.e. auto
            // height, so the `height: 100%` this column inherits from App.css
            // resolved against auto: the whole column collapsed to its content
            // height and the nav grid floated mid-column with dead space under
            // it instead of pinning to the bottom-left. The shell owns the
            // viewport height (pages must not compute it — see
            // tests/test_chat_thread_fills_its_slot.py), so derive the slot from
            // the same constant the Header and the Content box use.
            height: `calc(100vh - ${LAYOUT.topbarHeight}px)`,
          }}
        >
          <ChatSidebar />
        </Sider>
        <Content style={{
          background: 'transparent',
          overflow: 'hidden',
          display: 'flex',
          flexDirection: 'column',
          // Fill whatever the side columns left, and never let a wide child
          // (a table, a card row) push the column past its slot.
          flex: 1,
          minWidth: 0,
          minHeight: 0,
          // Give the Content box a *definite* height, derived from the same
          // constant the Header uses so the two cannot drift apart. Without
          // it, descendants resolving `height: '100%'` get `auto` (the outer
          // Layout is `minHeight: 100vh`, i.e. auto height) — which is why
          // every page used to hardcode `calc(100vh - 52px)`. That hardcoding
          // ignored everything else living in this column: as soon as
          // <UpdateBanner /> rendered, the page was taller than its real slot
          // and `overflow: hidden` clipped the bottom away, unscrollably.
          height: `calc(100vh - ${LAYOUT.topbarHeight}px)`,
        }}>
          <UpdateBanner />
          {/* The page gets exactly the space the banner left over, and owns
              its own scrolling when its content is taller than the viewport. */}
          <div
            data-testid="app-content-slot"
            style={{
              flex: 1, minHeight: 0, display: 'flex',
              flexDirection: 'column', overflow: 'auto',
            }}
          >
            <Outlet />
          </div>
        </Content>
        {/* Right-side Workbench. When open it hosts WorkbenchPanel
            + TaskTracker; when closed the column collapses to 0 and
            nothing is rendered. The topbar button in the Header above
            is the only show/hide affordance — the panel header toggle
            and the 44px rail's reopen button were duplicates of it and
            have been removed.

            It only mounts when a project is open. Previously it rendered
            unconditionally at 360px wide, so a first run with zero projects
            showed an empty panel, an empty task tracker and an 800px page —
            three empty states fighting for the same attention. */}
        {/* Scrim for the covering workbench. Without it the panel floats on top
            of the page with no way back out on touch, and the page underneath
            still looks interactive when it is not. */}
        {!bp.workbenchPushes && workbenchVisible && overlayWorkbenchOpen && (
          <div
            data-testid="workbench-scrim"
            onClick={() => setOverlayWorkbenchOpen(false)}
            style={{
              position: 'absolute', inset: 0, zIndex: 94,
              background: 'rgb(0 0 0 / 18%)',
            }}
          />
        )}
        {workbenchVisible && workbenchPaneOpen && (
        <Sider
          width={workbenchWidth}
          collapsedWidth={0}
          collapsible={false}
          trigger={null}
          style={{
            background: tokens.bgElevated,
            transition: 'width 0.18s ease',
            overflow: 'hidden',
            ...overlayWorkbenchStyle,
            // The shell owns the viewport height (pages and panels must not
            // compute it — see tests/test_chat_thread_fills_its_slot.py), so
            // this column derives its slot from the same constant as the
            // Header, the Content box and the left Sider — exactly like the
            // left one.
            //
            // Without a *definite* height this Sider was auto-sized: every
            // `height: 100%` inside it resolved against `auto`, so the Files
            // panel grew with its tree instead of scrolling in place, the whole
            // column grew past the viewport and — because the outer Layout is
            // `minHeight: 100vh` — the reader got the page-level scrollbar at
            // the far right of the window, scrolling the entire app to reach
            // the bottom of a file list.
            height: `calc(100vh - ${LAYOUT.topbarHeight}px)`,
          }}
          data-testid="workbench-sider"
        >
          <div style={{
            height: '100%', display: 'flex',
            flexDirection: 'column', minHeight: 0,
          }}>
            {/* A definite-height flex item, so the panel below can fill it
                and its own inner list is the only thing that scrolls. It used
                to be `flex: 0 0 auto` — content height — which made every
                `height: 100%` underneath resolve to `auto`. */}
            <div style={{ flex: 1, minHeight: 0,
                        display: 'flex', flexDirection: 'column' }}>
              <WorkbenchPanel />
            </div>
            <TaskTracker />
          </div>
        </Sider>
        )}
      </Layout>

      <SettingsDrawer open={settingsOpen} onClose={closeSettings} />
      {/* Mounted once, at the shell, so ⌘K works on every route. */}
      <CommandPalette />
    </Layout>
  );
};

export default AppLayout;
