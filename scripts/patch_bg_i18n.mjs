import { readFileSync, writeFileSync, readdirSync } from 'node:fs';
import { join } from 'node:path';

const I18N = 'web/src/i18n';
const KEYS = [
  ['shell.sidebar.background', '背景', 'Background'],
  ['shell.sidebar.backgroundClear', '清除', 'Clear'],
  ['shell.sidebar.backgroundHint', '点击或拖拽图片到此处', 'Click or drag an image here'],
  ['shell.sidebar.backgroundBusy', '处理中…', 'Processing…'],
  ['shell.sidebar.backgroundOpacity', '透明度', 'Opacity'],
  ['shell.sidebar.backgroundError', '图片读取失败，请换一张', 'Could not read the image, try another'],
];

// 1) parts/shell.json (canonical source) — flat {zh,en} objects.
const shellPath = join(I18N, 'parts/shell.json');
const shell = JSON.parse(readFileSync(shellPath, 'utf8'));
for (const [k, zh, en] of KEYS) shell[k] = { zh, en };
writeFileSync(shellPath, JSON.stringify(shell, null, 2) + '\n', 'utf8');
console.log('parts/shell.json patched');

// 2) locales/*.ts — insert before the final `};`.
const dir = join(I18N, 'locales');
const files = readdirSync(dir).filter((f) => f.endsWith('.ts'));
let patched = 0;
for (const f of files) {
  const path = join(dir, f);
  let src = readFileSync(path, 'utf8');
  if (src.includes("'shell.sidebar.background':")) continue; // idempotent
  const isZh = f === 'zh-CN.ts';
  const block = KEYS
    .map(([k, zh, en]) => `  '${k}': "${isZh ? zh : en}",`)
    .join('\n');
  const idx = src.lastIndexOf('};');
  if (idx === -1) { console.error('skip (no };):', f); continue; }
  src = src.slice(0, idx) + block + '\n' + src.slice(idx);
  writeFileSync(path, src, 'utf8');
  patched++;
}
console.log(`locales patched: ${patched}/${files.length}`);
