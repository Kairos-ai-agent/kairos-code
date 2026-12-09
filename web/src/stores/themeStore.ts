/**
 * Theme store — which room the glass sits in, and how bright it is.
 *
 * The material is fixed (frosted glass, see `styles/theme.ts`), so there is no
 * design axis. Two axes remain, and they are orthogonal:
 *
 *   mode      light / dark, follows the OS (and keeps following it live)
 *   palette   which of the five rooms from `styles/palettes.ts` the pane sits
 *             in — warm clay, steel blue, rose, olive or graphite
 *
 * Both are persisted so the first frame paints correctly instead of flashing
 * the default room. The palette deliberately lives under its own key: the
 * `kairos:theme` record has to stay exactly `{ mode }` (older builds read it
 * that way, and a shape change there is a migration for no benefit).
 */
import { create } from 'zustand';
import type { ThemeMode } from '../styles/theme';
import { DEFAULT_PALETTE_ID } from '../styles/palettes';

const STORAGE_KEY = 'kairos:theme';
const PALETTE_KEY = 'kairos:palette';

function detectMode(): ThemeMode {
  if (typeof window !== 'undefined'
      && window.matchMedia
      && window.matchMedia('(prefers-color-scheme: dark)').matches) {
    return 'dark';
  }
  return 'light';
}

function readPersisted(): ThemeMode {
  try {
    const raw = localStorage.getItem(STORAGE_KEY);
    if (!raw) return detectMode();
    // Older builds stored the bare mode ("dark"); later ones stored a record
    // that also carried a design id. Both shapes still resolve to a mode.
    if (raw === 'light' || raw === 'dark') return raw;
    if (raw.startsWith('{')) {
      const obj = JSON.parse(raw) as { mode?: unknown };
      if (obj.mode === 'light' || obj.mode === 'dark') return obj.mode;
    }
  } catch {
    // localStorage may be unavailable (private mode, SSR, tests).
  }
  return detectMode();
}

function persist(mode: ThemeMode): void {
  try {
    localStorage.setItem(STORAGE_KEY, JSON.stringify({ mode }));
  } catch { /* ignore */ }
}

function readPersistedPalette(): string {
  try {
    const raw = localStorage.getItem(PALETTE_KEY);
    if (raw && raw.trim()) return raw.trim();
  } catch { /* localStorage may be unavailable (private mode, SSR, tests). */ }
  return DEFAULT_PALETTE_ID;
}

function persistPalette(id: string): void {
  try {
    localStorage.setItem(PALETTE_KEY, id);
  } catch { /* ignore */ }
}

interface ThemeStore {
  mode: ThemeMode;
  /** Room id from `styles/palettes.ts`. */
  paletteId: string;
  setMode: (mode: ThemeMode) => void;
  setPalette: (id: string) => void;
}

export const useThemeStore = create<ThemeStore>((set) => ({
  mode: readPersisted(),
  paletteId: readPersistedPalette(),
  setMode: (mode) => {
    persist(mode);
    set({ mode });
  },
  setPalette: (id) => {
    persistPalette(id);
    set({ paletteId: id });
  },
}));

// Follow the OS while the window is open. `addEventListener` is optional
// chained because the jsdom polyfill used by the tests only implements
// `addListener` on some versions.
if (typeof window !== 'undefined' && typeof window.matchMedia === 'function') {
  const query = window.matchMedia('(prefers-color-scheme: dark)');
  const follow = (event: MediaQueryListEvent) => {
    useThemeStore.getState().setMode(event.matches ? 'dark' : 'light');
  };
  if (typeof query.addEventListener === 'function') {
    query.addEventListener('change', follow);
  }
}
