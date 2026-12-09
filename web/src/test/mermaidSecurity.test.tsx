/**
 * Security tests for MermaidRenderer (review batch ③).
 *
 * Mermaid now ships as an npm dependency and is loaded with a dynamic
 * `import('mermaid')`, so the test seam is `vi.mock('mermaid', …)` instead of
 * pre-seeding a `window.mermaid` CDN global. The module-scoped promise cache
 * means every test in this file resolves to the same mocked instance, so each
 * test only swaps what render() resolves to.
 */
import React from 'react';
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, waitFor } from '@testing-library/react';
import MermaidRenderer, { isSvgSafe } from '../components/MermaidRenderer';

const SAFE_SVG =
  '<svg xmlns="http://www.w3.org/2000/svg" id="diagram">' +
  '<style>.nodeLabel{color:#d9d9d9}</style>' +
  '<g><rect width="10" height="10"/><text>hello</text></g></svg>';

const MALICIOUS_SVG =
  '<svg xmlns="http://www.w3.org/2000/svg" id="diagram">' +
  '<script>alert(1)</script>' +
  '<g onclick="alert(2)"><a xlink:href="javascript:alert(3)">x</a></g></svg>';

const { mockRender, mockInitialize } = vi.hoisted(() => ({
  mockRender: vi.fn(),
  mockInitialize: vi.fn(),
}));

vi.mock('mermaid', () => ({
  default: { initialize: mockInitialize, render: mockRender },
}));

describe('isSvgSafe', () => {
  it('accepts an ordinary mermaid SVG', () => {
    expect(isSvgSafe(SAFE_SVG)).toBe(true);
    expect(isSvgSafe('<svg><text x="1" y="2">A --> B</text></svg>')).toBe(true);
  });

  it('rejects <script> tags case-insensitively', () => {
    expect(isSvgSafe('<svg><SCRIPT>alert(1)</SCRIPT></svg>')).toBe(false);
    expect(isSvgSafe('<svg><script src="x"/></svg>')).toBe(false);
  });

  it('rejects inline event handlers (on\\w+=)', () => {
    expect(isSvgSafe('<svg onload="alert(1)"></svg>')).toBe(false);
    expect(isSvgSafe('<svg><g ONCLICK="x"/></svg>')).toBe(false);
    expect(isSvgSafe('<svg><text onerror="x">a</text></svg>')).toBe(false);
  });

  it('rejects javascript: URLs', () => {
    expect(isSvgSafe('<svg><a xlink:href="JavaScript:alert(1)">x</a></svg>')).toBe(false);
  });

  it('rejects other HTML-injection carriers', () => {
    expect(isSvgSafe('<svg><iframe src="x"/></svg>')).toBe(false);
    expect(isSvgSafe('<svg><object data="x"/></svg>')).toBe(false);
    expect(isSvgSafe('<svg><embed src="x"/></svg>')).toBe(false);
    expect(isSvgSafe('<svg><iframe srcdoc="x"/></svg>')).toBe(false);
    expect(isSvgSafe('<svg><image href="data:text/html,x"/></svg>')).toBe(false);
  });

  it('rejects non-string and empty payloads', () => {
    expect(isSvgSafe(undefined)).toBe(false);
    expect(isSvgSafe(null)).toBe(false);
    expect(isSvgSafe(42)).toBe(false);
    expect(isSvgSafe('')).toBe(false);
  });
});

describe('MermaidRenderer', () => {
  beforeEach(() => {
    mockRender.mockReset();
  });

  it('initializes mermaid with securityLevel strict and htmlLabels disabled', async () => {
    mockRender.mockResolvedValue({ svg: SAFE_SVG });
    render(<MermaidRenderer source="graph TD; A-->B" id="init" />);
    await waitFor(() => expect(mockInitialize).toHaveBeenCalled());
    const cfg = mockInitialize.mock.calls[0][0];
    expect(cfg.securityLevel).toBe('strict');
    expect(cfg.flowchart.htmlLabels).toBe(false);
  });

  it('injects a safe SVG', async () => {
    mockRender.mockResolvedValue({ svg: SAFE_SVG });
    const { container } = render(<MermaidRenderer source="safe diagram" id="safe" />);
    await waitFor(() => expect(container.querySelector('svg')).not.toBeNull());
    expect(container.innerHTML).toContain('hello');
  });

  it('refuses to inject a malicious SVG and shows a safety notice', async () => {
    mockRender.mockResolvedValue({ svg: MALICIOUS_SVG });
    const { container } = render(<MermaidRenderer source="evil diagram" id="evil" />);
    await waitFor(() =>
      expect(screen.getByText(/Blocked unsafe SVG/i)).toBeInTheDocument(),
    );
    // Nothing from the hostile string made it into the DOM.
    expect(container.querySelector('script')).toBeNull();
    expect(container.querySelector('[onclick]')).toBeNull();
    expect(container.innerHTML).not.toContain('<svg');
    // The raw source is still shown, but as escaped text in <pre>.
    expect(container.querySelector('pre')?.textContent).toBe('evil diagram');
  });
});