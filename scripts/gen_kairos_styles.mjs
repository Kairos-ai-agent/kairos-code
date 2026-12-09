/**
 * gen_kairos_styles.mjs — merge the UI Style Atlas (ui-style-gallery) into
 * Kairos Code's production style library.
 *
 * Produces:
 *   web/src/styles/designCatalog.ts   — 50 designs as typed token data
 * and patches:
 *   web/src/i18n/locales/*.ts         — shell.sidebar.design.<id> keys
 *   web/src/i18n/parts/shell.json     — same, as the canonical source
 *
 * Run: node scripts/gen_kairos_styles.mjs   (from the project root)
 */
import { readFileSync, writeFileSync, readdirSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, resolve } from 'node:path';

const root = resolve(dirname(fileURLToPath(import.meta.url)), '..');
const galleryJs = resolve(root, 'ui-style-gallery/gallery.js');
const themesCss = resolve(root, 'ui-style-gallery/themes.css');

/* ---------- 1. read + parse the gallery ---------- */
const gallerySrc = readFileSync(galleryJs, 'utf8');
const themesSrc = readFileSync(themesCss, 'utf8');

const themesMatch = gallerySrc.match(/const THEMES\s*=\s*(\[[\s\S]*?\n\];)/);
if (!themesMatch) throw new Error('THEMES array not found in gallery.js');
// The array is plain data — safe to eval in a data-only sandbox.
const THEMES = eval(themesMatch[1].replace(/;$/, ''));

// Parse every [data-theme="x"] { --vars } block.
const palette = {};
const blockRe = /#stage\[data-theme="([^"]+)"\]\s*\{([\s\S]*?)\}/g;
let m;
while ((m = blockRe.exec(themesSrc))) {
  const id = m[1];
  const body = m[2];
  const vars = {};
  const varRe = /--([a-z0-9-]+)\s*:\s*([^;]+);/gi;
  let v;
  while ((v = varRe.exec(body))) vars[`--${v[1]}`] = v[2].trim();
  palette[id] = vars;
}

/* ---------- 2. base palettes (mirrors web/src/styles/theme.ts) ---------- */
const BASE_LIGHT = {
  bgBase: '#ffffff', bgElevated: '#f7f7f8', bgLay1: '#ffffff', bgLay2: '#ececf1',
  border: 'rgb(0 0 0 / 8%)', borderStrong: 'rgb(0 0 0 / 18%)',
  labelPrimary: '#0f1115', labelSecondary: '#5b6068', labelTertiary: '#6b7280',
  brand: '#0f1115', brandHover: '#2a2d33',
  success: '#10a37f', warning: '#d97706', danger: '#dc2626',
};
const BASE_DARK = {
  bgBase: '#0f0f10', bgElevated: '#171719', bgLay1: '#1f1f21', bgLay2: '#2a2a2d',
  border: 'rgb(255 255 255 / 8%)', borderStrong: 'rgb(255 255 255 / 16%)',
  labelPrimary: '#f9fafb', labelSecondary: '#cfd3d6', labelTertiary: '#8a8f96',
  brand: '#f9fafb', brandHover: '#ffffff',
  success: '#34d399', warning: '#fbbf24', danger: '#f87171',
};

/* ---------- 3. build token objects ---------- */
const asNum = (s) => {
  if (s == null) return undefined;
  const n = parseFloat(String(s).replace('px', ''));
  return Number.isFinite(n) ? n : undefined;
};

// Full native token set straight from a gallery palette.
function nativeTokens(vars) {
  const pick = (k, fb) => (vars[k] != null ? vars[k] : fb);
  return {
    bgBase: pick('--bg'),
    bgElevated: pick('--surface', vars['--bg2']),
    bgLay1: pick('--surface2', vars['--bg2']),
    bgLay2: pick('--surface3', vars['--bg2']),
    border: pick('--border'),
    borderStrong: pick('--line', vars['--border']),
    labelPrimary: pick('--text'),
    labelSecondary: pick('--dim', vars['--text']),
    labelTertiary: pick('--faint', vars['--dim']),
    brand: pick('--accent'),
    brandHover: pick('--accent2', vars['--accent']),
    userBubble: pick('--surface3', vars['--bg2']),
    agentBubble: pick('--surface2', vars['--bg2']),
    agentBubbleBorder: pick('--border'),
    toolBubble: pick('--surface', vars['--bg2']),
    success: pick('--ok'),
    warning: pick('--warn'),
    danger: pick('--bad'),
    scrollbarThumb: pick('--border'),
    scrollbarThumbHover: pick('--line', vars['--border']),
    radius: asNum(vars['--radius']),
    fontFamily: vars['--font-b'],
  };
}

// Opposite-mode override: keep the design's identity (accent / radius / font /
// semantic colours) on top of the proven base palette.
function oppositeTokens(native) {
  const o = {
    brand: native.brand,
    brandHover: native.brandHover,
    radius: native.radius,
    fontFamily: native.fontFamily,
    success: native.success,
    warning: native.warning,
    danger: native.danger,
  };
  // Drop undefined so the base palette fills the gaps cleanly.
  Object.keys(o).forEach((k) => o[k] === undefined && delete o[k]);
  return o;
}

/* ---------- 4. assemble the catalog ---------- */
const FAMILY_ORDER = ['极简', '深色', '精致', '复古', '柔和', '数据', '编辑', '自然', '地域'];
const catalog = [];
const ids = [];
for (const t of THEMES) {
  // The gallery's "minimal" collides with the built-in house style, so it is
  // renamed to "radical" when it joins the production library.
  const id = t.id === 'minimal' ? 'radical' : t.id;
  const paletteKey = t.id; // CSS block still uses the original id
  const vars = palette[paletteKey] || {};
  const native = nativeTokens(vars);
  const opposite = oppositeTokens(native);
  const light = t.tone === 'light' ? native : opposite;
  const dark = t.tone === 'dark' ? native : opposite;
  const preview = {
    bg: vars['--bg'] || (t.tone === 'light' ? BASE_LIGHT.bgBase : BASE_DARK.bgBase),
    border: vars['--border'] || (t.tone === 'light' ? 'rgb(0 0 0 / 12%)' : 'rgb(255 255 255 / 14%)'),
    accent: vars['--accent'] || '#888',
  };
  catalog.push({
    id, family: t.f, nameZh: t.n, nameEn: t.en, tone: t.tone,
    mods: t.mods || [], light, dark, preview,
    fontD: vars['--font-d'], fontM: vars['--font-m'],
  });
  ids.push(id);
}

/* ---------- 5. emit designCatalog.ts ---------- */
const tsEntry = (e) => {
  const tok = (o) => JSON.stringify(o, null, 0).replace(/"([^"]+)":/g, '$1:');
  return `  {
    id: ${JSON.stringify(e.id)},
    family: ${JSON.stringify(e.family)},
    nameZh: ${JSON.stringify(e.nameZh)},
    nameEn: ${JSON.stringify(e.nameEn)},
    tone: ${JSON.stringify(e.tone)},
    mods: ${JSON.stringify(e.mods)},
    light: ${tok(e.light)},
    dark: ${tok(e.dark)},
    preview: ${tok(e.preview)},
    fontD: ${JSON.stringify(e.fontD)},
    fontM: ${JSON.stringify(e.fontM)},
  },`;
};

const ts = `/**
 * designCatalog — the 50-style UI Atlas, merged into Kairos Code.
 *
 * AUTO-GENERATED by scripts/gen_kairos_styles.mjs. Do not edit by hand;
 * edit ui-style-gallery/ and re-run the generator.
 *
 * Each entry carries a full token set for its native tone (taken verbatim
 * from the gallery palette) and a complementary set for the opposite mode
 * (the proven LIGHT/DARK base + the design's accent / radius / font /
 * semantic colours). Structure-defining modifiers (brutal, glass, neu, …)
 * live in surfaces.css and are applied via the root [data-mods] attribute.
 */
import type { ThemeTokens } from './theme';

export interface CatalogEntry {
  id: string;
  family: string;
  nameZh: string;
  nameEn: string;
  tone: 'light' | 'dark';
  mods: string[];
  light: Partial<ThemeTokens>;
  dark: Partial<ThemeTokens>;
  preview: { bg: string; border: string; accent: string };
  fontD?: string;
  fontM?: string;
}

export const DESIGN_IDS = ${JSON.stringify(ids)} as const;

export const DESIGN_CATALOG: CatalogEntry[] = [
${catalog.map(tsEntry).join('\n')}
];
`;
writeFileSync(resolve(root, 'web/src/styles/designCatalog.ts'), ts, 'utf8');
console.log(`designCatalog.ts written: ${catalog.length} designs`);

/* ---------- 6. patch i18n locales ---------- */
const i18nDir = resolve(root, 'web/src/i18n/locales');
const files = readdirSync(i18nDir).filter((f) => f.endsWith('.ts'));
let patched = 0;
for (const file of files) {
  const path = resolve(i18nDir, file);
  let src = readFileSync(path, 'utf8');
  const isZh = file === 'zh-CN.ts';
  const lines = catalog
    .map((e) => `  'shell.sidebar.design.${e.id}': ${JSON.stringify(isZh ? e.nameZh : e.nameEn)},`)
    .join('\n');
  // Insert before the final closing "};" of the dict object.
  const idx = src.lastIndexOf('};');
  if (idx === -1) { console.warn(`skip ${file}: no closing };`); continue; }
  src = src.slice(0, idx) + lines + '\n' + src.slice(idx);
  writeFileSync(path, src, 'utf8');
  patched++;
}
console.log(`locales patched: ${patched}/${files.length}`);

// Canonical source: parts/shell.json
const shellJsonPath = resolve(root, 'web/src/i18n/parts/shell.json');
const shell = JSON.parse(readFileSync(shellJsonPath, 'utf8'));
for (const e of catalog) {
  shell[`shell.sidebar.design.${e.id}`] = { zh: e.nameZh, en: e.nameEn };
}
writeFileSync(shellJsonPath, JSON.stringify(shell, null, 2) + '\n', 'utf8');
console.log('parts/shell.json patched');

// Report the family grouping actually produced.
const byFamily = {};
for (const e of catalog) byFamily[e.family] = (byFamily[e.family] || 0) + 1;
console.log('by family:', JSON.stringify(byFamily));
console.log('DESIGN_IDS:', ids.join(', '));
