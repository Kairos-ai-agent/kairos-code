/**
 * NewChatButton — the primary "New chat" CTA at the top of the sidebar.
 *
 * One button, one purpose: clicking it creates a fresh project in a default
 * directory and lands you on an empty thread.
 *
 * There used to be a chevron on its right whose dropdown held a single entry,
 * "Pick existing folder…". That duplicated the FolderPicker that already sits
 * above the chat input (see ChatComposer), so the chevron is gone: the folder
 * flow lives in one place, next to where you type.
 */
import React from 'react';
import { useNavigate } from 'react-router-dom';
import { Button, App as AntdApp } from 'antd';
import { PlusOutlined } from '@ant-design/icons';

import api from '../api/client';
import { useChatStore } from '../stores/chatStore';
import { useThemeTokens } from '../hooks/useThemeTokens';
import { useT } from '../i18n';
import type { Project } from '../types';

const NewChatButton: React.FC = () => {
  const t = useT();
  const tokens = useThemeTokens();
  const navigate = useNavigate();
  const { message: msgApi } = AntdApp.useApp();

  const startNewSession = async () => {
    // R38.6.4: a "New chat" click lands on a fresh, empty thread in its own
    // project. It used to POST a new project on EVERY click, so two clicks in
    // a row (or one click after a previous empty chat) left unnamed "Untitled"
    // projects piling up in the sidebar with nothing in them. Reuse an empty
    // one when it exists; only create when there is no clean project to use.
    //
    // A project is "clean" when its name is the untitled label AND it has no
    // messages. `messagesByProject` is persisted, so this survives a reload —
    // unlike an in-memory-only flag. A project that has ever held a message is
    // never reused: the user's old conversations stay put.
    const fresh = useChatStore.getState();
    console.info('[NewChatButton] startNewSession clicked');
    const untitled = t('shell.newChat.untitled');
    const byProject = fresh.messagesByProject || {};
    const empty = (fresh.projects || []).find(
      (p) => p.name === untitled && (byProject[p.id] || []).length === 0,
    );
    if (empty) {
      // localStorage can be cleared independently of the backend DB. Before
      // reopening a project as "new", confirm the authoritative store has no
      // chat messages either — a one-row probe, not a full history load.
      try {
        const probe = await api.get<{ messages?: unknown[] }>(
          `/projects/${encodeURIComponent(empty.id)}/chat-messages?limit=1`,
        );
        if ((probe.data?.messages || []).length === 0) {
          console.info('[NewChatButton] reusing empty project', empty.id);
          fresh.setProjects(fresh.projects || []);
          fresh.setCurrentProject(empty);
          fresh.setCurrentSessionId(null);
          if (typeof window !== 'undefined') {
            window.location.assign('/chat');
          } else {
            navigate('/chat', { replace: true });
          }
          return;
        }
        console.info('[NewChatButton] cached-empty project has history; '
                     + 'creating a fresh one', empty.id);
      } catch {
        // A probe failure must not strand the user: fall through and create.
      }
    }
    try {
      // Use the first fixed parent the backend accepts. The
      // orchestrator's default workspace is `./workspace`, so
      // child `.kairos_chats` is reserved for ad-hoc new chats.
      const ts = Date.now();
      const workDir = `./workspace/.kairos_chats/chat_${ts}`;
      // The endpoint returns the full project record (kairos/core/
      // orchestrator.py), so type it as one — the sidebar and FolderPicker
      // read work_dir/status/task_count off this object.
      const r = await api.post<Project>(
        '/projects',
        {
          // R38.6.4: name is "Untitled" — no preset topic. The user
          // types the first message; a future enhancement will
          // rename the project to that (or a summary of it). The
          // directory name (work_dir) is still timestamped so two
          // back-to-back "New chat" clicks don't collide on disk.
          name: t('shell.newChat.untitled'),
          description: t('shell.newChat.defaultDescription'),
          work_dir: workDir,
        }
      );
      const newProject = r.data;
      console.info('[NewChatButton] created project',
                   newProject.id, 'at', workDir);
      // R38.6.4: also append to the projects list so the sidebar
      // shows the new project after reload. Without this the
      // sidebar still shows the old project (e.g. "123") and
      // FolderPicker still displays the old work_dir.
      const existing = fresh.projects || [];
      const merged = existing.some((p) => p.id === newProject.id)
                      ? existing
                      : [...existing, newProject];
      fresh.setProjects(merged);
      fresh.setCurrentProject(newProject);
      fresh.setCurrentSessionId(null);
      if (typeof window !== 'undefined') {
        window.location.assign('/chat');
      } else {
        navigate('/chat', { replace: true });
      }
    } catch (e: any) {
      console.error('[NewChatButton] create project failed:', e);
      const detail = e?.response?.data?.detail || e?.message || t('common.failed');
      msgApi.error(t('shell.newChat.failedToStart', { detail }));
    }
  };

  return (
    <div style={{ display: 'flex', gap: 4, marginBottom: 12 }}>
      <Button
        type="primary"
        className="kc-new-chat"
        data-testid="new-chat-button"
        icon={<PlusOutlined />}
        onClick={startNewSession}
        block
        style={{
          // Coloured glass, not a black pill: the fill-safe accent fills it
          // (white text keeps 4.9:1), a light raking gradient sits on top, and
          // a glow in the accent's own hue lifts it off the sidebar. A flat
          // `labelPrimary` fill read as a solid bar pasted onto the pane.
          background: `linear-gradient(180deg,
            color-mix(in srgb, ${tokens.brandFill} 88%, white) 0%,
            ${tokens.brandFill} 44%,
            ${tokens.brandHover} 100%)`,
          color: '#ffffff',
          border: `1px solid color-mix(in srgb, ${tokens.brandFill} 58%, white)`,
          fontWeight: 500,
          boxShadow: `0 10px 24px color-mix(in srgb, ${tokens.brandFill} 30%, transparent),
            inset 0 1px 0 rgb(255 255 255 / 45%)`,
        }}
      >
        {t('shell.newChat.newChat')}
      </Button>
    </div>
  );
};

export default NewChatButton;
