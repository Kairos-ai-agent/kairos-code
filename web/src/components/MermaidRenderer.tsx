import React, { useEffect, useRef, useState } from 'react';
import type { Mermaid as MermaidInstance } from 'mermaid';
import { tGlobal, useT } from '../i18n';

// Mermaid ships as an npm dependency (pinned to 10.9.1 in package.json) and
// is loaded with a dynamic import() instead of the old runtime <script> tag
// that pulled mermaid.min.js from cdn.jsdelivr.net. Why the change:
//   * the packaged EXE is a local static server — offline, behind a firewall,
//     or on a network where the CDN is blocked, every plan diagram silently
//     failed to render;
//   * the injected tag forced `https://cdn.jsdelivr.net` into the CSP
//     script-src (no SRI possible), i.e. a remote-code-execution surface for
//     a page that otherwise only talks to 127.0.0.1;
//   * a CDN fetch is a supply-chain dependency a local coding tool has no
//     reason to carry.
// The import stays dynamic (not a top-level static import) so Vite emits
// mermaid as its own async chunk: pages that never render a diagram do not
// download the ~600 KB on first paint — the property the old CDN loader was
// protecting, now without leaving the machine.

/**
 * Shared config. `source` is model-generated `planViz.mermaid` from the Loop
 * page, so the diagram text is untrusted:
 *   - 'strict' escapes diagram text and disables HTML labels. 'loose' allowed
 *     raw HTML in labels and handed the result to dangerouslySetInnerHTML
 *     below — an XSS sink.
 *   - 'strict' internally forces htmlLabels off; leaving it `true` is
 *     silently overridden at runtime (and logs a warning), so keep it false.
 * Keeping this in one constant means it is applied on every path that yields
 * a mermaid instance, including the bundled chunk.
 */
const MERMAID_CONFIG = {
  startOnLoad: false,
  theme: 'dark',
  securityLevel: 'strict',
  flowchart: { curve: 'basis', htmlLabels: false },
  themeVariables: {
    primaryColor: '#1a1a1a',
    primaryTextColor: '#d9d9d9',
    primaryBorderColor: '#69c0ff',
    lineColor: '#69c0ff',
    fontFamily: 'inherit',
  },
};

let mermaidPromise: Promise<MermaidInstance> | null = null;

/**
 * Loads the bundled mermaid chunk once, initialised with MERMAID_CONFIG.
 * A failed load (corrupted install) rejects; the component turns that into a
 * visible error rather than a blank diagram area.
 */
function getMermaid(): Promise<MermaidInstance> {
  if (!mermaidPromise) {
    mermaidPromise = import('mermaid').then((mod) => {
      mod.default.initialize(MERMAID_CONFIG);
      return mod.default;
    });
  }
  return mermaidPromise;
}

/**
 * Second layer of defence on the SVG string mermaid hands back.
 * `securityLevel: 'strict'` already sanitises diagram text, but the result
 * is still injected with `dangerouslySetInnerHTML` below, so refuse to
 * inject anything that could execute script once the browser parses it as
 * HTML.
 *
 * No third-party sanitiser (DOMPurify) is added: this is a small denylist
 * of constructs mermaid never emits in strict mode. It is a denylist, not a
 * full HTML allowlist — see the batch ③ report for residual limitations.
 */
export function isSvgSafe(svg: unknown): boolean {
  if (typeof svg !== 'string' || svg.length === 0) return false;
  const lower = svg.toLowerCase();
  const forbidden: RegExp[] = [
    /<script\b/,
    /<\/script\s*>/,
    /\son[a-z]+\s*=/,          // on\w+= — inline event handlers (onclick=, onload=…)
    /javascript\s*:/,
    /<iframe\b/,
    /<object\b/,
    /<embed\b/,
    /\bsrcdoc\s*=/,
    /data\s*:\s*text\/html/,
  ];
  return !forbidden.some((re) => re.test(lower));
}

/** Reuses the existing renderError i18n key — no catalog change needed. */
const UNSAFE_SVG_MESSAGE =
  'Blocked unsafe SVG (script / event handler / javascript: detected)';

interface Props {
  source: string;
  id?: string;
}

const MermaidRenderer: React.FC<Props> = ({ source, id }) => {
  const t = useT();
  const ref = useRef<HTMLDivElement>(null);
  const [svg, setSvg] = useState<string>('');
  const [error, setError] = useState<string>('');

  useEffect(() => {
    let cancelled = false;
    const render = async () => {
      if (!source || !ref.current) return;
      try {
        const mermaid = await getMermaid();
        const renderId = id || `mermaid-${Date.now()}`;
        const result = await mermaid.render(renderId, source);
        if (!cancelled) {
          if (!isSvgSafe(result?.svg)) {
            // Do NOT inject. The existing error branch shows a visible
            // safety notice (plus the raw source as escaped text).
            setError(UNSAFE_SVG_MESSAGE);
            setSvg('');
          } else {
            setSvg(result.svg);
            setError('');
          }
        }
      } catch (e: any) {
        if (!cancelled) {
          setError(e?.message || tGlobal('mermaid.renderer.renderFailed'));
          setSvg('');
        }
      }
    };
    render();
    return () => { cancelled = true; };
  }, [source, id]);

  if (error) {
    return (
      <div style={{ color: '#ff4d4f', fontSize: 12, padding: 8 }}>
        {t('mermaid.renderer.renderError', { error })}
        <pre style={{ color: '#888', marginTop: 4 }}>{source}</pre>
      </div>
    );
  }

  return (
    <div
      ref={ref}
      style={{ overflow: 'auto', maxWidth: '100%' }}
      dangerouslySetInnerHTML={{ __html: svg }}
    />
  );
};

export default MermaidRenderer;