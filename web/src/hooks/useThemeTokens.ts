/**
 * useThemeTokens — read the current room's design tokens.
 *
 * Subscribes to both axes of the theme store: the mode (light/dark, which
 * follows the OS) and the room (one of the five palettes). Missing the second
 * one is silent and total — every component would keep the default copper
 * while the backdrop changed, so the app would look brown-on-blue.
 *
 * The result is memoised: `tokensFor` returns the frozen constant for the
 * default room but builds a fresh object for the other four, and a new object
 * identity on every render would re-run every effect that keys on it.
 */
import React from 'react';
import { useThemeStore } from '../stores/themeStore';
import { tokensFor, type ThemeTokens } from '../styles/theme';

export function useThemeTokens(): ThemeTokens {
  const mode = useThemeStore((s) => s.mode);
  const paletteId = useThemeStore((s) => s.paletteId);
  return React.useMemo(
    () => tokensFor(mode, paletteId),
    [mode, paletteId],
  );
}
