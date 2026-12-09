/**
 * Keeping the sidebar's project list in step with the backend.
 *
 * Two ways the list goes stale while the app is open:
 *   1. boot — the list on screen is whatever the last read returned;
 *   2. live — a WeChat / IM conversation creates a project server-side and
 *      announces itself on the activity stream, with no browser involved.
 *
 * `syncProjectsFromBackend` does the read + merge (see `mergeProjectLists`
 * for the membership rule). `maybeRefreshProjectsForActivity` is what the
 * socket handlers call; it decides from the event whether the list can have
 * gone stale, and collapses a burst of events into at most one request per
 * second.
 *
 * Failure is silent by design: if the read fails (backend down, GIL paused,
 * proxy hiccup) the list the user is looking at is the only copy left and is
 * left exactly as it is. Nothing here ever clears the store.
 */
import api from '../api/client';
import { useChatStore } from '../stores/chatStore';
import type { Project } from '../types';
import { mergeProjectLists, shouldRefreshProjectList, type MessageLike } from './projectList';

/** At most one automatic re-read per second, however many events arrive. */
export const PROJECTS_REFRESH_MIN_INTERVAL_MS = 1000;

/**
 * The projects array out of a `GET /api/projects` payload.
 *
 * Returns `null` (not `[]`) when the payload is not one we understand: a
 * proxy stub or an older backend answering `{}` is "no answer", not "the user
 * has no projects" — treating it as the latter would wipe the sidebar.
 */
function backendProjectsOf(payload: unknown): Project[] | null {
  if (Array.isArray(payload)) return payload as Project[];
  if (payload && typeof payload === 'object') {
    const list = (payload as { projects?: unknown }).projects;
    if (Array.isArray(list)) return list as Project[];
  }
  return null;
}

/**
 * Read the backend's project list and fold it into the store.
 *
 * Resolves to the merged list on success, or `null` when there was nothing
 * trustworthy to apply (request failed / payload malformed) — in which case
 * the store is untouched. Callers use the `null` to skip follow-up work that
 * assumes a fresh list (reconciling the open project, for instance).
 */
export async function syncProjectsFromBackend(): Promise<Project[] | null> {
  try {
    const r = await api.get<{ projects?: Project[] }>('/projects');
    const backend = backendProjectsOf((r as { data?: unknown } | undefined)?.data);
    if (backend === null) return null;

    const local = useChatStore.getState().projects || [];
    const merged = mergeProjectLists(backend, local);
    useChatStore.getState().setProjects(merged);
    return merged;
  } catch {
    // Offline / backend down / request aborted: keep the cached list.
    return null;
  }
}

export interface ProjectsRefresher {
  /**
   * Called for every activity event. Returns true when this event started a
   * re-read (i.e. it was both relevant and outside the throttle window).
   */
  maybeRefreshForActivity(msg: unknown): boolean;
  /** Unconditional read + apply, ignoring the throttle (used by the boot path
   *  through `syncProjectsFromBackend` directly — see AppLayout). */
  refreshNow(): Promise<Project[] | null>;
  /** Forget the throttle window (tests; a fresh boot). */
  reset(): void;
}

/**
 * Build a throttled refresher. Injectable `now` / `load` / `knownIds` keep it
 * unit-testable (a clock, a fake loader) without a socket or a network.
 */
export function createProjectsRefresher(opts: {
  now?: () => number;
  load?: () => Promise<Project[] | null>;
  knownIds?: () => string[];
  minIntervalMs?: number;
} = {}): ProjectsRefresher {
  const now = opts.now || (() => Date.now());
  const load = opts.load || syncProjectsFromBackend;
  const knownIds = opts.knownIds
    || (() => (useChatStore.getState().projects || []).map((p) => p.id));
  const minIntervalMs = opts.minIntervalMs ?? PROJECTS_REFRESH_MIN_INTERVAL_MS;

  let lastAt = Number.NEGATIVE_INFINITY;

  // `load` already swallows its own errors; the extra catch makes sure a
  // rejection can never surface as an unhandled promise from a socket
  // listener, which would take the page down with it.
  const refreshNow = (): Promise<Project[] | null> =>
    Promise.resolve().then(load).catch(() => null);

  return {
    maybeRefreshForActivity(msg: unknown) {
      if (!shouldRefreshProjectList(msg as MessageLike | null, knownIds())) return false;
      const t = now();
      if (t - lastAt < minIntervalMs) return false;   // inside the window
      lastAt = t;
      void refreshNow();
      return true;
    },
    refreshNow,
    reset: () => { lastAt = Number.NEGATIVE_INFINITY; },
  };
}

/**
 * The app-wide refresher. One instance, so every caller (the chat page's
 * activity chain and the shell's own socket listener) shares one throttle
 * window: an event handled twice costs one request, not two.
 */
export const projectsRefresher = createProjectsRefresher();

/** Socket-handler entry point: "this event may have outrun our project list". */
export function maybeRefreshProjectsForActivity(msg: unknown): boolean {
  return projectsRefresher.maybeRefreshForActivity(msg);
}

/** Test hook: forget the throttle window between cases. */
export function __resetProjectsRefreshThrottle(): void {
  projectsRefresher.reset();
}
