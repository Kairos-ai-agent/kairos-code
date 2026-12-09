/**
 * Wallpaper store — the user's global background image and its opacity.
 *
 * The image is a (downscaled, re-encoded) data URL so it survives reloads in
 * localStorage without blowing past the ~5MB quota. Opacity is the blend of
 * the image over the theme's base colour, controlled from the sidebar's
 * background panel.
 *
 * Kept separate from `themeStore` on purpose: a wallpaper is a presentational
 * preference, not part of the colour palette, and its payload can be large.
 */
import { create } from 'zustand';

const STORAGE_KEY = 'kairos:wallpaper';

interface PersistedWallpaper {
  image: string | null;
  opacity: number;
}

function read(): PersistedWallpaper {
  try {
    const raw = localStorage.getItem(STORAGE_KEY);
    if (raw) {
      const o = JSON.parse(raw) as Partial<PersistedWallpaper>;
      return {
        image: typeof o.image === 'string' ? o.image : null,
        opacity: typeof o.opacity === 'number' ? o.opacity : 1,
      };
    }
  } catch {
    // localStorage may be unavailable (private mode, SSR, tests).
  }
  return { image: null, opacity: 1 };
}

function write(state: PersistedWallpaper): void {
  try {
    localStorage.setItem(STORAGE_KEY, JSON.stringify(state));
  } catch {
    // Quota exceeded (a very large image) — the in-memory value still works
    // for the session; we just can't persist it.
  }
}

interface WallpaperStore {
  image: string | null;
  opacity: number;
  setImage: (image: string | null) => void;
  setOpacity: (opacity: number) => void;
  clear: () => void;
}

const initial = read();

export const useWallpaperStore = create<WallpaperStore>((set, get) => ({
  image: initial.image,
  opacity: initial.opacity,
  setImage: (image) => {
    write({ image, opacity: get().opacity });
    set({ image });
  },
  setOpacity: (opacity) => {
    write({ image: get().image, opacity });
    set({ opacity });
  },
  clear: () => {
    write({ image: null, opacity: 1 });
    set({ image: null, opacity: 1 });
  },
}));
