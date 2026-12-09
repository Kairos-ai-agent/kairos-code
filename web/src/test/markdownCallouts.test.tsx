import React from 'react';
import { describe, expect, it } from 'vitest';
import { render, screen } from '@testing-library/react';
import { renderMarkdown, type MarkdownStyle } from '../utils/markdown';
import { describeToolArgs } from '../lib/toolArgSummary';

const STYLE: MarkdownStyle = {
  text: '#111',
  muted: '#666',
  codeBackground: '#f5f5f5',
  codeColor: '#222',
  border: '#ddd',
  link: '#1677ff',
  mono: 'monospace',
};

describe('Antigravity markdown callouts and safe rendering', () => {
  it('renders [!NOTE] and [!WARNING] quote blocks as semantic callout cards', () => {
    const md = [
      '> [!NOTE]',
      '> 这是第一行说明',
      '',
      '> [!WARNING] 请注意备份配置',
    ].join('\n');
    const { container } = render(<div>{renderMarkdown(md, STYLE)}</div>);
    expect(container.querySelector('[data-callout="note"]')).toBeTruthy();
    expect(container.querySelector('[data-callout="warning"]')).toBeTruthy();
    expect(screen.getByText('NOTE')).toBeTruthy();
    expect(screen.getByText('WARNING')).toBeTruthy();
    expect(screen.getByText(/这是第一行说明/)).toBeTruthy();
    expect(screen.getByText(/请注意备份配置/)).toBeTruthy();
  });

  it('summarizes long inline terminal scripts without leaking code into the timeline', () => {
    const longPy = 'python -c "import os, sys\nprint(os.getcwd())\nprint(sys.version)"';
    expect(describeToolArgs('terminal', { command: longPy }, '')).toBe('python inline script');
    expect(describeToolArgs('terminal', { command: 'pytest -q' }, '')).toBe('pytest -q');
  });
});
