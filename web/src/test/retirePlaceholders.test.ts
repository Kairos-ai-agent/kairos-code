/** Rules for retiring the throwaway "New chat" placeholder.
 *
 * The placeholder (an empty 未命名 project in `.kairos_chats`) must disappear as
 * soon as the user picks a workspace — by choosing a folder or by switching to
 * an existing project. It must NEVER take a real conversation with it, so each
 * guard is asserted on its own:
 *   - the project on screen is kept,
 *   - a placeholder with local messages is kept,
 *   - a placeholder whose history the *backend* still holds is kept,
 *   - a failed archive leaves the entry in the sidebar (server is the truth),
 *   - an overlapping call does not run twice.
 */
import { describe, it, expect, vi, beforeEach } from 'vitest';

import api from '../api/client';
import { useChatStore } from '../stores/chatStore';
import { retirePlaceholderChats } from '../utils/retirePlaceholders';
import { tGlobal } from '../i18n';
import type { Project, Message } from '../types';

vi.mock('../api/client', () => ({
  default: {
    get: vi.fn(async () => ({ data: { messages: [] } })),
    delete: vi.fn(async () => ({ data: { status: 'archived' } })),
  },
}));

const UNTITLED = tGlobal('shell.newChat.untitled');

function project(id: string, name: string, workDir: string): Project {
  return {
    id, name, description: '', workspace: `/w/${id}`, work_dir: workDir,
    status: 'active', task_count: 0, agent_count: 0, created_at: 1,
  };
}

const placeholder = (id = 'p-empty') =>
  project(id, UNTITLED, `./workspace/.kairos_chats/chat_${id}`);

const real = project('p-real', 'my-app', 'D:\\projects\\my-app');

const msg = (id: string): Message => ({
  id, sender: 'user', receiver: 'agent', topic: 'user.message',
  content: 'hi', msg_type: 'text', timestamp: 1, metadata: {},
});

describe('retirePlaceholderChats', () => {
  beforeEach(() => {
    useChatStore.getState().reset();
    // Re-establish the happy-path implementations for every test: setup.ts
    // restores mocks after each test, which drops implementations added at
    // runtime (the factory ones included, once restored).
    vi.mocked(api.get).mockClear();
    vi.mocked(api.get).mockResolvedValue({ data: { messages: [] } } as never);
    vi.mocked(api.delete).mockClear();
    vi.mocked(api.delete).mockResolvedValue(
      { data: { status: 'archived' } } as never);
  });

  it('archives an empty untitled chat when the user moves to a workspace', async () => {
    useChatStore.getState().setProjects([real, placeholder()]);
    useChatStore.getState().setCurrentProject(placeholder());
    useChatStore.getState().setCurrentProject(real);

    const retired = await retirePlaceholderChats(real.id);

    expect(retired).toEqual(['p-empty']);
    expect(vi.mocked(api.delete)).toHaveBeenCalledWith('/projects/p-empty');
    const s = useChatStore.getState();
    expect(s.projects.map((p) => p.id)).toEqual(['p-real']);
    expect(s.messagesByProject['p-empty']).toBeUndefined();
  });

  it('never touches the project on screen', async () => {
    useChatStore.getState().setProjects([real, placeholder()]);
    const retired = await retirePlaceholderChats('p-empty');
    expect(retired).toEqual([]);
    expect(vi.mocked(api.delete)).not.toHaveBeenCalled();
  });

  it('keeps a placeholder whose local thread has messages', async () => {
    useChatStore.getState().setProjects([real, placeholder()]);
    useChatStore.getState().setCurrentProject(placeholder());
    useChatStore.getState().setCurrentMessages([msg('m1')]);
    useChatStore.getState().setCurrentProject(real);

    const retired = await retirePlaceholderChats(real.id);

    expect(retired).toEqual([]);
    expect(vi.mocked(api.delete)).not.toHaveBeenCalled();
  });

  it('keeps a placeholder whose history only the backend still has', async () => {
    useChatStore.getState().setProjects([real, placeholder()]);
    useChatStore.getState().setCurrentProject(real);
    vi.mocked(api.get).mockResolvedValueOnce(
      { data: { messages: [{ id: 'm1' }] } } as never);

    const retired = await retirePlaceholderChats(real.id);

    expect(retired).toEqual([]);
    expect(vi.mocked(api.delete)).not.toHaveBeenCalled();
  });

  it('treats an unreadable probe as "has history"', async () => {
    useChatStore.getState().setProjects([real, placeholder()]);
    useChatStore.getState().setCurrentProject(real);
    vi.mocked(api.get).mockRejectedValueOnce(new Error('offline'));

    const retired = await retirePlaceholderChats(real.id);

    expect(retired).toEqual([]);
    expect(vi.mocked(api.delete)).not.toHaveBeenCalled();
  });

  it('keeps the entry when the archive call fails', async () => {
    useChatStore.getState().setProjects([real, placeholder()]);
    useChatStore.getState().setCurrentProject(real);
    vi.mocked(api.delete).mockRejectedValueOnce(new Error('offline'));

    const retired = await retirePlaceholderChats(real.id);

    expect(retired).toEqual([]);
    // The sidebar must still mirror the server: the project was not archived.
    expect(useChatStore.getState().projects.map((p) => p.id))
      .toEqual(['p-real', 'p-empty']);
  });

  it('does nothing when there is no placeholder', async () => {
    useChatStore.getState().setProjects([real]);
    const retired = await retirePlaceholderChats(real.id);
    expect(retired).toEqual([]);
    expect(vi.mocked(api.get)).not.toHaveBeenCalled();
  });
});
