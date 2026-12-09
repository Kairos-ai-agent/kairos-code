/**
 * The process panel must describe a tool call in task language, not dump its
 * arguments as JSON. These are the cases from the "一大堆符号" screenshot:
 * terminal/git/find/file_read/python_run, plus clamped JSON, long values and
 * unknown/MCP tools.
 */
import { describe, it, expect } from 'vitest';
import {
  describeToolArgs, summarizeFailure, summarizeThinking,
} from '../lib/toolArgSummary';

describe('describeToolArgs — readable argument one-liners', () => {
  it('shows the path, not the JSON wrapper', () => {
    expect(describeToolArgs('file_read', { path: 'README.md' }, 'Calling file_read(...)'))
      .toBe('README.md');
    expect(describeToolArgs('file_write', { path: 'kairos/tools/git_tool.py' }, ''))
      .toBe('kairos/tools/git_tool.py');
  });

  it('shows the git subcommand and its flags', () => {
    expect(describeToolArgs('git', { subcommand: 'status' }, ''))
      .toBe('status');
    expect(describeToolArgs('git', { subcommand: 'log', args: '--oneline -10' }, ''))
      .toBe('log --oneline -10');
  });

  it('shows the find pattern and its cap', () => {
    expect(describeToolArgs('find', { pattern: '**/*', max_results: 100 }, ''))
      .toBe('**/* · ≤100');
  });

  it('shows the terminal command verbatim', () => {
    expect(describeToolArgs('terminal', { args: 'ls -la && echo "a,b"' }, ''))
      .toBe('ls -la && echo "a,b"');
  });

  it('keeps a script body OFF the timeline for python_run', () => {
    // 概括说明, not code: the label "Run Python" already says what happened,
    // so the argument line must stay empty — even the clamped-JSON recovery
    // must not print the script (or a raw `{"code": ...}` blob) on the row.
    const code = 'import subprocess\\nr = subprocess.run("ls -la")\\nprint(r)';
    expect(describeToolArgs('python_run', { code }, '')).toBe('');
    expect(describeToolArgs('python_run', {}, 'Calling python_run({"code":"x"})'))
      .toBe('');
  });

  it('recovers fields from clamped "Calling name({...})" content', () => {
    // Server clamps the JSON to 200 chars — JSON.parse fails, scan must work.
    const content = 'Calling file_write({"path": "docs/report.md", "content": "' + 'x'.repeat(300);
    expect(describeToolArgs('file_write', {}, content)).toBe('docs/report.md');
  });

  it('truncates long values instead of flooding the row', () => {
    const out = describeToolArgs('terminal', { args: 'x'.repeat(200) }, '');
    expect(out).toHaveLength(65); // 64 chars + ellipsis
    expect(out.endsWith('…')).toBe(true);
  });

  it('falls back to key=value for MCP / unknown tools, never raw JSON', () => {
    const out = describeToolArgs('mcp__maps__geocode', { location: 'Shenzhen', lang: 'zh' }, '');
    expect(out).toBe('location=Shenzhen · lang=zh');
    expect(out.startsWith('{')).toBe(false);
  });

  it('never emits braces or quotes when nothing can be decoded', () => {
    const out = describeToolArgs('weird_tool', {}, 'Calling weird_tool(garbage');
    expect(out).not.toContain('{');
    expect(out).not.toContain('}');
  });

  it('emits nothing at all for an empty model call, never a bare {}', () => {
    expect(describeToolArgs('terminal', {}, 'Calling terminal({})')).toBe('');
    expect(describeToolArgs('terminal', {}, 'Calling terminal({"args":""})')).toBe('');
  });
});

describe('summarizeFailure — the useful line on a failed step', () => {
  it('extracts the reason and drops the model-facing "Re-issue" JSON guidance', () => {
    const result = 'terminal: terminal requires a non-empty \'command\' argument. '
      + 'Re-issue the call as {"command": "..."}.';
    const out = summarizeFailure(result);
    expect(out).toBe("terminal requires a non-empty 'command' argument");
    expect(out).not.toContain('{');
    expect(out).not.toContain('Re-issue');
  });

  it('handles an empty result', () => {
    expect(summarizeFailure('')).toBe('');
  });
});

describe('summarizeThinking — short, readable thought headline', () => {
  it('keeps only the first clause instead of a long cut-mid-word tail', () => {
    const thought = 'Web UI (:7860) + ComfyUI 引擎 (:8188) 的架构 - e2e 测试 PASS，'
      + '27 分钟含音频生成 - git 已 init，4 笔提交 - 上一轮任务';
    const out = summarizeThinking(thought);
    expect(out).toBe('Web UI (:7860) + ComfyUI 引擎 (:8188) 的架构');
    expect(out.length).toBeLessThanOrEqual(64);
  });

  it('stops at sentence punctuation for a single-sentence thought', () => {
    expect(summarizeThinking('Let me check the login timeout first. Then I will run tests.'))
      .toBe('Let me check the login timeout first');
  });
});
