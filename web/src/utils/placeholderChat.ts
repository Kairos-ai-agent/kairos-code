/**
 * "Placeholder chat" detection — the throwaway conversation behind the
 * sidebar's *New chat* button.
 *
 * Clicking *New chat* immediately POSTs a project named "未命名" whose
 * work_dir is a timestamped scratch dir under `<workspace>/.kairos_chats/`
 * (see NewChatButton). That project is a placeholder: it exists only so the
 * composer has something to send into before the user has said where the work
 * lives.
 *
 * The moment the user picks a real folder, the placeholder has done its job
 * and should be replaced by the folder's project instead of sitting in the
 * sidebar next to it as a second, empty "未命名" entry. That cleanup is only
 * ever allowed on a project that satisfies *all* of:
 *
 *   1. it lives in the `.kairos_chats` scratch area (a folder project the user
 *      happened to name "未命名" is NOT a placeholder),
 *   2. its name is still the untitled label (or empty) — a renamed chat is a
 *      chat the user cares about,
 *   3. it holds no messages (callers additionally probe the backend, because
 *      localStorage can be cleared while the server still has history).
 *
 * Everything else is left untouched: the user's conversations are never
 * swept up by a folder pick.
 */
import type { Project } from '../types';

/** Marker the NewChatButton uses for the ad-hoc chat scratch area. */
export const SCRATCH_DIR_MARKER = '.kairos_chats';

function normalizedDir(workDir: string | undefined): string {
  return (workDir || '').replace(/\\/g, '/').toLowerCase();
}

/** True when `workDir` points at (or under) the scratch area for new chats. */
export function isScratchDir(workDir: string | undefined): boolean {
  const dir = normalizedDir(workDir);
  return dir.includes(`${SCRATCH_DIR_MARKER}/`) || dir.endsWith(SCRATCH_DIR_MARKER);
}

/**
 * True when `project` is still an untouched placeholder chat.
 *
 * `messages` is the locally cached thread for that project (may be `undefined`
 * when nothing was ever said); an empty array/absent entry means "no local
 * history". This is a *pre-filter* — the caller must still confirm against the
 * authoritative store that the project has no chat messages on the backend.
 */
export function isPlaceholderChat(
  project: Pick<Project, 'name' | 'work_dir'> | null | undefined,
  messages: unknown[] | undefined,
  untitledLabel: string,
): boolean {
  if (!project) return false;
  if ((messages ?? []).length > 0) return false;
  const name = (project.name || '').trim();
  if (name && name !== untitledLabel) return false;
  return isScratchDir(project.work_dir);
}
