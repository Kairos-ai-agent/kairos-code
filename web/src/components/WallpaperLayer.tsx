/**
 * WallpaperLayer — the room behind the glass.
 *
 * A single `position: fixed` layer at z-index -1, sitting above the body's base
 * colour and below every in-flow surface. The room is one flat colour taken
 * from the active palette: no gradient mesh, no coloured pools, no discs. The
 * earlier lit-room recipe painted four pools and two hard-edged discs, and at
 * full-screen size they read as large coloured blobs drifting under the panes —
 * the panes looked tinted by something that was not there, and the content had
 * to compete with them. A single sheet keeps the page quiet and lets the glass
 * material, not the backdrop, carry the depth.
 *
 * A second, non-interactive child adds a fine grain. Frosted glass scatters
 * light; over a perfectly even colour the blur is mathematically there but
 * visually invisible, and the panes start to look like flat plastic. The grain
 * is what gives the 28px blur something to work with.
 *
 * If the user picks a wallpaper image it replaces the flat colour at the
 * opacity they chose, and the grain is dropped (the photo already carries
 * texture).
 *
 * Everything is plain CSS plus one inline SVG noise data URI: no asset to ship,
 * no network fetch on first paint.
 */
import React from 'react';
import { useThemeStore } from '../stores/themeStore';
import { useWallpaperStore } from '../stores/wallpaperStore';
import { tokensFor } from '../styles/theme';

const GRAIN =
  "url(\"data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' width='160' height='160'%3E%3Cfilter id='n'%3E%3CfeTurbulence type='fractalNoise' baseFrequency='0.85' numOctaves='3' stitchTiles='stitch'/%3E%3C/filter%3E%3Crect width='160' height='160' filter='url(%23n)'/%3E%3C/svg%3E\")";

const WallpaperLayer: React.FC = () => {
  const mode = useThemeStore((s) => s.mode);
  const paletteId = useThemeStore((s) => s.paletteId);
  const image = useWallpaperStore((s) => s.image);
  const opacity = useWallpaperStore((s) => s.opacity);
  const bgBase = tokensFor(mode, paletteId).bgBase;

  return (
    <div
      data-testid="app-wallpaper"
      aria-hidden="true"
      style={{
        position: 'fixed',
        inset: 0,
        zIndex: -1,
        pointerEvents: 'none',
        backgroundColor: bgBase,
        backgroundImage: image ? `url(${image})` : undefined,
        backgroundSize: image ? 'cover' : undefined,
        backgroundPosition: image ? 'center' : undefined,
        backgroundRepeat: 'no-repeat',
        opacity: image ? opacity : 1,
        transition: 'opacity 0.18s ease',
      }}
    >
      {!image && (
        <div
          data-testid="app-wallpaper-grain"
          style={{
            position: 'absolute',
            inset: 0,
            backgroundImage: GRAIN,
            backgroundRepeat: 'repeat',
            opacity: mode === 'dark' ? 0.20 : 0.28,
            mixBlendMode: mode === 'dark' ? 'soft-light' : 'overlay',
          }}
        />
      )}
    </div>
  );
};

export default WallpaperLayer;
