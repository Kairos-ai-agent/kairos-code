/**
 * palettes.ts — five rooms for the same sheet of glass.
 *
 * The video this is derived from (能工智人永不为奴「6 种高审美 dashboard 交互」)
 * ships one authoritative base recipe:
 *
 *   background  a lit room — coloured pools, hard-edged discs, a raking streak
 *   glass       白色 45%~60% 透明度, backdrop-filter: blur(28px) saturate(140%)
 *               1px white hairline, a highlight along the top inner edge,
 *               radius 24px, a wide soft shadow
 *   accent      copper #B66D44 for the current item and labels
 *               charts #E7A471 → #C5A0AB vertical gradient
 *   anchor      exactly one near-black card (#1B1B19) to hold the composition
 *
 * The backdrop is deliberately *not* that lit room any more. The pools and
 * discs read as large coloured blobs sliding under the panes, which fights the
 * content and makes every surface look tinted by something that is not there.
 * A room is now one flat colour (`.base`, the same page colour for all five)
 * with no gradient, no blob and no streak: the page reads as a single sheet of
 * paper, and the hue lives where it is meaningful — accent, deep card, chart
 * ramp, and the spill a pane picks up from its corners.
 *
 * Every room draws on the same page colour (`PAGE_LIGHT` / `PAGE_DARK`): five
 * tints of near-white under one sheet of glass only ever read as five slightly
 * dirty whites. Switching rooms changes the accent and the corner spill, and
 * nothing else — the page never shifts hue or exposure under the user.
 *
 * Why these five:
 *   - terracotta  neutral. Warm clay, neither gendered; the author's own room.
 *   - mist        leans male. Steel blue + teal, the "control room" read.
 *   - rose        leans female. Rose clay + mauve + apricot, no bubblegum.
 *   - olive       neutral. Olive + sand + sage; reads expensive, not sweet.
 *   - ink         leans male, and doubles as the dark-first room. Graphite
 *                 paper with copper light — the #1B1B19 anchor card taken
 *                 literally as the whole room.
 *
 * Every room must keep `accentFill` at >= 4.5:1 against white text, because it
 * is the primary-button fill. `accent` is the key colour for charts, chips and
 * the selected-row text, and is checked at >= 4.5:1 against the room's base in
 * tests/palettes.test.ts.
 *
 * The six heritage rooms: the apple-design skill's heritage.md names six
 * Apple style eras — 1-bit classic Mac, Mac OS 8 Platinum, NeXTSTEP, Aqua,
 * Brushed Metal, early-iOS skeuomorphism. Each becomes one room that borrows
 * identity, not behaviour: the era lives in the accent, the fill and the
 * chart ramp only, while the page stays the same one flat colour and every
 * modern floor (4.5:1 contrast, one page colour, dark mode) still holds.
 * They carry `heritage: true` and render as their own group in the picker.
 */

export type PaletteTendency = 'neutral' | 'male' | 'female';

export interface GlassRoom {
  /** The whole backdrop, and the body background: one flat colour. */
  base: string;
  /** Key colour: chips, chart fills, capsules, focus rings, the current dot.
   *  This is the reference's own copper (#B66D44) and it is a *decorative*
   *  value: at 12–13px on a pale pane it lands near 3:1, so it must not carry
   *  body text. */
  accent: string;
  /** The same hue, darkened until it clears 4.5:1 on `base`. This is what
   *  selected labels and links actually use. */
  accentText: string;
  /** Solid fill that carries white text (primary buttons). */
  accentFill: string;
  /** The single near-black card that anchors the composition. */
  deep: string;
  /** Chart ramp, light → deep. */
  chart: [string, string];
}

export interface Palette {
  id: string;
  zh: string;
  en: string;
  tendency: PaletteTendency;
  blurbZh: string;
  light: GlassRoom;
  /** Dark rooms override the base and the accent; everything else is shared. */
  dark: Partial<GlassRoom>;
  /** True for the six Apple-heritage rooms. They render in their own group
   *  at the bottom of the picker, after the five original rooms. */
  heritage?: true;
}

/**
 * The page colour, shared by every room and both modes.
 *
 * A room used to carry its own backdrop tint, and five tints under one sheet of
 * glass read as five slightly dirty whites — the panes picked up a hue that
 * matched nothing on screen. One colour for the page, and the room's hue lives
 * in the accent and in the spill a pane picks up from its corners.
 */
export const PAGE_LIGHT = '#f8f3ec';
export const PAGE_DARK = '#070c15';

export const PALETTES: Palette[] = [
  {
    id: 'terracotta',
    zh: '暖陶',
    en: 'Terracotta',
    tendency: 'neutral',
    blurbZh: '原作者的底座。铜橙强调，暖而不甜，男女都不挑。',
    light: {
      base: PAGE_LIGHT,
      accent: '#B66D44',
      accentText: '#8F4E2C',
      accentFill: '#A85F38',
      deep: '#1B1B19',
      chart: ['#E7A471', '#C5A0AB'],
    },
    dark: {
      base: PAGE_DARK,
      accent: '#E0A070',
      accentText: '#E0A070',
      accentFill: '#A85F38',
      deep: '#0b0908',
      chart: ['#C98F63', '#A98AA0'],
    },
  },
  {
    id: 'mist',
    zh: '雾蓝',
    en: 'Mist',
    tendency: 'male',
    blurbZh: '钢蓝加青灰，像凌晨的机房。冷静、克制，偏男性但不算硬。',
    light: {
      base: PAGE_LIGHT,
      accent: '#3E7BA6',
      accentText: '#2A5C82',
      accentFill: '#2A5C82',
      deep: '#101A24',
      chart: ['#6E9BC0', '#9FC0D6'],
    },
    dark: {
      base: PAGE_DARK,
      accent: '#7FB2DC',
      accentText: '#7FB2DC',
      accentFill: '#2A5C82',
      deep: '#05090f',
      chart: ['#5E8CAD', '#86A9C4'],
    },
  },
  {
    id: 'rose',
    zh: '烟粉',
    en: 'Rose',
    tendency: 'female',
    blurbZh: '玫瑰陶、藕荷和杏色。偏女性，但压掉了甜味，不是少女粉。',
    light: {
      base: PAGE_LIGHT,
      accent: '#C0707E',
      accentText: '#9E4A5C',
      accentFill: '#A24E60',
      deep: '#241A1C',
      chart: ['#DE8E92', '#C9A0BC'],
    },
    dark: {
      base: PAGE_DARK,
      accent: '#E59AA6',
      accentText: '#E59AA6',
      accentFill: '#A24E60',
      deep: '#0b0709',
      chart: ['#C97F84', '#B08AA6'],
    },
  },
  {
    id: 'olive',
    zh: '橄榄',
    en: 'Olive',
    tendency: 'neutral',
    blurbZh: '橄榄绿配暖沙和鼠尾草。偏中性，安静、显贵，不带性别指向。',
    light: {
      base: PAGE_LIGHT,
      accent: '#7D8752',
      accentText: '#5A6338',
      accentFill: '#616A3B',
      deep: '#191B14',
      chart: ['#A8B072', '#C9BE8E'],
    },
    dark: {
      base: PAGE_DARK,
      accent: '#B9C185',
      accentText: '#B9C185',
      accentFill: '#616A3B',
      deep: '#070805',
      chart: ['#8B9459', '#B0A87A'],
    },
  },
  {
    id: 'ink',
    zh: '墨夜铜',
    en: 'Ink',
    tendency: 'male',
    blurbZh: '石墨纸配铜光，把作者那张 #1B1B19 深色卡变成整个房间。暗色最耐看。',
    light: {
      base: PAGE_LIGHT,
      accent: '#A87F5E',
      accentText: '#7C5A40',
      accentFill: '#7C5A40',
      deep: '#1B1B19',
      chart: ['#C29A76', '#A9988C'],
    },
    dark: {
      base: PAGE_DARK,
      accent: '#D9A06C',
      accentText: '#D9A06C',
      accentFill: '#A86940',
      deep: '#0a0908',
      chart: ['#C08A5A', '#9E8B7E'],
    },
  },
  {
    id: 'classic',
    zh: '经典黑白',
    en: 'Classic Mac',
    tendency: 'neutral',
    heritage: true,
    blurbZh: '1984 年 Macintosh 的 1-bit 黑白。黑白即全部，对比度天然拉满。',
    light: {
      base: PAGE_LIGHT,
      accent: '#2B2B28',
      accentText: '#1C1C1A',
      accentFill: '#1F1F1D',
      deep: '#111110',
      chart: ['#C9C9C5', '#8A8A86'],
    },
    dark: {
      base: PAGE_DARK,
      accent: '#E8E8E4',
      accentText: '#E8E8E4',
      accentFill: '#3A3A37',
      deep: '#0A0A09',
      chart: ['#B5B5B1', '#7A7A76'],
    },
  },
  {
    id: 'platinum',
    zh: '铂金灰',
    en: 'Platinum',
    tendency: 'neutral',
    heritage: true,
    blurbZh: 'Mac OS 8 的铂金灰阶，1997。全灰无彩，最像一台可靠的办公机器。',
    light: {
      base: PAGE_LIGHT,
      accent: '#6B7280',
      accentText: '#4B5563',
      accentFill: '#4B5563',
      deep: '#1F2429',
      chart: ['#C3CAD1', '#9AA3AD'],
    },
    dark: {
      base: PAGE_DARK,
      accent: '#A8B0BA',
      accentText: '#A8B0BA',
      accentFill: '#4B5563',
      deep: '#0B0E12',
      chart: ['#8F98A3', '#6F7883'],
    },
  },
  {
    id: 'nextstep',
    zh: 'NeXT 灰',
    en: 'NeXTSTEP',
    tendency: 'neutral',
    heritage: true,
    blurbZh: 'NeXTSTEP 的斜面灰，1993。乔布斯回归前的系统，方正、冷静。',
    light: {
      base: PAGE_LIGHT,
      accent: '#5F6470',
      accentText: '#454A56',
      accentFill: '#454A56',
      deep: '#16181D',
      chart: ['#BCC1CB', '#8F95A3'],
    },
    dark: {
      base: PAGE_DARK,
      accent: '#9AA1B0',
      accentText: '#9AA1B0',
      accentFill: '#454A56',
      deep: '#0A0B0F',
      chart: ['#848B99', '#646B79'],
    },
  },
  {
    id: 'aqua',
    zh: '水蓝玻璃',
    en: 'Aqua',
    tendency: 'neutral',
    heritage: true,
    blurbZh: 'Mac OS X 初代的条纹水蓝，2001。这套玻璃质感的祖师爷。',
    light: {
      base: PAGE_LIGHT,
      accent: '#3D7DC8',
      accentText: '#2A5F9E',
      accentFill: '#2A5F9E',
      deep: '#0E2036',
      chart: ['#A8CDF0', '#7DB3E8'],
    },
    dark: {
      base: PAGE_DARK,
      accent: '#6EA8E0',
      accentText: '#6EA8E0',
      accentFill: '#2A5F9E',
      deep: '#060D18',
      chart: ['#5E93CC', '#3F6F9F'],
    },
  },
  {
    id: 'metal',
    zh: '金属拉丝',
    en: 'Brushed Metal',
    tendency: 'neutral',
    heritage: true,
    blurbZh: 'Pro Apps 的金属拉丝，2004。Final Cut 与 Logic 时代的专业冷灰。',
    light: {
      base: PAGE_LIGHT,
      accent: '#6E6A63',
      accentText: '#57534C',
      accentFill: '#57534C',
      deep: '#23211E',
      chart: ['#C6C0B6', '#A09A90'],
    },
    dark: {
      base: PAGE_DARK,
      accent: '#B3ADA2',
      accentText: '#B3ADA2',
      accentFill: '#57534C',
      deep: '#0B0A09',
      chart: ['#A29C91', '#7C766C'],
    },
  },
  {
    id: 'skeuomorph',
    zh: '拟物年代',
    en: 'Early iOS',
    tendency: 'neutral',
    heritage: true,
    blurbZh: '早期 iPhone 的拟物年代，2008。亚麻纹理与光泽按钮，绿色通话键。',
    light: {
      base: PAGE_LIGHT,
      accent: '#4A8F52',
      accentText: '#356E3D',
      accentFill: '#356E3D',
      deep: '#1E2118',
      chart: ['#B7D8BC', '#8FC496'],
    },
    dark: {
      base: PAGE_DARK,
      accent: '#7FBC88',
      accentText: '#7FBC88',
      accentFill: '#356E3D',
      deep: '#070D09',
      chart: ['#6DA377', '#4F7D59'],
    },
  },
];

export const DEFAULT_PALETTE_ID = 'terracotta';

export function getPalette(id: string | undefined | null): Palette {
  if (!id) return PALETTES[0];
  return PALETTES.find((p) => p.id === id) ?? PALETTES[0];
}

/** Resolve a palette's room for one mode. Dark inherits the daylight accents. */
export function roomFor(palette: Palette, mode: 'light' | 'dark'): GlassRoom {
  if (mode === 'light') return palette.light;
  return { ...palette.light, ...palette.dark };
}
