/**
 * Appearance — the rooms.
 *
 * One material, five original hues, then the six Apple-heritage eras in
 * their own group below. The panel lives on the rail's dock (not in the
 * settings drawer): picking a room is something you do while working and
 * judging the result, so it belongs one click from the canvas, not behind a
 * drawer whose contents you then have to close to see the change.
 *
 * The swatch is the page colour plus the two things that still carry hue —
 * the accent and the one deep card. It deliberately does not paint a gradient:
 * the backdrop is a single flat colour everywhere, and a miniature gradient
 * here would advertise a room the app no longer has.
 */
import React from 'react';
import { CheckOutlined } from '@ant-design/icons';
import { useT } from '../i18n';
import { useThemeTokens } from '../hooks/useThemeTokens';
import { useThemeStore } from '../stores/themeStore';
import { PALETTES, roomFor, type Palette } from '../styles/palettes';

export const PaletteSwatch: React.FC<{
  palette: Palette;
  mode: 'light' | 'dark';
}> = ({ palette, mode }) => {
  const room = roomFor(palette, mode);
  // One flat fill — the same backdrop the window paints. A white hairline
  // disappears on a near-white base, so daylight chips take a dark one.
  return (
    <span
      aria-hidden="true"
      style={{
        flex: '0 0 52px', width: 52, height: 38, borderRadius: 11,
        position: 'relative', display: 'block', overflow: 'hidden',
        backgroundColor: room.base,
        boxShadow: `inset 0 0 0 1px ${mode === 'dark' ? 'rgb(255 255 255 / 20%)' : 'rgb(27 27 25 / 10%)'}`,
      }}
    >
      {/* The one deep card, then the accent chip — the recipe's own hierarchy,
          shrunk to 52×38. */}
      <span style={{
        position: 'absolute', right: 7, bottom: 7, width: 15, height: 15,
        borderRadius: 5, background: room.deep,
      }} />
      <span style={{
        position: 'absolute', right: 25, bottom: 7, width: 13, height: 13,
        borderRadius: 4, background: room.accent,
      }} />
    </span>
  );
};

export const AppearancePanel: React.FC<{ compact?: boolean }> = ({ compact = false }) => {
  const t = useT();
  const tokens = useThemeTokens();
  const mode = useThemeStore((s) => s.mode);
  const paletteId = useThemeStore((s) => s.paletteId);
  const setPalette = useThemeStore((s) => s.setPalette);

  const tendencyLabel = (p: Palette) => {
    if (p.tendency === 'male') return t('appearance.leaningMale');
    if (p.tendency === 'female') return t('appearance.leaningFemale');
    return t('appearance.neutral');
  };

  const originals = PALETTES.filter((p) => !p.heritage);
  const heritageRooms = PALETTES.filter((p) => p.heritage);

  const renderRoom = (p: Palette) => {
    const active = p.id === paletteId;
    return (
      <button
        key={p.id}
        type="button"
        data-testid={`palette-${p.id}`}
        aria-pressed={active}
        onClick={() => setPalette(p.id)}
        style={{
          display: 'flex', alignItems: 'center', gap: 12,
          padding: '10px 12px', textAlign: 'left', cursor: 'pointer',
          borderRadius: 14,
          border: `1px solid ${
            active
              ? `color-mix(in srgb, ${tokens.brand} 55%, transparent)`
              : tokens.border
          }`,
          background: active
            ? `color-mix(in srgb, ${tokens.brand} 10%, transparent)`
            : 'transparent',
          // The selected room gets the same whisper of light the rail's
          // capsules use — one glow language across the whole app, so a
          // "you are here" reads the same in a drawer and in a menu.
          boxShadow: active
            ? `0 0 22px -8px color-mix(in srgb, ${tokens.brand} 55%, transparent)`
            : 'none',
          transition:
            'background 0.14s ease, border-color 0.14s ease, box-shadow 0.2s ease',
        }}
      >
        <PaletteSwatch palette={p} mode={mode} />
        <span style={{ flex: 1, minWidth: 0 }}>
          <span style={{
            display: 'flex', alignItems: 'baseline', gap: 6,
            color: tokens.labelPrimary, fontSize: 13,
            fontWeight: active ? 600 : 500,
          }}>
            {p.zh}
            <span style={{
              color: tokens.labelTertiary, fontSize: 11, fontWeight: 400,
            }}>
              {p.en}
            </span>
          </span>
          <span style={{
            display: 'block', marginTop: 2, fontSize: 11.5, lineHeight: 1.5,
            color: tokens.labelTertiary,
          }}>
            {p.blurbZh}
          </span>
        </span>
        <span style={{
          flex: '0 0 auto', fontSize: 11, padding: '2px 7px',
          borderRadius: 999, whiteSpace: 'nowrap',
          color: tokens.labelSecondary,
          background: tokens.bgLay2,
          border: `1px solid ${tokens.border}`,
        }}>
          {tendencyLabel(p)}
        </span>
        <span style={{
          flex: '0 0 16px', width: 16, color: tokens.brand,
          opacity: active ? 1 : 0,
        }}>
          <CheckOutlined />
        </span>
      </button>
    );
  };

  return (
    <div data-testid="appearance-panel" style={{ paddingTop: compact ? 2 : 4 }}>
      <div style={{
        fontSize: 12, lineHeight: 1.65, color: tokens.labelTertiary,
        marginBottom: compact ? 10 : 14,
      }}>
        {t('appearance.hint')}
      </div>
      <div style={{ display: 'grid', gap: 8 }}>
        {originals.map(renderRoom)}
      </div>
      {heritageRooms.length > 0 && (
        <>
          <div
            data-testid="heritage-heading"
            style={{
              marginTop: 8, fontSize: 11, letterSpacing: '0.02em',
              color: tokens.labelTertiary,
            }}
          >
            {t('appearance.heritageHeading')}
          </div>
          <div style={{ display: 'grid', gap: 8 }}>
            {heritageRooms.map(renderRoom)}
          </div>
        </>
      )}
      <div style={{
        marginTop: 14, fontSize: 11.5, lineHeight: 1.6, color: tokens.labelTertiary,
      }}>
        {t('appearance.modeNote')}
      </div>
    </div>
  );
};

export default AppearancePanel;
