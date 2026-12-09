/**
 * The five rooms.
 *
 * These are the checks the eye misses: a room whose copper is too light to
 * read as a 13px label, a night room that is not actually darker than its day
 * room, or two palettes that collapse into the same backdrop. Everything else
 * about a palette is taste; these are the floors.
 */
import { describe, it, expect } from 'vitest';
import {
  DEFAULT_PALETTE_ID, PAGE_DARK, PAGE_LIGHT, PALETTES, getPalette, roomFor,
} from '../styles/palettes';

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

describe('palettes', () => {
  it('ships eleven rooms with unique ids', () => {
    expect(PALETTES).toHaveLength(11);
    expect(new Set(PALETTES.map((p) => p.id)).size).toBe(11);
  });

  it('covers all three tendencies the picker advertises', () => {
    const set = new Set(PALETTES.map((p) => p.tendency));
    expect(set.has('neutral')).toBe(true);
    expect(set.has('male')).toBe(true);
    expect(set.has('female')).toBe(true);
  });

  it('gives every room one flat backdrop, no gradient recipe left', () => {
    for (const p of PALETTES) {
      // A room is a single colour now. Anything that would paint a blob or a
      // wash behind the panes has to stay out of the data, or the backdrop
      // and the picker's chip drift apart.
      expect(p.light.base, p.id).toMatch(/^#[0-9a-f]{6}$/);
      expect(Object.keys(p.light)).not.toContain('pools');
      expect(Object.keys(p.light)).not.toContain('discs');
      expect(Object.keys(p.light)).not.toContain('wash');
    }
  });

  it('uses one page colour for every room', () => {
    // The page is one sheet, not five tints: switching rooms must not change
    // the backdrop's hue or exposure, only the accent.
    for (const p of PALETTES) {
      expect(p.light.base, p.id).toBe(PAGE_LIGHT);
      expect(roomFor(p, 'dark').base, p.id).toBe(PAGE_DARK);
    }
    const l = luminance(PAGE_LIGHT);
    expect(l).toBeGreaterThan(0.85);
    expect(l).toBeLessThan(0.97);
  });

  it('keeps the accent readable as small text on its own base', () => {
    for (const p of PALETTES) {
      const ratio = contrast(p.light.accentText, p.light.base);
      expect(ratio, `${p.id} accentText on base`).toBeGreaterThanOrEqual(4.5);
    }
  });

  it('keeps the fill readable under a white label', () => {
    for (const p of PALETTES) {
      const ratio = contrast('#ffffff', p.light.accentFill);
      expect(ratio, `${p.id} accentFill under white`).toBeGreaterThanOrEqual(4.5);
    }
  });

  it('makes every night room darker than its day room', () => {
    for (const p of PALETTES) {
      const day = luminance(p.light.base);
      const night = luminance(roomFor(p, 'dark').base);
      expect(night, `${p.id} night base`).toBeLessThan(day);
    }
  });

  it('leaves no per-room backdrop or pane tint behind', () => {
    for (const p of PALETTES) {
      // The page is one colour and the panes' corner light is white; a room
      // that still carries its own spill values would quietly repaint both.
      expect(Object.keys(p.light)).not.toContain('spillA');
      expect(Object.keys(p.light)).not.toContain('spillB');
    }
  });

  it('falls back to the default room for an unknown id', () => {
    expect(getPalette('nope').id).toBe(DEFAULT_PALETTE_ID);
    expect(getPalette(undefined).id).toBe(DEFAULT_PALETTE_ID);
    expect(getPalette('rose').id).toBe('rose');
  });
});

describe('apple heritage rooms', () => {
  // The six eras the apple-design skill's heritage.md names, in its own order.
  const HERITAGE_IDS = [
    'classic', 'platinum', 'nextstep', 'aqua', 'metal', 'skeuomorph',
  ];

  it('ships the six eras after the five originals, flagged heritage', () => {
    expect(PALETTES.slice(0, 5).every((p) => !p.heritage)).toBe(true);
    expect(PALETTES.slice(5).map((p) => p.id)).toEqual(HERITAGE_IDS);
    expect(PALETTES.slice(5).every((p) => p.heritage)).toBe(true);
  });

  it('keeps every heritage accent readable in the dark room too', () => {
    for (const p of PALETTES.filter((x) => x.heritage)) {
      const room = roomFor(p, 'dark');
      const ratio = contrast(room.accentText, room.base);
      expect(ratio, `${p.id} dark accentText on base`).toBeGreaterThanOrEqual(4.5);
    }
  });

  it('does not let two eras collapse into the same hue family', () => {
    // Aqua is the only blue of the six; skeuomorph deliberately takes the
    // green call-button hue so the two 2000s eras stay tellable apart, and
    // classic is the near-black 1-bit identity.
    expect(getPalette('aqua').light.accent.toLowerCase()).toBe('#3d7dc8');
    expect(getPalette('skeuomorph').light.accent.toLowerCase()).toBe('#4a8f52');
    expect(getPalette('classic').light.accent.toLowerCase()).toBe('#2b2b28');
  });

  it('defaults to an original room, not a heritage one', () => {
    expect(getPalette(DEFAULT_PALETTE_ID).heritage).toBeFalsy();
  });
});
