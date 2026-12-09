/**
 * Retire the throwaway "New chat" placeholder.
 *
 * Clicking *New chat* immediately creates a project named 未命名 in the
 * `.kairos_chats` scratch area (see NewChatButton) so the composer has
 * somewhere to send. That placeholder is only ever meaningful while it is the
 * conversation on screen: as soon as the user answers "where does this work
 * live" — by picking a folder, or by switching to an existing project — the
 * empty placeholder has no reason to stay in the sidebar.
 *
 * This module is the one place that archives them. It is called from every
 * surface that moves the user off a placeholder:
 *
 *   - FolderPicker, after the picked folder's project is created and selected;
 *   - FolderPicker's project switcher, after switching to another project;
 *   - ChatSidebar, when a project row is clicked;
 *   - AppLayout, once at startup, so placeholders left over from an earlier
 *     session do not pile up forever.
 *
 * Safety rules (see utils/placeholderChat for the first three):
 *   1. scratch dir + untitled name + no cached messages,
 *   2. the backend must also report no chat messages — localStorage can be
 *      emptied while the server still holds the conversation, and a failed
 *      probe counts as "has history" (never archive what we could not read),
 *   3. the project currently on screen is never touched (`keepId`),
 *   4. at most `MAX_PER_PASS` per call, so this can never turn into a bulk
 *      delete of a user's project list,
 *   5. the local entry is dropped only after the backend confirmed the
 *      archive, so the sidebar never claims a project is gone while the
 *      server still lists it.
 */
import api from '../api/client';
import { useChatStore } from '../stores/chatStore';
import { tGlobal } from '../i18n';
import { isPlaceholderChat } from './placeholderChat';

const MAX_PER_PASS = 10;

/** Re-entrancy guard: boot, a folder pick and a row click can overlap. */
let inFlight = false;

async function hasBackendHistory(id: string): Promise<boolean> {
  try {
    const probe = await api.get<{ messages?: unknown[] }>(
      `/projects/${encodeURIComponent(id)}/chat-messages?limit=1`,
    );
    return (probe.data?.messages || []).length > 0;
  } catch {
    return true;
  }
}

/**
 * Archive every untouched placeholder chat except `keepId`.
 *
 * `keepId` is required on purpose: the project the user just moved to is the
 * one thing that must never be swept, and a missing id would otherwise turn a
 * single stray call into "archive every untitled chat in the list".
 *
 * Returns the ids that were archived (empty when there was nothing to do, when
 * another pass was already running, or when every candidate turned out to hold
 * history). Never throws: callers are UI event handlers and must not be broken
 * by a cleanup that failed.
 */
export async function retirePlaceholderChats(
  keepId: string,
): Promise<string[]> {
  if (inFlight) return [];
  const store = useChatStore.getState();
  const untitled = tGlobal('shell.newChat.untitled');
  const cached = store.messagesByProject || {};
  const candidates = (store.projects || []).filter(
    (p) => p.id !== keepId && isPlaceholderChat(p, cached[p.id], untitled),
  );
  if (candidates.length === 0) return [];

  const retired: string[] = [];
  inFlight = true;
  try {
    for (const p of candidates.slice(0, MAX_PER_PASS)) {
      if (await hasBackendHistory(p.id)) continue;
      try {
        await api.delete(`/projects/${encodeURIComponent(p.id)}`);
      } catch (e) {
        console.warn('[retirePlaceholders] could not archive placeholder chat',
                     p.id, e);
        continue;
      }
      useChatStore.getState().forgetProject(p.id);
      retired.push(p.id);
    }
  } finally {
    inFlight = false;
  }
  return retired;
}
