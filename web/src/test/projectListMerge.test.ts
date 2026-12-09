/**
 * The membership rule for the sidebar's project list.
 *
 * A project can exist without this browser ever hearing about it: a WeChat /
 * IM conversation creates one server-side the moment someone messages the bot
 * (`微信 · <id>@im.b`). So the backend decides what exists, and localStorage
 * only supplies the UI state (the name the user typed) of the projects it
 * still returns.
 *
 * These are the unit-level twins of `projectListLiveSync.test.tsx`, which
 * pins the same behaviour where the user sees it (the sidebar rows).
 */
import { describe, it, expect } from 'vitest';
import {
  isImSourcedMessage,
  mergeProjectLists,
  shouldRefreshProjectList,
} from '../utils/projectList';
import type { Project } from '../types';

function p(id: string, name: string, createdAt = 1): Project {
  return {
    id, name, description: name, workspace: `/w/${id}`,
    work_dir: `/w/${id}`, status: 'active',
    task_count: 0, agent_count: 0, created_at: createdAt,
  };
}

const LOCAL = p('p-local', 'local-project', 1);
const WEIXIN = p('wx-1', '微信 · 2d3cafef9b77@im.b', 99);

describe('mergeProjectLists — backend is the authority on membership', () => {
  it('adds a backend-only project the browser has never seen', () => {
    // The reported bug: local has one project, the backend has two, and the
    // second one came from a WeChat conversation.
    const merged = mergeProjectLists([WEIXIN, LOCAL], [LOCAL]);
    expect(merged.map((x) => x.id)).toEqual([LOCAL.id, WEIXIN.id]);
  });

  it('drops a local entry the backend no longer returns (deleted/archived)', () => {
    const ghost = p('p-ghost', 'deleted-upstream', 0.5);
    const merged = mergeProjectLists([LOCAL], [LOCAL, ghost]);
    expect(merged.map((x) => x.id)).toEqual([LOCAL.id]);
  });

  it('keeps the local name (and local order) over the backend’s stale one', () => {
    // The rename PATCH is optimistic, so a read can land while it is in
    // flight and see the old name. The user's typing must win.
    const renamed = { ...LOCAL, name: '我的改名' };
    const merged = mergeProjectLists([{ ...LOCAL, name: 'local-project' }], [renamed]);
    expect(merged).toHaveLength(1);
    expect(merged[0].name).toBe('我的改名');
  });

  it('keeps the local order for projects both sides know', () => {
    const a = p('a', 'A', 1);
    const b = p('b', 'B', 2);
    const merged = mergeProjectLists([b, a], [a, b]);
    expect(merged.map((x) => x.id)).toEqual(['a', 'b']);
  });

  it('survives missing / malformed lists without inventing projects', () => {
    expect(mergeProjectLists(undefined, undefined)).toEqual([]);
    expect(mergeProjectLists(null, [LOCAL])).toEqual([]);       // backend says: nothing exists
    expect(mergeProjectLists([WEIXIN], null).map((x) => x.id)).toEqual([WEIXIN.id]);
    // Entries without an id cannot be addressed as rows in the sidebar.
    expect(mergeProjectLists([{ name: 'nameless' } as Project], []).length).toBe(0);
  });
});

describe('isImSourcedMessage', () => {
  it('recognises the three IM channel sources', () => {
    ['weixin', 'wecom', 'im', 'Weixin'].forEach((source) => {
      expect(isImSourcedMessage({ metadata: { source } })).toBe(true);
    });
  });

  it('ignores everything else', () => {
    expect(isImSourcedMessage({ metadata: {} })).toBe(false);
    expect(isImSourcedMessage({ metadata: { source: 'slash_command:review' } })).toBe(false);
    expect(isImSourcedMessage({ metadata: { source: 42 } })).toBe(false);
    expect(isImSourcedMessage(null)).toBe(false);
    expect(isImSourcedMessage(undefined)).toBe(false);
  });
});

describe('shouldRefreshProjectList', () => {
  const known = ['p-local'];

  it('is true for an event about a project we do not have', () => {
    expect(shouldRefreshProjectList(
      { sender: `${WEIXIN.id}.coder`, metadata: { project_id: WEIXIN.id } },
      known,
    )).toBe(true);
  });

  it('is true for an IM-sourced event even about a project we do have', () => {
    expect(shouldRefreshProjectList(
      { sender: `${LOCAL.id}.skeleton`, metadata: { source: 'weixin', project_id: LOCAL.id } },
      known,
    )).toBe(true);
  });

  it('is false for our own project’s ordinary activity', () => {
    expect(shouldRefreshProjectList(
      { sender: `${LOCAL.id}.coder`, metadata: { project_id: LOCAL.id } },
      known,
    )).toBe(false);
  });

  it('is false when the event names no project and no IM source', () => {
    // The local short-form senders carry no project — nothing to learn.
    ['coder', 'orchestrator', 'user'].forEach((sender) => {
      expect(shouldRefreshProjectList({ sender, metadata: {} }, known)).toBe(false);
    });
    expect(shouldRefreshProjectList(null, known)).toBe(false);
  });
});
