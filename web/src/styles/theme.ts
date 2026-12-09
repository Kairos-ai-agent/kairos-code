/**
 * Design tokens — one skin: frosted glass.
 *
 * The window is a sheet of translucent frosted glass floating over a flat,
 * lightly tinted backdrop (see `WallpaperLayer`): panels are milky, borders are
 * light, shadows are wide and soft, and the accent is a single copper — the
 * one colour the reference video's base recipe names (#B66D44, darkened to
 * #A85F38 so white label text on a primary button clears 4.5:1).
 *
 * Why one palette instead of a catalogue:
 *   - There used to be 53 choosable designs (3 house + 50 Atlas). Every one of
 *     them was a whole palette, which meant every new surface had to look
 *     acceptable in 53 combinations — and the picker itself was 53 buttons in
 *     a rail flyout. One skin, done well, is worth more than 53 done twice.
 *   - The light/dark split stays: a glass window is still a window, and the
 *     mode is what says how bright the room is. Mode follows the OS setting
 *     (see `themeStore`), so there is no button for it either.
 *   - The *room* is now selectable (see `palettes.ts`): five hues, one
 *     material. That is the axis users actually asked for — "same glass,
 *     different light" — and it is orthogonal to light/dark, so it does not
 *     multiply the per-surface work the way 53 full designs did.
 *
 * AntD's `theme.token` accepts a flat color/spacing object, so the two halves
 * are kept structurally identical — every key in DARK has a counterpart in
 * LIGHT with the same purpose.
 */

import {
  DEFAULT_PALETTE_ID, PAGE_DARK, PAGE_LIGHT, getPalette, roomFor,
  type GlassRoom,
} from './palettes';

export type ThemeMode = 'light' | 'dark';


export interface ThemeTokens {
  // Surface
  bgBase: string;          // page background
  bgElevated: string;      // sidebar / top bar background
  bgLay1: string;          // raised cards / inputs
  bgLay2: string;          // hover / active states
  bgMenu: string;          // dropdown / popover / select panels
  // Borders
  border: string;          // subtle border
  borderStrong: string;    // focus / strong border
  // Corner radius for AntD-owned surfaces (buttons, inputs, drawers,
  // popovers). Optional: the base palette uses AntD's default.
  radius?: number;
  // Text
  labelPrimary: string;    // main text
  labelSecondary: string;  // secondary text
  labelTertiary: string;   // tertiary / hints
  // Accent
  brand: string;           // primary accent (sender-user bubble, links)
  brandHover: string;
  // Solid fill for primary buttons. In dark mode `brand` is deliberately a
  // light blue (readable as a link/line on a dark pane) — using it as a fill
  // would put white label text at ~2:1. This is the darker, fill-safe value.
  brandFill: string;
  // Roles (chat thread bubbles)
  userBubble: string;      // user message background
  agentBubble: string;     // coder/reviewer/tool message background
  agentBubbleBorder: string;
  toolBubble: string;      // tool call/result block
  reviewerAccent: string;  // reviewer-specific accent
  coderAccent: string;     // coder-specific accent
  // State
  success: string;
  warning: string;
  danger: string;
  // Scrollbar
  scrollbarThumb: string;
  scrollbarThumbHover: string;
  // Optional display font stack (from the Atlas design); falls back to the
  // default Inter stack in toAntdTokens when absent.
  fontFamily?: string;
}

/**
 * Glass, daylight. Surfaces are milky white; the colour in the window comes
 * from the backdrop gradient behind them, so only text is fully opaque.
 */
export const LIGHT: ThemeTokens = {
  // The page is one flat colour now — the room in `palettes.ts`. The default
  // room's own base is the source of truth (not a copy of it), so the window
  // and the appearance swatch can never drift apart.
  bgBase: PAGE_LIGHT,
  // Chrome is a pane, not a slab. 44% white over a coloured room reads as
  // frosted glass; 62% (the previous value) read as plain white paper.
  bgElevated: 'rgba(255, 255, 255, 0.26)',
  bgLay1: 'rgba(255, 255, 255, 0.24)',
  bgLay2: 'rgba(255, 255, 255, 0.22)',
  // Menus need a touch more body than cards: they float over arbitrary
  // content and carry small text, but 0.46 is still clearly translucent.
  bgMenu: 'rgba(255, 255, 255, 0.30)',
  border: 'rgba(255, 255, 255, 0.68)',
  borderStrong: 'rgba(20, 32, 50, 0.14)',
  labelPrimary: '#111b29',
  labelSecondary: '#41506a',
  // #55657c sits at ~4.9:1 on the warm clay base (and ~4.6:1 on a mid pane).
  // The previous #5a6b82 cleared 4.5:1 only against the old pale-blue base —
  // the terracotta room is lighter, and it landed at 4.47:1, just under the
  // line. The tertiary level carries real information (timestamps, file sizes,
  // hints), so it has to clear 4.5:1 rather than look "subtle".
  labelTertiary: '#55657c',
  // Copper, as named by the reference recipe (#B66D44), darkened until it can
  // carry 13px text: 5.2:1 on the clay base and 5.2:1 against white, so the
  // same value works as a link colour and as a primary-button fill.
  brand: '#8F4E2C',
  brandHover: '#7A4022',
  brandFill: '#A85F38',
  userBubble: 'rgba(168, 95, 56, 0.16)',
  agentBubble: 'rgba(255, 255, 255, 0.46)',
  agentBubbleBorder: 'rgba(255, 255, 255, 0.78)',
  toolBubble: 'rgba(255, 255, 255, 0.34)',
  reviewerAccent: '#7c3aed',  // purple
  coderAccent: '#2563eb',     // blue
  success: '#0f7d5c',
  // #a4630a was 4.36:1 on the page and 4.47:1 on a glass pane — below the
  // 4.5:1 WCAG AA line for the 11px hint text that uses this token. #9c5d00
  // is the smallest darkening that clears it on every surface: 4.78:1 on the
  // page, 4.90:1 on a pane, 4.94:1 in a popover. Hue stays amber so it still
  // reads apart from danger (red) and success (green).
  warning: '#9c5d00',
  danger: '#c0281f',
  scrollbarThumb: 'rgba(22, 32, 46, 0.18)',
  scrollbarThumbHover: 'rgba(22, 32, 46, 0.32)',
  radius: 18,
};

/**
 * Glass, night. Same structure, darker room: the panels keep a little more of
 * their own colour so text on them stays legible over a bright wallpaper.
 */
export const DARK: ThemeTokens = {
  // Same rule as LIGHT: the default room's night base, read from the palette.
  bgBase: PAGE_DARK,
  bgElevated: 'rgba(20, 30, 46, 0.44)',
  bgLay1: 'rgba(26, 38, 56, 0.38)',
  bgLay2: 'rgba(255, 255, 255, 0.08)',
  bgMenu: 'rgba(24, 35, 52, 0.52)',
  border: 'rgba(255, 255, 255, 0.16)',
  borderStrong: 'rgba(255, 255, 255, 0.30)',
  labelPrimary: '#eaf1fb',
  labelSecondary: '#aebed4',
  labelTertiary: '#8fa2ba',
  // A light copper: on a near-black pane a #A85F38 fill would sink into the
  // background, so the link/label colour is lifted while the *fill* stays the
  // daylight value (it still carries white text).
  brand: '#E0A070',
  brandHover: '#EFB68C',
  brandFill: '#A85F38',
  userBubble: 'rgba(224, 160, 112, 0.24)',
  agentBubble: 'rgba(255, 255, 255, 0.07)',
  agentBubbleBorder: 'rgba(255, 255, 255, 0.15)',
  toolBubble: 'rgba(255, 255, 255, 0.05)',
  reviewerAccent: '#a78bfa',  // softer purple on dark
  coderAccent: '#60a5fa',     // softer blue on dark
  success: '#34d399',
  warning: '#fbbf24',
  danger: '#f87171',
  scrollbarThumb: 'rgba(255, 255, 255, 0.18)',
  scrollbarThumbHover: 'rgba(255, 255, 255, 0.30)',
  radius: 18,
};

export function tokensFor(
  mode: ThemeMode,
  paletteId: string = DEFAULT_PALETTE_ID,
): ThemeTokens {
  const base = mode === 'dark' ? DARK : LIGHT;
  const palette = getPalette(paletteId);
  // The default room *is* the constant object. Returning it by identity keeps
  // `tokensFor('light') === LIGHT` true, which the theme tests pin and which
  // also keeps ConfigProvider from re-keying on every render.
  if (palette.id === DEFAULT_PALETTE_ID) return base;
  return withRoom(base, roomFor(palette, mode), mode);
}

/** `#rrggbb` → `rgba(r, g, b, a)`. */
function hexToRgba(hex: string, alpha: number): string {
  const h = hex.replace('#', '');
  const r = parseInt(h.slice(0, 2), 16);
  const g = parseInt(h.slice(2, 4), 16);
  const b = parseInt(h.slice(4, 6), 16);
  return `rgba(${r}, ${g}, ${b}, ${alpha})`;
}

/**
 * Re-light the shared tokens for a room. Only the five colour-bearing tokens
 * change: every translucency, radius and shadow stays exactly as the default
 * skin set it, so a new room cannot drift the material.
 */
function withRoom(
  base: ThemeTokens,
  room: GlassRoom,
  mode: ThemeMode,
): ThemeTokens {
  return {
    ...base,
    bgBase: room.base,
    // `brand` is used as text (links, selected labels), so it takes the
    // readable variant; `accent` stays the reference's lighter copper and is
    // only ever a fill, a ring or a dot.
    brand: room.accentText,
    brandHover: mode === 'dark' ? room.accent : room.accentFill,
    brandFill: room.accentFill,
    userBubble: hexToRgba(room.accent, mode === 'dark' ? 0.24 : 0.16),
  };
}

/**
 * Convert our design tokens to the shape AntD's `ConfigProvider.theme.token`
 * expects. AntD uses semantic names (colorBgLayout, colorText, colorPrimary,
 * colorBorder, etc.) so we map our flat tokens into those.
 */
export function toAntdTokens(t: ThemeTokens) {
  return {
    colorPrimary: t.brand,
    colorLink: t.brand,
    colorLinkHover: t.brandHover,
    colorLinkActive: t.brandHover,
    colorBgLayout: t.bgBase,
    colorBgContainer: t.bgLay1,
    colorBgElevated: t.bgElevated,
    colorBorder: t.border,
    colorBorderSecondary: t.border,
    colorText: t.labelPrimary,
    colorTextSecondary: t.labelSecondary,
    colorTextTertiary: t.labelTertiary,
    colorTextDescription: t.labelTertiary,
    colorSuccess: t.success,
    colorWarning: t.warning,
    colorError: t.danger,
    colorInfo: t.coderAccent,
    borderRadius: t.radius ?? 12,
    borderRadiusLG: (t.radius ?? 12) + 4,
    fontFamily: t.fontFamily
      ? `${t.fontFamily}, "PingFang SC", "Microsoft YaHei", "Noto Sans CJK SC", sans-serif`
      : 'Inter, -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", "Microsoft YaHei", "Noto Sans CJK SC", sans-serif',
    // Tighten the default AntD vertical rhythm for a chatty UI.
    controlHeight: 36,
    controlHeightLG: 44,
  };
}

/**
 * Shell breakpoints (px, min-width).
 *
 * The shell has three forms, and the widths that describe them live here so
 * `AppLayout` and `useBreakpoint` cannot drift apart:
 *
 *   xl (>= 1440)  static sidebar 280 · workbench 380 *pushes* the content  ← 舒适
 *   lg (>= 1200)  static sidebar 240 · workbench calls `workbenchPushes`
 *   below lg      sidebar becomes an overlay drawer
 *
 * The rule behind the numbers: the content column must never go below
 * `contentMinWidth`. 1200 - 240 = 960, which is the comfortable floor for a
 * page; below that the sidebar has to stop taking flow space rather than
 * squeeze the page (it used to squeeze it to 128px at 768).
 *
 * Note that `xl` is *not* the workbench's docking threshold. The default
 * desktop window is 1440×900 and its client area is a few pixels narrower
 * than 1440, so a workbench gated on `xl` floated over the chat on every
 * out-of-the-box window — the panel covered the reply it was opened next to.
 * The threshold that matters is "do three columns still fit?" — see
 * `WORKBENCH_DOCK_MIN_WIDTH`.
 */
export const BREAKPOINTS = {
  /** From here the sidebar takes its wide (280px) form. */
  xl: 1440,
  /** From here the sidebar docks (narrower) instead of becoming a drawer. */
  lg: 1200,
} as const;

/** Single-source-of-truth layout constants (px). */
export const LAYOUT = {
  topbarHeight: 52,
  /** Docked sidebar at xl. */
  sidebarWidth: 280,
  /** Docked sidebar between lg and xl — buys the content 40px. */
  sidebarWidthCompact: 240,
  sidebarCollapsedWidth: 0,
  /** Workbench at xl, where it pushes the content instead of covering it. */
  workbenchWidth: 380,
  /** Workbench below xl, where it floats above the content. */
  workbenchWidthOverlay: 360,
  composerMaxWidth: 768,
  threadMaxWidth: 768,
  /** Content column: never narrower than this, or pages start wrapping badly. */
  contentMinWidth: 720,
  /** Default page width, and the wider variant for tables / long lists. */
  pageMaxWidth: 960,
  pageMaxWidthWide: 1120,
  pagePadding: 24,
};

/**
 * Narrowest viewport at which the workbench still *pushes* the page instead
 * of covering it.
 *
 * Derived, not guessed: the three columns have to fit side by side without
 * squeezing the page below `contentMinWidth` —
 *
 *     sidebar(compact 240) + workbench(docked 380) + content(min 720) = 1340
 *
 * plus a 20px tolerance for the scrollbar / rounding. Below this the panel
 * becomes a drawer, because a 300px page is worse than a covered one.
 */
export const WORKBENCH_DOCK_MIN_WIDTH =
  LAYOUT.sidebarWidthCompact + LAYOUT.workbenchWidth + LAYOUT.contentMinWidth + 20;

/**
 * Type scale — the only five sizes app code should reach for. Everything
 * else (28/32/36 display numbers, etc.) is a deliberate exception, not a
 * sixth rung. Keeping this short stops the per-screen drift we measured
 * (we had ~20 distinct inline font sizes, with 11px used 128× — too small
 * for Chinese body text).
 *
 *   xs 12  hints / captions (was 9/10/10.5/11/11.5 — all bumped to 12)
 *   sm 13  secondary text
 *   base 14 primary body (AntD default)
 *   md 16  emphasized / card titles
 *   lg 20  section headings
 */
export const FONT = {
  xs: 12,
  sm: 13,
  base: 14,
  md: 16,
  lg: 20,
} as const;

/**
 * Corner-radius scale — four steps, no more. Replaces the nine stray
 * values (2/4/6/7/8/10/12/16/18) we found inline. `pill` is the only
 * non-numeric member; round everything else to the nearest step.
 *
 *   sm 4   tags, chips, tight controls
 *   md 8   buttons, inputs, default card
 *   lg 12  raised cards / popovers (matches AntD token default)
 *   xl 16  large surfaces
 */
export const RADIUS = {
  sm: 4,
  md: 8,
  lg: 12,
  xl: 16,
  pill: 9999,
} as const;
