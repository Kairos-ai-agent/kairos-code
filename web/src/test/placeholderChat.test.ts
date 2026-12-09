/** Criteria for the throwaway "New chat" placeholder (utils/placeholderChat).
 *
 * The cleanup triggered by a folder pick is only ever allowed on a project
 * that is *all three* of: in the `.kairos_chats` scratch area, still called
 * "未命名", and empty. Each of those is asserted separately here so a future
 * loosening of one axis fails loudly instead of silently archiving a real
 * conversation.
 */
import { describe, it, expect } from 'vitest';
import { isPlaceholderChat, isScratchDir } from '../utils/placeholderChat';

const UNTITLED = '未命名';
const scratch = './workspace/.kairos_chats/chat_1732838400000';

describe('isScratchDir', () => {
  it('recognises the scratch area with either separator', () => {
    expect(isScratchDir(scratch)).toBe(true);
    expect(isScratchDir('C:\\app\\workspace\\.kairos_chats\\chat_1')).toBe(true);
    expect(isScratchDir('./workspace/.kairos_chats')).toBe(true);
  });

  it('does not match an ordinary project folder', () => {
    expect(isScratchDir('D:\\projects\\my-app')).toBe(false);
    expect(isScratchDir('./workspace/some-project')).toBe(false);
    expect(isScratchDir('')).toBe(false);
    expect(isScratchDir(undefined)).toBe(false);
  });
});

describe('isPlaceholderChat', () => {
  it('accepts an empty untitled chat from the scratch area', () => {
    expect(isPlaceholderChat({ name: UNTITLED, work_dir: scratch }, [], UNTITLED))
      .toBe(true);
    // No cached thread at all is still "empty".
    expect(isPlaceholderChat({ name: UNTITLED, work_dir: scratch }, undefined, UNTITLED))
      .toBe(true);
  });

  it('rejects a chat that has any message', () => {
    expect(isPlaceholderChat({ name: UNTITLED, work_dir: scratch },
                             [{ id: 'm1' }], UNTITLED)).toBe(false);
  });

  it('rejects a renamed chat', () => {
    expect(isPlaceholderChat({ name: 'my notes', work_dir: scratch }, [], UNTITLED))
      .toBe(false);
  });

  it('rejects an untitled chat that lives in a real folder', () => {
    expect(isPlaceholderChat({ name: UNTITLED, work_dir: 'D:\\projects\\app' },
                             [], UNTITLED)).toBe(false);
  });

  it('rejects null', () => {
    expect(isPlaceholderChat(null, [], UNTITLED)).toBe(false);
    expect(isPlaceholderChat(undefined, [], UNTITLED)).toBe(false);
  });
});
