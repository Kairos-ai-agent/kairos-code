/**
 * Apple HIG floors, measured rather than eyeballed.
 *
 * The apple-design skill's Lens 1 fails a design on contrast below 4.5:1 for
 * text up to 17pt, and asks cross-platform stacks to answer the OS's Increase
 * Contrast and Reduce Transparency settings. These two checks keep the fix
 * from drifting back: warning text is 11px (well under 17pt), and the glass
 * material must step aside when the OS asks for a more legible screen.
 */
import { describe, it, expect } from 'vitest';
import { DARK, LIGHT } from '../styles/theme';
import { PAGE_DARK, PAGE_LIGHT } from '../styles/palettes';
// The web tsconfig has no Node types and Vitest mocks CSS modules to an empty
// string, so neither `?raw` nor a CSS import can see the source. Read the real
// file from disk — the assertions must be about the CSS users actually ship.
// @ts-expect-error node:fs is present at test runtime (Vitest runs in Node)
import { readFileSync } from 'node:fs';
// @ts-expect-error process exists in Vitest's Node runtime, not in the web tsconfig
const css: string = readFileSync(`${process.cwd()}/src/styles/glass.css`, 'utf8');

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

/** Composite a translucent white pane over the page, as CSS alpha does. */
function overWhite(alpha: number, base: string): string {
  const b = base.replace('#', '');
  const ch = (i: number) => Math.round(
    alpha * 255 + (1 - alpha) * parseInt(b.slice(i, i + 2), 16),
  );
  return '#' + [ch(0), ch(2), ch(4)]
    .map((v) => v.toString(16).padStart(2, '0')).join('');
}

describe('Apple HIG — accessibility', () => {
  it('keeps every light signal colour at 4.5:1 on the page and on a glass pane', () => {
    // accessibility.md > Visual: up to 17pt needs 4.5:1. warning is used at
    // 11px in ChatArtifacts, so it is held to the same line as body text.
    const panes = [PAGE_LIGHT, overWhite(0.22, PAGE_LIGHT), overWhite(0.30, PAGE_LIGHT)];
    for (const surface of panes) {
      for (const [name, color] of [
        ['warning', LIGHT.warning!],
        ['success', LIGHT.success!],
        ['danger', LIGHT.danger!],
        ['labelTertiary', LIGHT.labelTertiary],
      ] as const) {
        expect(contrast(color, surface), `${name} on ${surface}`).toBeGreaterThanOrEqual(4.5);
      }
    }
  });

  it('keeps every dark signal colour at 4.5:1 on the night page', () => {
    for (const [name, color] of [
      ['warning', DARK.warning!],
      ['success', DARK.success!],
      ['danger', DARK.danger!],
      ['labelTertiary', DARK.labelTertiary],
    ] as const) {
      expect(contrast(color, PAGE_DARK), name).toBeGreaterThanOrEqual(4.5);
    }
  });
});

describe('Apple HIG — system preferences', () => {
  it('answers Increase Contrast and Reduce Transparency with opaque fills', () => {
    // liquid-glass.md: "Respond to prefers-color-scheme, prefers-contrast:
    // more, and prefers-reduced-motion by switching to opaque fills and
    // dropping morph animations."
    expect(css).toMatch(/@media[^{]*prefers-contrast:\s*more/);
    expect(css).toMatch(/@media[^{]*prefers-reduced-transparency:\s*reduce/);

    const start = css.indexOf('@media (prefers-contrast: more)');
    expect(start).toBeGreaterThan(-1);
    const block = css.slice(start, css.indexOf('\n}', start) + 2);
    expect(block).toContain('background-color: #ffffff');
    expect(block).toContain('backdrop-filter: none');
    expect(block).toContain('background-color: #141e2e');
  });

  it('keeps the default material intact when no preference is set', () => {
    // The accessibility fallback must not become the default look: the
    // normal glass recipe still blurs and carries its sheen.
    expect(css).toContain('backdrop-filter: blur(var(--kc-blur-chrome))');
    expect(css).toContain('--kc-sheen');
  });
});
