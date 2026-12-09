/**
 * PageShell — the one page container.
 *
 * Before this existed, six pages each invented their own rhythm:
 *
 *   Dashboard   <div>                                    → 0px padding, title flush to the sidebar
 *   Tasks       <div>                                    → 0px padding
 *   Artifacts   <div>                                    → 0px padding
 *   Tools       padding 24/16, max 1100, centered
 *   Marketplace padding 20/24/40, max 1080, centered
 *   History     padding 24, max 1200, centered
 *
 * So moving between pages meant re-finding the left edge every time. Every
 * content page now goes through here: same padding, same max width, same
 * alignment (left, not centered — with a docked sidebar a centred island reads
 * as a floating card and wastes the column on wide screens).
 *
 * Pages own their own headings; this is layout only.
 */
import React from 'react';
import { LAYOUT } from '../styles/theme';

export interface PageShellProps {
  children: React.ReactNode;
  /** Content column width cap. Defaults to the standard page width. */
  maxWidth?: number;
  /** Preserve a page's existing `data-testid` on the container. */
  testId?: string;
  /** Extra styles merged onto the container (rare — prefer the props above). */
  style?: React.CSSProperties;
}

const PageShell: React.FC<PageShellProps> = ({
  children,
  maxWidth = LAYOUT.pageMaxWidth,
  testId,
  style,
}) => (
  <div
    data-testid={testId}
    data-page-shell=""
    style={{
      // `box-sizing` matters: without it the 24px padding is *added* to the
      // max-width, and a 960 page inside a 960 column overflows by 48px.
      boxSizing: 'border-box',
      width: '100%',
      maxWidth,
      padding: `${LAYOUT.pagePadding}px ${LAYOUT.pagePadding}px 32px`,
      // Left-aligned on purpose: the sidebar already anchors the eye, and a
      // centred column leaves a dead gutter on the right that reads as a bug.
      marginInline: 0,
      minWidth: 0,
      ...style,
    }}
  >
    {children}
  </div>
);

export default PageShell;
