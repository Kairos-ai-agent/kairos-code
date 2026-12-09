/**
 * A very small Markdown renderer for chat replies.
 *
 * Why hand-rolled: the app ships as a frozen single binary and the frontend
 * bundle is part of it. A full Markdown library plus its sanitiser is a large
 * dependency for the subset an assistant reply actually uses — fences, inline
 * code, emphasis, lists, headings, quotes and links. This renders that subset
 * and nothing else.
 *
 * Safety: it never uses ``dangerouslySetInnerHTML``. Every node is a React
 * element, so a reply containing ``<script>`` or a ``javascript:`` URL is text,
 * not markup. Links are restricted to http(s)/mailto.
 *
 * Scope: the renderer is deliberately not CommonMark. It is the grammar an
 * agent reply is written in, and anything outside it stays literal text rather
 * than being silently dropped.
 */
import React from 'react';

/** Colours/styles are passed in so the renderer follows the active theme. */
export interface MarkdownStyle {
  text: string;
  muted: string;
  codeBackground: string;
  codeColor: string;
  border: string;
  link: string;
  mono: string;
}

export const MONO_STACK = 'SF Mono, "JetBrains Mono", Consolas, monospace';

// ------------------------------------------------------------------ inline

const INLINE = /(`[^`\n]+`)|(\*\*[^*\n]+\*\*)|(\*[^*\n]+\*)|(\[[^\]\n]+\]\([^)\s]+\))|(https?:\/\/[^\s<>()]+)/g;

/**
 * Inline formatting for one line of text.
 *
 * Order matters: inline code is matched first so that ``**`` inside a backtick
 * span stays literal, which is what a user expects when they write about
 * Markdown in a reply.
 */
export function renderInline(text: string, s: MarkdownStyle): React.ReactNode[] {
  const out: React.ReactNode[] = [];
  let last = 0;
  let m: RegExpExecArray | null;
  INLINE.lastIndex = 0;
  let key = 0;
  while ((m = INLINE.exec(text)) !== null) {
    if (m.index > last) out.push(text.slice(last, m.index));
    const tok = m[0];
    if (tok.startsWith('`')) {
      out.push(
        <code key={key++} style={{
          fontFamily: MONO_STACK, fontSize: '0.88em',
          background: s.codeBackground, color: s.codeColor,
          border: `1px solid ${s.border}`,
          padding: '1px 6px', borderRadius: 5,
        }}>{tok.slice(1, -1)}</code>,
      );
    } else if (tok.startsWith('**')) {
      out.push(<strong key={key++}>{tok.slice(2, -2)}</strong>);
    } else if (tok.startsWith('*')) {
      out.push(<em key={key++}>{tok.slice(1, -1)}</em>);
    } else if (tok.startsWith('[')) {
      const label = tok.slice(1, tok.indexOf(']'));
      const href = tok.slice(tok.indexOf('](') + 2, -1);
      out.push(href.startsWith('http') || href.startsWith('mailto:')
        ? <a key={key++} href={href} target="_blank" rel="noreferrer noopener"
             style={{ color: s.link }}>{label}</a>
        // A link with an unusable scheme stays visible as text rather than
        // becoming a clickable hazard.
        : <span key={key++}>{label}</span>);
    } else {
      out.push(<a key={key++} href={tok} target="_blank" rel="noreferrer noopener"
                  style={{ color: s.link, wordBreak: 'break-all' }}>{tok}</a>);
    }
    last = m.index + tok.length;
  }
  if (last < text.length) out.push(text.slice(last));
  return out;
}

// ------------------------------------------------------------------- block

interface Block {
  kind: 'code' | 'heading' | 'list' | 'quote' | 'hr' | 'p' | 'table';
  /** Fence language, heading level, or "ul"/"ol" for lists. */
  meta?: string | number;
  lines: string[];
  /** Table cells: rows of columns (only for kind === 'table'). */
  cells?: string[][];
  /** True when the table's second line is the alignment row. */
  hasHeader?: boolean;
  /** Ordered-list numbers as written by the author, one per line. */
  numbers?: number[];
}

/** A table row: pipe-separated cells, with the outer pipes optional. */
function splitTableRow(line: string): string[] {
  let s = line.trim();
  if (s.startsWith('|')) s = s.slice(1);
  if (s.endsWith('|')) s = s.slice(0, -1);
  return s.split('|').map((c) => c.trim());
}

/** The `|---|---|` line that marks the end of a table header. */
const TABLE_DIVIDER = /^\s*\|?\s*:?-{1,}:?\s*(\|\s*:?-{1,}:?\s*)*\|?\s*$/;

/**
 * Is this line the start of a table?
 *
 * A table needs a header row and a divider row under it. Without the
 * divider it is not a table -- a reply that happens to contain a single
 * line with pipes stays a paragraph.
 */
function isTableStart(lines: string[], i: number): boolean {
  if (i + 1 >= lines.length) return false;
  const head = lines[i];
  const next = lines[i + 1];
  if (!head.includes('|')) return false;
  if (!next.includes('|')) return false;
  if (!TABLE_DIVIDER.test(next)) return false;
  return splitTableRow(head).length === splitTableRow(next).length;
}

/**
 * Split a reply into block-level chunks. A line-oriented state machine is
 * enough here and keeps the code readable: fences toggle, everything else is
 * collected until a blank line or a new block starts.
 */
export function parseBlocks(text: string): Block[] {
  const lines = text.replace(/\r\n?/g, '\n').split('\n');
  const blocks: Block[] = [];
  let i = 0;
  while (i < lines.length) {
    const line = lines[i];
    // fenced code
    const fence = line.match(/^\s*```(\w*)\s*$/);
    if (fence) {
      const body: string[] = [];
      i++;
      while (i < lines.length && !/^\s*```\s*$/.test(lines[i])) body.push(lines[i++]);
      i++; // closing fence
      blocks.push({ kind: 'code', meta: fence[1] || '', lines: body });
      continue;
    }
    // horizontal rule
    if (/^\s*(-{3,}|\*{3,}|_{3,})\s*$/.test(line)) {
      blocks.push({ kind: 'hr', lines: [] });
      i++;
      continue;
    }
    // heading
    const h = line.match(/^\s*(#{1,4})\s+(.*)$/);
    if (h) {
      blocks.push({ kind: 'heading', meta: h[1].length, lines: [h[2]] });
      i++;
      continue;
    }
    // blockquote
    if (/^\s*>\s?/.test(line)) {
      const body: string[] = [];
      while (i < lines.length && /^\s*>\s?/.test(lines[i])) {
        body.push(lines[i++].replace(/^\s*>\s?/, ''));
      }
      blocks.push({ kind: 'quote', lines: body });
      continue;
    }
    // table
    if (isTableStart(lines, i)) {
      const cells: string[][] = [splitTableRow(lines[i])];
      i += 2; // header + divider
      while (i < lines.length && lines[i].includes('|') && lines[i].trim()) {
        cells.push(splitTableRow(lines[i]));
        i++;
      }
      blocks.push({ kind: 'table', lines: [], cells, hasHeader: true });
      continue;
    }
    // list (unordered or ordered)
    const ul = /^\s*[-*+]\s+/;
    const ol = /^\s*\d+[.)]\s+/;
    if (ul.test(line) || ol.test(line)) {
      const ordered = ol.test(line);
      const body: string[] = [];
      const numbers: number[] = [];
      const re = ordered ? /^\s*\d+[.)]\s+/ : ul;
      while (i < lines.length) {
        const cur = lines[i];
        const match = cur.match(re);
        if (match) {
          body.push(cur.replace(re, ''));
          // Keep the author's numbers. The renderer used to strip them and
          // let each <ol> count from 1, so a list split by blank lines came
          // out as 1, 1, 1 instead of 1, 2, 3.
          if (ordered) {
            const n = Number(cur.match(/\d+/)?.[0]);
            numbers.push(Number.isFinite(n) ? n : numbers.length + 1);
          }
          i++;
          continue;
        }
        // A loose list: blank lines between items stay inside the list.
        // Look ahead so a blank line followed by prose still closes it.
        if (!cur.trim()) {
          let next = i + 1;
          while (next < lines.length && !lines[next].trim()) next++;
          if (next < lines.length && re.test(lines[next])) {
            // A number that goes backwards starts a new list, not a
            // continuation (e.g. "1. a  2. b" then another "1. c").
            if (ordered) {
              const nextNum = Number(lines[next].match(/\d+/)?.[0]);
              const last = numbers[numbers.length - 1];
              if (Number.isFinite(nextNum) && Number.isFinite(last) && nextNum <= last) break;
            }
            i = next;
            continue;
          }
        }
        break;
      }
      blocks.push({
        kind: 'list',
        meta: ordered ? 'ol' : 'ul',
        lines: body,
        numbers: ordered ? numbers : undefined,
      });
      continue;
    }
    // blank
    if (!line.trim()) { i++; continue; }
    // paragraph: until a blank line or the start of another block
    const body: string[] = [];
    while (i < lines.length && lines[i].trim()
           && !/^\s*```/.test(lines[i])
           && !/^\s*(#{1,4})\s+/.test(lines[i])
           && !/^\s*>\s?/.test(lines[i])
           && !ul.test(lines[i]) && !ol.test(lines[i])
           && !isTableStart(lines, i)) {
      body.push(lines[i++]);
    }
    blocks.push({ kind: 'p', lines: body });
  }
  return blocks;
}

/**
 * Render ONE parsed block. Exported so the streaming transcript can key and
 * animate each block individually: a reply that grows chunk by chunk mounts
 * only its newly appeared blocks, so each one can fade in without re-running
 * the whole markdown walk.
 */
export function renderBlock(b: Block, s: MarkdownStyle): React.ReactNode {
  switch (b.kind) {
      case 'code':
        return (
          <pre style={{
            fontFamily: MONO_STACK, fontSize: 12, lineHeight: 1.55,
            background: s.codeBackground, color: s.codeColor,
            border: `1px solid ${s.border}`,
            borderRadius: 8, padding: '10px 12px',
            margin: '8px 0', overflowX: 'auto',
            whiteSpace: 'pre',
          }}>
            {b.meta && (
              <div style={{ fontSize: 10, color: s.muted, marginBottom: 6 }}>
                {b.meta}
              </div>
            )}
            <code>{b.lines.join('\n')}</code>
          </pre>
        );
      case 'heading': {
        const level = Number(b.meta) || 1;
        const size = [18, 16, 14.5, 13.5][level - 1] ?? 13.5;
        return (
          <div style={{
            fontSize: size, fontWeight: 700, color: s.text,
            letterSpacing: level <= 2 ? '-0.01em' : undefined,
            margin: level === 1 ? '16px 0 6px' : '14px 0 5px',
          }}>
            {renderInline(b.lines[0] || '', s)}
          </div>
        );
      }
      case 'hr':
        return <hr style={{
          border: 'none', borderTop: `1px solid ${s.border}`, margin: '14px 0',
        }} />;
      case 'quote': {
        const first = b.lines[0] || '';
        const callout = first.match(/^\[!(NOTE|TIP|IMPORTANT|WARNING|CAUTION)\]\s*(.*)$/i);
        if (callout) {
          const kind = callout[1].toUpperCase();
          const restFirst = callout[2] || '';
          const bodyLines = restFirst ? [restFirst, ...b.lines.slice(1)] : b.lines.slice(1);
          const palette: Record<string, { accent: string; bg: string }> = {
            NOTE: { accent: '#3b82f6', bg: 'rgba(59, 130, 246, 0.07)' },
            TIP: { accent: '#10b981', bg: 'rgba(16, 185, 129, 0.07)' },
            IMPORTANT: { accent: '#8b5cf6', bg: 'rgba(139, 92, 246, 0.08)' },
            WARNING: { accent: '#f59e0b', bg: 'rgba(245, 158, 11, 0.08)' },
            CAUTION: { accent: '#ef4444', bg: 'rgba(239, 68, 68, 0.08)' },
          };
          const tone = palette[kind] || palette.NOTE;
          return (
            <div data-callout={kind.toLowerCase()} style={{
              margin: '10px 0',
              padding: '9px 12px',
              borderRadius: 8,
              border: `1px solid ${s.border}`,
              borderInlineStart: `3px solid ${tone.accent}`,
              background: tone.bg,
            }}>
              <div style={{
                fontSize: 11.5, fontWeight: 700, letterSpacing: '0.03em',
                color: tone.accent, marginBottom: bodyLines.length ? 4 : 0,
              }}>
                {kind}
              </div>
              {bodyLines.length > 0 && (
                <div style={{ color: s.text, fontSize: 13.5, lineHeight: 1.65 }}>
                  {bodyLines.map((ln, j) => (
                    <React.Fragment key={j}>
                      {renderInline(ln, s)}
                      {j < bodyLines.length - 1 && <br />}
                    </React.Fragment>
                  ))}
                </div>
              )}
            </div>
          );
        }
        return (
          <blockquote style={{
            margin: '8px 0', paddingLeft: 12,
            borderLeft: `3px solid ${s.border}`, color: s.muted,
          }}>
            {renderInline(b.lines.join('\n'), s)}
          </blockquote>
        );
      }
      case 'list': {
        const ordered = b.meta === 'ol';
        const listStyle = { margin: '6px 0', paddingInlineStart: 20 };
        const items = b.lines.map((li, j) => (
          <li
            key={j}
            value={ordered ? b.numbers?.[j] : undefined}
            style={{ marginBottom: 2 }}
          >
            {renderInline(li, s)}
          </li>
        ));
        // Explicit start/value keep the numbers the model actually wrote,
        // even if streaming or a hand-off renders this block on its own.
        return ordered
          ? <ol start={b.numbers?.[0]} style={listStyle}>{items}</ol>
          : <ul style={listStyle}>{items}</ul>;
      }
      case 'table': {
        const rows = b.cells || [];
        if (!rows.length) return null;
        const head = b.hasHeader ? rows[0] : null;
        const body = b.hasHeader ? rows.slice(1) : rows;
        const cellStyle: React.CSSProperties = {
          borderBottom: `1px solid ${s.border}`,
          padding: '7px 11px',
          textAlign: 'left',
          verticalAlign: 'top',
        };
        return (
          <div style={{
            margin: '10px 0', overflowX: 'auto',
            border: `1px solid ${s.border}`, borderRadius: 8,
          }}>
            <table style={{ borderCollapse: 'collapse', fontSize: 13, width: '100%' }}>
              {head && (
                <thead>
                  <tr style={{ background: s.codeBackground }}>
                    {head.map((c, j) => (
                      <th key={j} style={{ ...cellStyle, fontWeight: 700, color: s.text }}>
                        {renderInline(c, s)}
                      </th>
                    ))}
                  </tr>
                </thead>
              )}
              <tbody>
                {body.map((row, r) => (
                  <tr key={r}>
                    {row.map((c, j) => (
                      <td key={j} style={{
                        ...cellStyle,
                        borderBottom: r === body.length - 1 ? 'none' : cellStyle.borderBottom,
                      }}>{renderInline(c, s)}</td>
                    ))}
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        );
      }
      default:
        return (
          <div style={{ margin: b.lines.length > 1 ? '6px 0' : '2px 0' }}>
            {b.lines.map((ln, j) => (
              <React.Fragment key={j}>
                {renderInline(ln, s)}
                {j < b.lines.length - 1 && <br />}
              </React.Fragment>
            ))}
          </div>
        );
    }
}

/** Render a reply. Memoise at the call site — this walks the whole string. */
export function renderMarkdown(text: string, s: MarkdownStyle): React.ReactNode {
  return parseBlocks(text).map((b, idx) => (
    <React.Fragment key={idx}>{renderBlock(b, s)}</React.Fragment>
  ));
}
