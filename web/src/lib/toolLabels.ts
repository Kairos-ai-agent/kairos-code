import type { TFunc } from '../i18n';

/**
 * Built-in tool identifiers → i18n keys carrying a natural-language action
 * ("读取文件" / "Read file"). The proposal this answers: `file_read`,
 * `webfetch`, `terminal` are implementation details — the process list should
 * speak task language, with the raw identifier one click away (the step's
 * expandable body keeps it).
 *
 * Anything not in this map — MCP tools (`mcp__*`), future built-ins, the
 * one-letter helpers the tests use — falls back to the raw name, which stays
 * honest: a label we cannot translate must not be invented.
 *
 * Key slugs are camelCase: the i18n key-set gate rejects underscores in key
 * segments (area.component.slug, `/^[a-z][a-zA-Z0-9]*(\.[a-z][a-zA-Z0-9]*)+$/`).
 */
export const TOOL_LABEL_KEYS: Record<string, string> = {
  file_read: 'chat.process.tool.fileRead',
  file_write: 'chat.process.tool.fileWrite',
  file_edit_replace: 'chat.process.tool.fileEditReplace',
  multi_edit: 'chat.process.tool.multiEdit',
  grep: 'chat.process.tool.grep',
  find: 'chat.process.tool.find',
  code_search: 'chat.process.tool.codeSearch',
  terminal: 'chat.process.tool.terminal',
  python_run: 'chat.process.tool.pythonRun',
  webfetch: 'chat.process.tool.webfetch',
  websearch: 'chat.process.tool.websearch',
  browser: 'chat.process.tool.browser',
  git: 'chat.process.tool.git',
  doc_read: 'chat.process.tool.docRead',
  doc_search: 'chat.process.tool.docSearch',
  make_document: 'chat.process.tool.makeDocument',
  xlsx_read: 'chat.process.tool.xlsxRead',
  data_analyze: 'chat.process.tool.dataAnalyze',
  checkpoint: 'chat.process.tool.checkpoint',
  history_search: 'chat.process.tool.historySearch',
  write_todos: 'chat.process.tool.writeTodos',
  computer_use: 'chat.process.tool.computerUse',
  output_ref_get: 'chat.process.tool.outputRefGet',
  spawn_subagent: 'chat.process.tool.spawnSubagent',
  subagent_status: 'chat.process.tool.subagentStatus',
  subagent_result: 'chat.process.tool.subagentResult',
};

/** Natural-language label for a tool identifier; raw name when unmapped. */
export function toolLabel(tool: string, t: TFunc): string {
  const key = TOOL_LABEL_KEYS[tool];
  return key ? t(key) : tool;
}
