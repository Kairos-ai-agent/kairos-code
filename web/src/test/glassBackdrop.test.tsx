/**
 * The room behind the glass.
 *
 * jsdom has no compositor, so it cannot blur anything — this file pins the
 * part that fails silently instead: the layer under the app must carry the
 * active room's flat colour (one colour, no gradient blobs), it must change
 * with day/night, and it must still honour a wallpaper image at the opacity
 * the user picked.
 */
import { describe, it, expect, beforeEach } from 'vitest';
import { render, screen } from '@testing-library/react';
import WallpaperLayer from '../components/WallpaperLayer';
import { useThemeStore } from '../stores/themeStore';
import { useWallpaperStore } from '../stores/wallpaperStore';
import { PALETTES } from '../styles/palettes';

const layer = () => screen.getByTestId('app-wallpaper') as HTMLElement;

/** jsdom normalises a hex fill to `rgb(r, g, b)`. */
function hexToRgb(hex: string): string {
  const v = hex.replace('#', '');
  const n = (i: number) => parseInt(v.slice(i, i + 2), 16);
  return `rgb(${n(0)}, ${n(2)}, ${n(4)})`;
}

describe('glass backdrop', () => {
  beforeEach(() => {
    localStorage.clear();
    useThemeStore.getState().setMode('light');
    useThemeStore.getState().setPalette('terracotta');
    useWallpaperStore.getState().clear();
  });

  it('paints the active room as one flat colour', () => {
    render(<WallpaperLayer />);
    expect(layer().style.backgroundColor).toBe(hexToRgb(PALETTES[0].light.base));
    // No gradient stack at all: the coloured pools and discs are gone.
    expect(layer().style.backgroundImage).toBe('');
    expect(layer().style.opacity).toBe('1');
  });

  it('keeps the same page colour across rooms', () => {
    // Five rooms, one sheet: the palette changes the accent, never the page.
    const { unmount } = render(<WallpaperLayer />);
    const terracotta = layer().style.backgroundColor;
    unmount();

    useThemeStore.getState().setPalette('mist');
    render(<WallpaperLayer />);
    expect(layer().style.backgroundColor).toBe(terracotta);
  });

  it('gives day and night different backdrops', () => {
    const { unmount } = render(<WallpaperLayer />);
    const day = layer().style.backgroundColor;
    unmount();

    useThemeStore.getState().setMode('dark');
    render(<WallpaperLayer />);
    expect(layer().style.backgroundColor).not.toBe(day);
  });

  it('adds a grain layer so the frost has texture', () => {
    // Blur over a perfectly even colour is mathematically present and visually
    // invisible. The grain is the cheapest way to give the blur something to
    // work with.
    render(<WallpaperLayer />);
    // jsdom normalises (and drops) an unparseable SVG data URI, so the
    // assertion is on presence + strength rather than the literal string.
    const grain = screen.getByTestId('app-wallpaper-grain');
    expect(grain).toBeInTheDocument();
    expect(Number(grain.style.opacity)).toBeGreaterThan(0);
  });

  it('drops the grain when a photo is chosen', () => {
    useWallpaperStore.getState().setImage('data:image/png;base64,AAAA');
    render(<WallpaperLayer />);
    expect(screen.queryByTestId('app-wallpaper-grain')).not.toBeInTheDocument();
  });

  it('lets a wallpaper replace the flat colour at the chosen opacity', () => {
    useWallpaperStore.getState().setImage('data:image/png;base64,AAAA');
    useWallpaperStore.getState().setOpacity(0.4);
    render(<WallpaperLayer />);
    expect(layer().style.backgroundImage).toContain('url(');
    expect(layer().style.opacity).toBe('0.4');
  });
});
