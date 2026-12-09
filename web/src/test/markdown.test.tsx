/**
 * The Markdown renderer is small but it is the thing standing between a reply
 * and the user's eyes, so its grammar is pinned here: the subset it supports
 * works, and anything outside the subset stays visible as text instead of
 * disappearing or becoming markup.
 */
import { describe, expect, it } from 'vitest';
import { render } from '@testing-library/react';
import { parseBlocks, renderInline, renderMarkdown, MONO_STACK } from '../utils/markdown';

const S = {
  text: '#111', muted: '#666', codeBackground: '#f5f5f5', codeColor: '#111',
  border: '#ddd', link: '#06f', mono: MONO_STACK,
};

const html = (node: React.ReactNode): string => {
  const { container } = render(<div>{node}</div>);
  return container.innerHTML;
};

describe('parseBlocks', () => {
  it('separates fenced code from prose and keeps its language', () => {
    const blocks = parseBlocks('before\n\n```python\nx = 1\n```\nafter');
    expect(blocks.map((b) => b.kind)).toEqual(['p', 'code', 'p']);
    expect(blocks[1].meta).toBe('python');
    expect(blocks[1].lines).toEqual(['x = 1']);
  });

  it('treats an unterminated fence as code rather than swallowing nothing', () => {
    const blocks = parseBlocks('```\nstill code');
    expect(blocks).toHaveLength(1);
    expect(blocks[0].kind).toBe('code');
    expect(blocks[0].lines).toEqual(['still code']);
  });

  it('reads headings, lists, quotes and rules', () => {
    const blocks = parseBlocks('# H1\n\n- a\n- b\n\n> quoted\n\n---');
    expect(blocks.map((b) => b.kind)).toEqual(
      ['heading', 'list', 'quote', 'hr']);
    expect(blocks[0].meta).toBe(1);
    expect(blocks[1].meta).toBe('ul');
    expect(blocks[1].lines).toEqual(['a', 'b']);
  });

  it('distinguishes ordered from unordered lists', () => {
    const blocks = parseBlocks('1. one\n2. two');
    expect(blocks[0].meta).toBe('ol');
    expect(blocks[0].lines).toEqual(['one', 'two']);
    expect(blocks[0].numbers).toEqual([1, 2]);
  });

  it('keeps one list across blank lines instead of splitting it', () => {
    const blocks = parseBlocks('1. one\n\n2. two\n\n3. three');
    expect(blocks.map((b) => b.kind)).toEqual(['list']);
    expect(blocks[0].lines).toEqual(['one', 'two', 'three']);
    expect(blocks[0].numbers).toEqual([1, 2, 3]);
  });

  it('does not absorb prose that follows a blank line', () => {
    const blocks = parseBlocks('1. one\n\nafter');
    expect(blocks.map((b) => b.kind)).toEqual(['list', 'p']);
  });

  it('starts a new list when the numbering resets to 1', () => {
    const blocks = parseBlocks('1. a\n2. b\n\n1. c\n2. d');
    expect(blocks.map((b) => b.kind)).toEqual(['list', 'list']);
    expect(blocks[1].numbers).toEqual([1, 2]);
  });
});

describe('renderInline', () => {
  it('renders code, bold, italic and links', () => {
    const out = html(renderInline('a `c` **b** *i* [t](https://e.com)', S));
    expect(out).toContain('<code');
    expect(out).toContain('<strong>b</strong>');
    expect(out).toContain('<em>i</em>');
    expect(out).toContain('href="https://e.com"');
    expect(out).toContain('rel="noreferrer noopener"');
  });

  it('keeps markdown inside a code span literal', () => {
    const out = html(renderInline('use `**not bold**` here', S));
    expect(out).toContain('<code');
    expect(out).toContain('**not bold**');
    expect(out).not.toContain('<strong>');
  });

  it('never produces a javascript: link', () => {
    const out = html(renderInline('[x](javascript:alert(1))', S));
    expect(out).not.toContain('javascript:');
    expect(out).toContain('x');
  });
});

describe('renderMarkdown', () => {
  it('escapes HTML in a reply instead of executing it', () => {
    // The renderer builds React elements, so a script tag in a reply is text.
    const out = html(renderMarkdown('hello <script>alert(1)</script>', S));
    expect(out).not.toContain('<script>');
    expect(out).toContain('&lt;script&gt;');
  });

  it('renders a fenced block as <pre><code> with the language label', () => {
    const out = html(renderMarkdown('```ts\nconst x = 1\n```', S));
    expect(out).toContain('<pre');
    expect(out).toContain('<code');
    expect(out).toContain('const x = 1');
    expect(out).toContain('ts');
  });

  it('renders a list with one <li> per line', () => {
    const out = html(renderMarkdown('- one\n- two\n- three', S));
    expect((out.match(/<li/g) || []).length).toBe(3);
  });

  it('numbers a loose ordered list 1, 2, 3 rather than 1, 1, 1', () => {
    // The reported bug: a summary with blank lines between items was
    // rendered as three <ol>s, each restarting at 1.
    const out = html(renderMarkdown('1. one\n\n2. two\n\n3. three', S));
    expect((out.match(/<ol/g) || []).length).toBe(1);
    expect((out.match(/<li/g) || []).length).toBe(3);
    expect(out).toContain('start="1"');
    expect(out).toContain('value="2"');
    expect(out).toContain('value="3"');
  });

  it('honours a list that starts at a number other than 1', () => {
    const out = html(renderMarkdown('3. c\n4. d', S));
    expect(out).toContain('start="3"');
    expect(out).toContain('value="4"');
  });

  it('keeps an indented continuation from resetting the next number', () => {
    const out = html(renderMarkdown('1. one\n   detail\n2. two', S));
    expect(out).toContain('start="1"');
    expect(out).toContain('value="2"');
    expect(out).toContain('detail');
  });

  it('keeps blank lines inside a paragraph as line breaks, not lost text', () => {
    const out = html(renderMarkdown('first\nsecond', S));
    expect(out).toContain('first');
    expect(out).toContain('<br>');
    expect(out).toContain('second');
  });
});

describe('tables', () => {
  // The complaint this fixes: a reply that carried a Markdown table came
  // out as raw pipe characters — the renderer had no table block, so the
  // separator row and every cell were shown literally, and the reply looked
  // like a document dump.
  it('recognises a header row followed by a divider', () => {
    const blocks = parseBlocks('| a | b |\n|---|---|\n| 1 | 2 |');
    expect(blocks[0].kind).toBe('table');
    expect(blocks[0].cells).toEqual([['a', 'b'], ['1', '2']]);
    expect(blocks[0].hasHeader).toBe(true);
  });

  it('renders a real <table> instead of raw pipes', () => {
    const out = html(renderMarkdown('| 客户 | 金额 |\n|---|---|\n| 甲方 | 120 |', S));
    expect(out).toContain('<table');
    expect(out).toContain('<th');
    expect(out).toContain('客户');
    expect(out).toContain('120');
    // The raw separator row must not survive as visible text.
    expect(out).not.toContain('|---|');
  });

  it('keeps a single line of pipes as a paragraph', () => {
    // No divider row -> not a table. It stays literal text, as before.
    const blocks = parseBlocks('a | b');
    expect(blocks[0].kind).toBe('p');
  });

  it('does not treat a pipe inside a code fence as a table', () => {
    const blocks = parseBlocks('```\n| a | b |\n|---|---|\n```');
    expect(blocks.map((b) => b.kind)).toEqual(['code']);
  });

  it('handles a table without the outer pipes', () => {
    const blocks = parseBlocks('a | b\n---|---\n1 | 2');
    expect(blocks[0].kind).toBe('table');
    expect(blocks[0].cells).toEqual([['a', 'b'], ['1', '2']]);
  });
});
