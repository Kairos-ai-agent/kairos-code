/** Tests for the FolderPicker topbar control.
 *
 * BrowsePanel is stubbed: it is not what these tests are about, and mounting it
 * inside the modal kept the vitest worker alive after the assertions passed.
 *
 * Rewritten to assert on testids and on the API call itself instead of on
 * English copy: the copy now comes from the 63-language dictionary (and is
 * rendered inside split elements), so text queries were brittle. The behaviour
 * under test is unchanged: the trigger opens the modal, the manual path can be
 * submitted with the button or with Enter, and the API is actually called.
 */
import React from 'react';
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, fireEvent, waitFor } from '@testing-library/react';
import { ConfigProvider, App as AntdApp } from 'antd';

import api from '../api/client';
import FolderPicker from '../components/FolderPicker';
import { useChatStore } from '../stores/chatStore';
import { tGlobal } from '../i18n';
import type { Project } from '../types';

// The modal embeds the directory browser; these tests only exercise the manual
// path input, and mounting the browser keeps the worker alive (see the module
// docstring of this test file).
vi.mock('../components/BrowsePanel', () => ({
  default: () => <div data-testid="browse-panel-stub" />,
}));

vi.mock('../api/client', () => ({
  default: {
    // BrowsePanel (mounted inside the modal) lists the filesystem roots on
    // mount. NOTE: the implementation is passed at creation time on purpose —
    // src/test/setup.ts calls vi.restoreAllMocks() after every test, which
    // wipes implementations added later through .mockResolvedValue().
    get: vi.fn(async () => ({ data: [] })),
    post: vi.fn(async (url: string, body: any) => {
      // Simulate the backend creating a project from a folder path.
      if (url === '/projects') {
        return {
          data: {
            id: 'p-folder',
            name: body.name,
            description: body.description,
            workspace: body.work_dir,
            work_dir: body.work_dir,
            status: 'active',
            task_count: 0, agent_count: 0, created_at: 1.0,
          },
        };
      }
      return { data: {} };
    }),
    delete: vi.fn(async () => ({ data: { status: 'archived' } })),
  },
}));

/** The throwaway chat that "New chat" creates (see NewChatButton). */
const placeholderChat: Project = {
  id: 'p-empty',
  name: tGlobal('shell.newChat.untitled'),
  description: '',
  workspace: './workspace/.kairos_chats/chat_1',
  work_dir: './workspace/.kairos_chats/chat_1',
  status: 'active',
  task_count: 0, agent_count: 0, created_at: 1.0,
};

/** Answer the backend probe for a placeholder chat. */
function probeSays(historyCount: number) {
  // The mocked client is a plain object, not the real axios instance, so cast
  // to just the slice this helper drives instead of fighting the generic
  // signature of api.get<T>.
  const getMock = api.get as unknown as {
    mockImplementation: (
      fn: (url?: string) => Promise<{ data: unknown }>
    ) => void;
  };
  getMock.mockImplementation(async (url?: string) => {
    if (url && url.includes('/chat-messages')) {
      return { data: { messages: Array.from({ length: historyCount },
                                            (_, i) => ({ id: `m${i}` })) } };
    }
    return { data: [] };
  });
}

/**
 * Type a folder into the manual field of an already-open modal and submit it.
 * Used by the placeholder-chat tests, which mount the picker controlled (modal
 * open) so they do not have to drive the project switcher's dropdown first.
 */
async function submitManualPath(path: string) {
  fireEvent.click(await screen.findByTestId('folder-picker-manual-toggle'));
  const input = await screen.findByTestId('folder-picker-manual-input');
  fireEvent.change(input, { target: { value: path } });
  fireEvent.click(screen.getByTestId('folder-picker-manual-submit'));
  await waitFor(() => {
    expect(vi.mocked(api.post)).toHaveBeenCalledWith(
      '/projects', expect.objectContaining({ work_dir: path }),
    );
  });
}

const renderWithAntd = () => {
  return render(
    <ConfigProvider>
      <AntdApp>
        <FolderPicker />
      </AntdApp>
    </ConfigProvider>,
  );
};

/** Controlled mode: only the modal, already open. */
const renderControlled = () => {
  return render(
    <ConfigProvider>
      <AntdApp>
        <FolderPicker open onClose={() => {}} />
      </AntdApp>
    </ConfigProvider>,
  );
};

describe('FolderPicker', () => {
  beforeEach(() => {
    localStorage.clear();
    // The zustand store is module-level: a previous test that created a project
    // would leave it selected here, which switches the trigger from the icon
    // button to the project switcher.
    useChatStore.getState().reset();
    vi.mocked(api.post).mockClear();
  });

  it('renders the folder trigger button', () => {
    renderWithAntd();
    expect(screen.getByTestId('composer-add-folder')).toBeInTheDocument();
  });

  it('clicking the trigger opens the folder modal', async () => {
    renderWithAntd();
    fireEvent.click(screen.getByTestId('composer-add-folder'));
    // Browse-first: the modal opens on the directory browser, and the manual
    // path input is behind a collapsed disclosure.
    expect(await screen.findByTestId('browse-panel-stub')).toBeInTheDocument();
    expect(screen.getByTestId('folder-picker-manual-toggle')).toBeInTheDocument();
    expect(screen.queryByTestId('folder-picker-manual-input')).toBeNull();
  });

  it('expanding the disclosure reveals the manual path input', async () => {
    renderWithAntd();
    fireEvent.click(screen.getByTestId('composer-add-folder'));
    fireEvent.click(await screen.findByTestId('folder-picker-manual-toggle'));
    expect(await screen.findByTestId('folder-picker-manual-input'))
      .toBeInTheDocument();
    expect(screen.getByTestId('folder-picker-manual-submit')).toBeInTheDocument();
  });

  it('typing a path and clicking Add creates the project', async () => {
    renderWithAntd();
    fireEvent.click(screen.getByTestId('composer-add-folder'));
    fireEvent.click(await screen.findByTestId('folder-picker-manual-toggle'));
    const input = await screen.findByTestId('folder-picker-manual-input');
    fireEvent.change(input, { target: { value: 'D:\\my-app' } });
    fireEvent.click(screen.getByTestId('folder-picker-manual-submit'));
    await waitFor(() => {
      expect(vi.mocked(api.post)).toHaveBeenCalledWith(
        '/projects', expect.objectContaining({ work_dir: 'D:\\my-app' }),
      );
    });
  });

  it('Enter in the modal input creates the project', async () => {
    renderWithAntd();
    fireEvent.click(screen.getByTestId('composer-add-folder'));
    fireEvent.click(await screen.findByTestId('folder-picker-manual-toggle'));
    const input = await screen.findByTestId('folder-picker-manual-input');
    fireEvent.change(input, { target: { value: '/tmp/enter-app' } });
    fireEvent.keyDown(input, { key: 'Enter' });
    await waitFor(() => {
      expect(vi.mocked(api.post)).toHaveBeenCalledWith(
        '/projects', expect.objectContaining({ work_dir: '/tmp/enter-app' }),
      );
    });
  });

  it('offers the recent folders when there are no projects', () => {
    localStorage.setItem('kairos:recent-folders',
                         JSON.stringify(['/tmp/foo', 'D:\\bar']));
    renderWithAntd();
    // No projects + recents → a Select of the recent folders replaces the
    // plain icon button.
    expect(screen.getByRole('combobox')).toBeInTheDocument();
    expect(screen.queryByTestId('composer-add-folder')).not.toBeInTheDocument();
  });

  // --- The reported bug -------------------------------------------------
  //
  // "New chat" creates an empty 未命名 chat, then the user picks a working
  // folder — and the placeholder stayed in the sidebar as a second entry
  // forever. Picking the folder is the user telling us where the conversation
  // lives, so the placeholder must be archived once the folder project exists.

  it('archives the empty 未命名 chat once a folder is picked', async () => {
    probeSays(0);
    useChatStore.getState().setProjects([placeholderChat]);
    useChatStore.getState().setCurrentProject(placeholderChat);
    renderControlled();
    await submitManualPath('D:\\projects\\my-app');

    await waitFor(() => {
      expect(vi.mocked(api.delete)).toHaveBeenCalledWith(
        `/projects/${placeholderChat.id}`);
    });
    await waitFor(() => {
      const s = useChatStore.getState();
      expect(s.projects.map((p) => p.id)).toEqual(['p-folder']);
      expect(s.currentProject?.id).toBe('p-folder');
      expect(s.messagesByProject[placeholderChat.id]).toBeUndefined();
    });
  });

  it('keeps a project the user named — even with no messages', async () => {
    probeSays(0);
    const named: Project = { ...placeholderChat, name: 'my notes' };
    useChatStore.getState().setProjects([named]);
    useChatStore.getState().setCurrentProject(named);
    renderControlled();
    await submitManualPath('D:\\projects\\my-app');
    expect(vi.mocked(api.delete)).not.toHaveBeenCalled();
    expect(useChatStore.getState().projects.map((p) => p.id))
      .toEqual(['p-empty', 'p-folder']);
  });

  it('keeps a folder project that merely looks empty', async () => {
    probeSays(0);
    const folder: Project = {
      ...placeholderChat, id: 'p-real', name: tGlobal('shell.newChat.untitled'),
      work_dir: 'D:\\projects\\my-app',
    };
    useChatStore.getState().setProjects([folder]);
    useChatStore.getState().setCurrentProject(folder);
    renderControlled();
    await submitManualPath('D:\\projects\\other');
    expect(vi.mocked(api.delete)).not.toHaveBeenCalled();
  });

  it('keeps the placeholder when the cached thread still has messages', async () => {
    probeSays(0);
    useChatStore.getState().setProjects([placeholderChat]);
    useChatStore.getState().setCurrentProject(placeholderChat);
    // A thread that is on screen: it lives in currentMessages until the switch
    // snapshots it into messagesByProject. This is the state a placeholder the
    // user actually used is in when they reach for the folder picker.
    useChatStore.getState().setCurrentMessages([{
      id: 'm1', sender: 'user', receiver: 'agent', topic: 'user.message',
      content: 'hi', msg_type: 'text', timestamp: 1, metadata: {},
    }]);
    renderControlled();
    await submitManualPath('D:\\projects\\my-app');
    expect(vi.mocked(api.delete)).not.toHaveBeenCalled();
  });

  it('keeps the placeholder when the server still holds its history', async () => {
    // localStorage can be empty (cache cleared, fresh browser) while the
    // backend still has the conversation — the probe is authoritative.
    probeSays(1);
    useChatStore.getState().setProjects([placeholderChat]);
    useChatStore.getState().setCurrentProject(placeholderChat);
    renderControlled();
    await submitManualPath('D:\\projects\\my-app');
    expect(vi.mocked(api.delete)).not.toHaveBeenCalled();
  });

  it('keeps the placeholder in the sidebar when the archive call fails', async () => {
    probeSays(0);
    vi.mocked(api.delete).mockRejectedValueOnce(new Error('offline'));
    useChatStore.getState().setProjects([placeholderChat]);
    useChatStore.getState().setCurrentProject(placeholderChat);
    renderControlled();
    await submitManualPath('D:\\projects\\my-app');
    await waitFor(() => {
      expect(vi.mocked(api.delete)).toHaveBeenCalled();
    });
    // The sidebar must mirror the server: a failed archive leaves the entry.
    expect(useChatStore.getState().projects.map((p) => p.id))
      .toEqual(['p-empty', 'p-folder']);
  });

  it('retires the placeholder when the switcher moves to another workspace', async () => {
    // "选择工作区" can also mean picking an existing project from the composer
    // switcher rather than adding a folder — the placeholder must go then too.
    probeSays(0);
    const other: Project = {
      ...placeholderChat, id: 'p-other', name: 'other-app',
      work_dir: 'D:\\projects\\other-app',
    };
    useChatStore.getState().setProjects([other, placeholderChat]);
    useChatStore.getState().setCurrentProject(placeholderChat);
    renderWithAntd();

    fireEvent.mouseDown(screen.getByRole('combobox'));
    fireEvent.click(await screen.findByText('other-app'));

    await waitFor(() => {
      expect(vi.mocked(api.delete)).toHaveBeenCalledWith(
        `/projects/${placeholderChat.id}`);
    });
    expect(useChatStore.getState().currentProject?.id).toBe('p-other');
  });
});
