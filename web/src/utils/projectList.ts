/**
 * The sidebar's project list — where it comes from, and whose word counts.
 *
 * The backend is the ONLY authority on membership. A project can be born
 * entirely server-side: a WeChat / IM conversation creates one the moment a
 * stranger talks to the bot (`微信 · <id>@im.b`), with no browser involved, so
 * it is never in this browser's localStorage. Membership therefore comes from
 * `GET /api/projects` and nowhere else.
 *
 * localStorage is a *cache of UI state*, not a second vote on what exists. For
 * a project the backend still returns, the local copy wins (the user's rename,
 * the optimistic row the sidebar already drew) — but a local entry the backend
 * no longer returns is gone (deleted, or archived) and is dropped.
 *
 * The previous rule did the opposite: it compared list *lengths* and, when the
 * local list was shorter, kept only the ids that were already local —
 * `backendList.filter((p) => localIds.has(p.id))`. Every backend-born project
 * was filtered out on every load, which is why a wired-up WeChat account's
 * conversation never showed up in the UI, not even after F5.
 *
 * Which event means "the list you are holding is out of date" also lives here
 * so the chat page and the app shell cannot drift apart (and so it can be
 * unit-tested without a socket).
 */
import type { Project } from '../types';
import { projectIdOfMessage } from './projectScope';

/**
 * `metadata.source` values the IM channels stamp on the messages they publish
 * (see `api/routes/weixin.py`, `api/routes/wecom.py`, `api/routes/im.py`).
 * One of these means the event came from a chat client rather than this
 * browser — i.e. from a lane that can create projects on its own.
 */
const IM_SOURCES = new Set(['weixin', 'wecom', 'im']);

/**
 * The slice of a bus message these helpers need. Deliberately structural (not
 * an import of the app's `Message`) so a socket envelope that has not been
 * normalised yet can be passed straight through.
 */
export interface MessageLike {
  sender?: unknown;
  metadata?: Record<string, unknown> | null;
}

/** True when this message was published by an IM/WeChat channel lane. */
export function isImSourcedMessage(
  msg: MessageLike | null | undefined,
): boolean {
  if (!msg || !msg.metadata) return false;
  const source = (msg.metadata as Record<string, unknown>).source;
  if (typeof source !== 'string') return false;
  return IM_SOURCES.has(source.trim().toLowerCase());
}

/**
 * Fold the backend's list and the locally cached one into what the sidebar
 * should show.
 *
 *   1. Keep every locally known project the backend still returns — the local
 *      object, in the local order, so a rename the user typed is never
 *      overwritten by the backend's older name (the rename PATCH is
 *      optimistic: the write is in flight while a read can already land).
 *   2. Drop local entries the backend no longer returns: that is what
 *      "deleted" / "archived" looks like from here.
 *   3. Append everything the backend returns that we did not have — including
 *      projects this browser has never seen (the WeChat/IM case), which is the
 *      whole point.
 *
 * The sidebar sorts by `created_at` desc for display, so the append order in
 * the store does not matter; keeping the local order anyway avoids churning
 * the rows of projects the user already had.
 */
export function mergeProjectLists(
  backendList: Project[] | null | undefined,
  localList: Project[] | null | undefined,
): Project[] {
  const backend = Array.isArray(backendList) ? backendList : [];
  const local = Array.isArray(localList) ? localList : [];

  const backendIds = new Set(
    backend.filter((p) => p && p.id).map((p) => p.id));

  const kept = local.filter((p) => p && p.id && backendIds.has(p.id));
  const keptIds = new Set(kept.map((p) => p.id));

  const added = backend.filter((p) => p && p.id && !keptIds.has(p.id));

  return [...kept, ...added];
}

/**
 * True when an activity event says the project list we hold is stale.
 *
 * Two signals, per the bug report ("微信 chatbot 对话后 UI 里看不到新项目"):
 *   - the event names a project we do not have (it was created after our last
 *     read), or
 *   - the event comes from an IM/WeChat lane, which can create a project on
 *     its own — no browser is around to add it, so we re-read on its behalf.
 *
 * A message with no project information and no IM source (the local short-form
 * senders `coder` / `orchestrator` / `user`) returns false: it cannot tell us
 * anything new about membership, and refetching on every token would be noise.
 */
export function shouldRefreshProjectList(
  msg: MessageLike | null | undefined,
  knownProjectIds: string[] | Set<string> | null | undefined,
): boolean {
  if (!msg) return false;
  if (isImSourcedMessage(msg)) return true;

  const pid = projectIdOfMessage(msg);
  if (!pid) return false;

  const known = knownProjectIds instanceof Set
    ? knownProjectIds
    : new Set(knownProjectIds || []);
  return !known.has(pid);
}
