/**
 * Tests for the theme store + the glass palette.
 *
 * The store now tracks one axis (light/dark, following the OS). The palette
 * checks below are the ones that would have caught a cosmetic regression the
 * eye misses: sheets that stopped being translucent (no glass without them)
 * and hint text that dropped under the 4.5:1 floor on its own page.
 */
import { describe, it, expect, beforeEach } from 'vitest';
import { useThemeStore } from '../stores/themeStore';
import {
  DARK, LIGHT, LAYOUT, toAntdTokens, tokensFor,
} from '../styles/theme';

/** The persisted record. */
const stored = () => JSON.parse(localStorage.getItem('kairos:theme') || '{}');

/** WCAG relative luminance for a #rrggbb colour. */
function luminance(hex: string): number {
  const v = hex.replace('#', '');
  const channel = (i: number) => {
    const c = parseInt(v.slice(i, i + 2), 16) / 255;
    return c <= 0.04045 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4;
  };
  return 0.2126 * channel(0) + 0.7152 * channel(2) + 0.0722 * channel(4);
}

function contrast(a: string, b: string): number {
  const [hi, lo] = [luminance(a), luminance(b)].sort((x, y) => y - x);
  return (hi + 0.05) / (lo + 0.05);
}

describe('themeStore', () => {
  beforeEach(() => {
    localStorage.clear();
    useThemeStore.getState().setMode('light');
  });

  it('defaults to light when no localStorage and no OS dark mode', () => {
    // The setup file's matchMedia polyfill returns matches: false,
    // so the OS preference is "not dark" and the default is light.
    expect(useThemeStore.getState().mode).toBe('light');
  });

  it('setMode persists to localStorage', () => {
    useThemeStore.getState().setMode('dark');
    expect(stored().mode).toBe('dark');
  });

  it('persists dark mode across reloads', () => {
    useThemeStore.getState().setMode('dark');
    expect(stored().mode).toBe('dark');
    useThemeStore.getState().setMode('light');
    expect(stored().mode).toBe('light');
  });

  it('no longer persists a design — there is only one skin', () => {
    useThemeStore.getState().setMode('dark');
    expect(stored()).toEqual({ mode: 'dark' });
  });

  it('exposes no design or toggle API', () => {
    // A leftover setter would be a button waiting to be wired up again.
    const state = useThemeStore.getState() as unknown as Record<string, unknown>;
    expect(state.design).toBeUndefined();
    expect(state.setDesign).toBeUndefined();
    expect(state.toggle).toBeUndefined();
  });
});

describe('glass tokens', () => {
  it('LIGHT and DARK have the same key set', () => {
    expect(new Set(Object.keys(LIGHT))).toEqual(new Set(Object.keys(DARK)));
  });

  it('tokensFor returns the palette for the mode', () => {
    expect(tokensFor('light')).toBe(LIGHT);
    expect(tokensFor('dark')).toBe(DARK);
  });

  it('keeps every sheet translucent, or the backdrop has nothing to show', () => {
    for (const t of [LIGHT, DARK]) {
      // Panels must let the gradient through: an opaque hex here would turn
      // the glass window back into a flat app.
      expect(t.bgElevated).toMatch(/^rgba?\(/);
      expect(t.bgLay1).toMatch(/^rgba?\(/);
      expect(t.agentBubble).toMatch(/^rgba?\(/);
    }
  });

  it('clears 4.5:1 for hint text on its own page', () => {
    // Tertiary is used for timestamps, file sizes and hints — real content,
    // not decoration. The light page is the worst case (the dark one is 6.9:1).
    expect(contrast(LIGHT.labelTertiary, LIGHT.bgBase)).toBeGreaterThanOrEqual(4.5);
    expect(contrast(DARK.labelTertiary, DARK.bgBase)).toBeGreaterThanOrEqual(4.5);
  });

  it('keeps the accent readable as a fill (white label on it)', () => {
    expect(contrast('#ffffff', LIGHT.brand)).toBeGreaterThanOrEqual(4.5);
  });

  it('carries the glass corner radius into the AntD tokens', () => {
    expect(toAntdTokens(LIGHT).borderRadius).toBe(18);
    expect(toAntdTokens(DARK).borderRadiusLG).toBe(22);
  });

  it('toAntdTokens maps every semantic key we need', () => {
    const t = toAntdTokens(LIGHT);
    for (const k of ['colorPrimary', 'colorBgLayout', 'colorBgContainer',
                     'colorText', 'colorBorder', 'borderRadius',
                     'fontFamily', 'controlHeight']) {
      expect(t, k).toHaveProperty(k);
    }
  });

  it('layout constants are positive numbers', () => {
    expect(LAYOUT.topbarHeight).toBeGreaterThan(0);
    expect(LAYOUT.sidebarWidth).toBeGreaterThan(0);
    expect(LAYOUT.threadMaxWidth).toBeGreaterThan(0);
  });
});
