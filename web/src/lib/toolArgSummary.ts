/**
 * One-line text for every kind of process row: tool arguments, tool failure
 * reasons, and the model's thinking tail.
 *
 * The process panel used to render raw ``JSON.stringify(args)`` next to every
 * step: ``{"code": "import subprocess\\nr = ..."}``. The tool label already
 * says WHAT happened ("运行 Python"); the argument line should say WHICH
 * thing — the path, the pattern, the command — without the JSON punctuation.
 *
 * Values are data, not prose, so they are language-neutral and need no i18n
 * key: a Chinese user and an English user both want to see ``README.md``.
 * Unknown / MCP tools fall back to a compact ``key=value`` form (never raw
 * JSON), because a label we cannot describe must still stay inspectable.
 */

const MAX = 64;

/** Flatten one argument value into a clean, printable fragment. */
function flat(value: unknown, max = MAX): string {
  if (value === null || value === undefined) return '';
  const raw = typeof value === 'string' ? value : String(value);
  const s = raw
    .replace(/\\n/g, ' ')       // escaped newline inside a JSON string
    .replace(/\\r/g, ' ')
    .replace(/\\t/g, ' ')
    .replace(/[\r\n]+/g, ' ')
    .replace(/\\"/g, '"')
    .replace(/\s+/g, ' ')
    .trim();
  return s.length > max ? `${s.slice(0, max)}…` : s;
}

/** First argument that has a usable value, in priority order. */
function pick(args: Record<string, unknown>, keys: string[], max = MAX): string {
  for (const key of keys) {
    const value = args[key];
    if (value !== undefined && value !== null && value !== '') return flat(value, max);
  }
  return '';
}

/**
 * Best-effort field extraction from ``Calling name({...})``.
 *
 * The backend clamps that JSON to 200 chars, so a long `code` or `args`
 * arrives truncated and ``JSON.parse`` fails. Scanning quoted values keeps a
 * useful summary even then — the very case in the bug report.
 */
function scanFields(content: string): Record<string, unknown> {
  const out: Record<string, unknown> = {};
  const open = content.indexOf('(');
  const close = content.lastIndexOf(')');
  const inner = open >= 0 && close > open ? content.slice(open + 1, close) : content;
  if (!inner.trim()) return out;
  try {
    const parsed = JSON.parse(inner);
    if (parsed && typeof parsed === 'object' && !Array.isArray(parsed)) {
      return parsed as Record<string, unknown>;
    }
  } catch { /* clamped JSON — fall through to the tolerant scan */ }
  const field = /"([A-Za-z_][\w]*)"\s*:\s*("(?:[^"\\]|\\.)*"|-?\d+(?:\.\d+)?|true|false)/g;
  let m: RegExpExecArray | null;
  while ((m = field.exec(inner)) !== null) {
    const raw = m[2];
    if (raw.startsWith('"')) {
      try { out[m[1]] = JSON.parse(raw); } catch { out[m[1]] = raw.slice(1, -1); }
    } else if (raw === 'true' || raw === 'false') {
      out[m[1]] = raw === 'true';
    } else {
      out[m[1]] = Number(raw);
    }
  }
  return out;
}

/**
 * Compact fallback for tools with no dedicated rule: ``k=v · k=v``.
 * Deliberately strips braces and quotes so no step ever shows a JSON blob.
 */
function generic(args: Record<string, unknown>): string {
  const parts = Object.entries(args)
    .filter(([, v]) => v !== undefined && v !== null && v !== '')
    .slice(0, 3)
    .map(([k, v]) => `${k}=${flat(v, 32)}`);
  return parts.join(' · ');
}

/**
 * The readable argument summary for one tool call.
 *
 * @param tool    raw tool identifier (falls back to generic for MCP/unknown)
 * @param args    decoded arguments when available (bus metadata / parsed call)
 * @param content the ``Calling name({...})`` body, used to recover args when
 *                `args` is empty and as a last-resort display source
 */
export function describeToolArgs(
  tool: string,
  args: Record<string, unknown>,
  content: string,
): string {
  const a = Object.keys(args || {}).length ? args : scanFields(content);
  // A call whose every argument is blank (`{}`, `{"args":""}`) is a failed,
  // empty model call. There is nothing to describe — return nothing so the
  // row can show the failure reason instead of the raw JSON.
  if (Object.values(a).every(
    (v) => v === undefined || v === null || v === '')) return '';
  const first = (...keys: string[]) => pick(a, keys);

  let summary = '';
  switch (tool) {
    // "which file"
    case 'file_read':
    case 'file_write':
    case 'doc_read':
    case 'xlsx_read':
    case 'output_ref_get':
      summary = first('path', 'file_path', 'file', 'target');
      break;
    case 'file_edit_replace':
    case 'multi_edit':
      summary = first('path', 'file_path', 'file');
      break;

    // "what pattern"
    case 'find': {
      const pattern = first('pattern');
      const cap = a.max_results;
      summary = pattern + (cap ? ` · ≤${flat(cap, 8)}` : '');
      break;
    }
    case 'grep':
    case 'code_search':
    case 'doc_search':
    case 'history_search':
      summary = first('pattern', 'query', 'q');
      break;

    // "what command / code"
    case 'terminal': {
      const rawCmd = String(a.args ?? a.command ?? a.cmd ?? '').trim();
      const inlineScript = rawCmd.match(/^(python3?|node|ruby|perl|pwsh|powershell)\s+(?:-[ec]|-Command)\s+/i);
      if (inlineScript && (rawCmd.includes('\n') || rawCmd.length > 60)) {
        summary = `${inlineScript[1]} inline script`;
      } else {
        summary = first('args', 'command', 'cmd');
      }
      break;
    }
    case 'python_run':
      // The timeline carries 概括说明, never the script body: the label
      // "运行 Python" already says what happened, and a script is code —
      // code does not belong on the action stream. Returning early (not '')
      // also skips the "recover from content" fallback below, which would
      // otherwise print the raw clamped `{"code": ...}` JSON.
      return '';
    case 'git':
      summary = [first('subcommand', 'cmd'), first('args')].filter(Boolean).join(' ');
      break;

    // "what target"
    case 'webfetch':
    case 'browser':
      summary = first('url', 'uri', 'href', 'target');
      break;
    case 'websearch':
      summary = first('query', 'q');
      break;

    default:
      summary = generic(a);
  }
  if (summary) return summary;

  // Nothing decoded. An empty call (`terminal({})` / all fields blank) is a
  // FAILED call with no usable argument — show nothing here so the row can
  // display the failure reason instead. Rendering a bare `{}` was the "乱"
  // the user reported: it says nothing about what happened.
  const open = content.indexOf('(');
  const close = content.lastIndexOf(')');
  const body = open >= 0 && close > open ? content.slice(open + 1, close) : content;
  const cleaned = flat(body);
  if (!cleaned || cleaned === '{}' || cleaned === '[]' || cleaned === 'null') return '';
  return cleaned;
}

/**
 * The readable reason for a failed tool call, taken from the result body.
 *
 * The backend returns e.g. ``terminal: terminal requires a non-empty
 * 'command' argument. Re-issue the call as {"command": "..."}``. The first
 * sentence is the reason; the "Re-issue..." clause is model guidance and
 * only adds noise (another JSON blob) to the row.
 */
export function summarizeFailure(result: string, max = 72): string {
  const s = (result || '').replace(/\s+/g, ' ').trim();
  if (!s) return '';
  const body = s.replace(/^[\w_.-]+:\s*/, '');
  const first = body.split(/(?<=[.!?。！？])\s+/)[0] || body;
  const reason = first
    .replace(/\s+Re-issue the call.*$/i, '')
    .replace(/[.!?。！？]+$/, '')
    .trim();
  return reason.length > max ? `${reason.slice(0, max)}…` : reason;
}

/**
 * A short headline for a thinking step. The model's reasoning tail is prose
 * that runs to hundreds of characters, often code-switched and cut mid-word;
 * showing 140 of those chars on one row is the "乱" in the process panel.
 * Keep the first clause only — enough to say what it is considering — and let
 * the expandable body carry the full text for anyone who wants it.
 */
export function summarizeThinking(text: string, max = 64): string {
  const s = (text || '').replace(/\s+/g, ' ').trim();
  if (!s) return '';
  // First sentence / clause: stop at sentence punctuation or a dash separator.
  // A period followed by a space is a sentence boundary (not a decimal point).
  const clause = s.split(/\.\s+|[。！？!?；;]|\s+[-—–]\s+/)[0].trim();
  const head = clause.replace(/[….\s]+$/, '') || s.replace(/[….\s]+$/, '');
  return head.length > max ? `${head.slice(0, max)}…` : head;
}
