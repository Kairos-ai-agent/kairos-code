/**
 * There is no theme button any more — so this file pins what replaced it.
 *
 * The window has one skin (frosted glass, see styles/glass.css). Brightness is
 * the only variable, and it belongs to the operating system: the app reads
 * `prefers-color-scheme` at start and keeps listening, so a user who flips
 * their system theme at dusk sees the window follow without hunting for a
 * control that no longer exists.
 */
import { describe, it, expect, afterEach, vi } from 'vitest';

afterEach(() => {
  localStorage.clear();
  vi.resetModules();
});

describe('theme follows the OS', () => {
  it('starts in the mode the OS reports', async () => {
    localStorage.clear();
    Object.defineProperty(window, 'matchMedia', {
      writable: true,
      configurable: true,
      value: (query: string) => ({
        matches: true,
        media: query,
        addEventListener: () => {},
        removeEventListener: () => {},
      }),
    });
    vi.resetModules();
    const { useThemeStore } = await import('../stores/themeStore');
    expect(useThemeStore.getState().mode).toBe('dark');
  });

  it('follows a live system change', async () => {
    localStorage.clear();
    const listeners: Array<(event: MediaQueryListEvent) => void> = [];
    Object.defineProperty(window, 'matchMedia', {
      writable: true,
      configurable: true,
      value: (query: string) => ({
        matches: false,
        media: query,
        addEventListener: (_type: string, fn: (e: MediaQueryListEvent) => void) => {
          listeners.push(fn);
        },
        removeEventListener: () => {},
      }),
    });
    vi.resetModules();
    const { useThemeStore } = await import('../stores/themeStore');
    expect(useThemeStore.getState().mode).toBe('light');
    expect(listeners.length).toBeGreaterThan(0);

    listeners.forEach((fn) => fn({ matches: true } as MediaQueryListEvent));
    expect(useThemeStore.getState().mode).toBe('dark');
  });

  it('offers no manual switch to fall out of sync with', async () => {
    vi.resetModules();
    const { useThemeStore } = await import('../stores/themeStore');
    const state = useThemeStore.getState() as unknown as Record<string, unknown>;
    expect(state.toggle).toBeUndefined();
    expect(state.design).toBeUndefined();
  });
});
