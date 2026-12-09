/**
 * main.tsx — React entry.
 *
 * The theme is owned by `useThemeStore` (Zustand). We wrap the app
 * in `ConfigProvider` and pick the right AntD algorithm per mode.
 * The CSS body class is also toggled so the `prefers-color-scheme`
 * media query and any global styles in App.css react correctly.
 *
 * i18n: `<I18nProvider>` wraps everything and drives AntD's own locale
 * (date pickers, pagination, empty states) through `ConfigProvider`.
 */
import React from 'react';
import ReactDOM from 'react-dom/client';
import { BrowserRouter } from 'react-router-dom';
import { ConfigProvider, theme, App as AntdApp } from 'antd';

import App from './App';
import { I18nProvider, useI18n } from './i18n';
import { useThemeStore } from './stores/themeStore';
import WallpaperLayer from './components/WallpaperLayer';
import { toAntdTokens, tokensFor } from './styles/theme';
import { getPalette, roomFor } from './styles/palettes';
import './App.css';
import './styles/glass.css';
import './styles/glass-kit.css';

const RootShell: React.FC = () => {
  // Subscribe to the theme store so ConfigProvider re-renders when the OS
  // flips between light and dark. (AntD doesn't pick up token changes
  // otherwise.)
  const mode = useThemeStore((s) => s.mode);
  // The room is the second axis: same glass, different light.
  const paletteId = useThemeStore((s) => s.paletteId);
  // Language: re-render on switch so AntD's locale flips too.
  // Language drives AntD's locale *and* its direction (RTL locales mirror
  // dropdowns, Select arrows and Modal controls).
  const { antdLocale, dir } = useI18n();
  // Memoised: `tokensFor` returns the frozen LIGHT/DARK object for the default
  // room but builds a new one for the others, and the effects below key on it.
  const tokens = React.useMemo(
    () => tokensFor(mode, paletteId),
    [mode, paletteId],
  );
  const room = React.useMemo(
    () => roomFor(getPalette(paletteId), mode),
    [mode, paletteId],
  );
  // Apply the body class so our App.css can flip a few things.
  React.useEffect(() => {
    document.body.dataset.theme = mode;
    document.body.style.background = tokens.bgBase;
    document.body.style.color = tokens.labelPrimary;
  }, [mode, tokens.bgBase, tokens.labelPrimary]);

  // Mirror the palette onto <html> as custom properties: styles/glass.css
  // reads them for every translucent surface, so a token change repaints the
  // whole window at once instead of per component.
  React.useEffect(() => {
    const root = document.documentElement;
    root.dataset.surface = 'glass';
    // `data-theme` has to live on <html> as well as <body>: glass.css keys its
    // dark recipes on `[data-theme='dark'][data-surface='glass']`, and only
    // <html> carries `data-surface`. With the attribute on <body> alone those
    // selectors could never match, so dark mode silently kept the daylight
    // shadows. <body> keeps its copy because App.css scrollbar rules read it.
    root.dataset.theme = mode;
    const s = root.style;
    s.setProperty('--kc-bg', tokens.bgBase);
    s.setProperty('--kc-elevated', tokens.bgElevated);
    s.setProperty('--kc-lay1', tokens.bgLay1);
    s.setProperty('--kc-lay2', tokens.bgLay2);
    s.setProperty('--kc-menu', tokens.bgMenu);
    s.setProperty('--kc-text', tokens.labelPrimary);
    s.setProperty('--kc-accent', tokens.brand);
    s.setProperty('--kc-accent-fill', tokens.brandFill);    s.setProperty('--kc-border', tokens.border);
    s.setProperty('--kc-border-strong', tokens.borderStrong);
    s.setProperty('--kc-radius', String(tokens.radius ?? 12));
    s.setProperty('--kc-font', tokens.fontFamily ?? '');
    // Room-derived colours. glass.css reads these instead of hardcoding its
    // accents, so switching the room re-lights every pane in one pass. The
    // panes' corner light is neutral white on purpose: a per-room tint there
    // repainted the colour as four large soft blobs.
    s.setProperty('--kc-deep', room.deep);
    s.setProperty('--kc-chart-a', room.chart[0]);
    s.setProperty('--kc-chart-b', room.chart[1]);
    s.setProperty('--kc-room-base', room.base);
    // Two accents, on purpose: `--kc-accent` is the decorative copper (chips,
    // dots, rings) and `--kc-accent-text` is the same hue darkened for 13px
    // text. Selected menu rows read the second one.
    s.setProperty('--kc-accent-text', room.accentText);
    // The *decorative* accent: `brand` has already been darkened for 13px text,
    // which is right for a label but muddy as a wash — a 30% fill of it reads
    // as brown fog instead of light. Fills, rings and the dock's lit item take
    // this brighter one, so a capsule can glow without the label going soft.
    s.setProperty('--kc-accent-deco', room.accent);
  }, [tokens, room, mode]);
  return (
    <>
      {/* The global background image, pinned behind the entire app. Rendered
          outside ConfigProvider because it is a pure backdrop div, not antd. */}
      <WallpaperLayer />
      <ConfigProvider
        locale={antdLocale}
        direction={dir}
        theme={{
          algorithm: mode === 'dark' ? theme.darkAlgorithm : theme.defaultAlgorithm,
          token: toAntdTokens(tokens),
        }}
      >
        <AntdApp>
          <BrowserRouter
            future={{ v7_startTransition: true, v7_relativeSplatPath: true }}>
            <App />
          </BrowserRouter>
        </AntdApp>
      </ConfigProvider>
    </>
  );
};

ReactDOM.createRoot(document.getElementById('root')!).render(
  <React.StrictMode>
    <I18nProvider>
      <RootShell />
    </I18nProvider>
  </React.StrictMode>,
);
