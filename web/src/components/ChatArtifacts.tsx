/**
 * ChatArtifacts — the delivery list for the files an agent turn produced.
 *
 * Where this sits: `ChatThread`'s `AssistantBubble` renders
 * `<ChatArtifacts artifacts={message.metadata.artifacts} />` under the reply
 * text. `Chat.tsx` also writes the same array onto the message it appends from
 * the `POST /chat` response, so the list shows the moment the turn returns and
 * is still there after a refresh (the history carries `metadata.artifacts`).
 *
 * It is a LIST, not a pile of cards: a heading ("交付清单 · N 个文件"), one row
 * per file, and — because "where did it actually go?" is the next question —
 * every row can open its containing folder in the OS file manager
 * (``POST /{id}/artifacts/reveal``; the browser cannot do that itself). The
 * heading carries the same action for the whole delivery.
 *
 * Visual language is the thread's own: the same border / neutral tokens, so it
 * reads as part of the conversation in both the dark and the light theme.
 */
import React, { useMemo, useState } from 'react';
import { Button } from 'antd';
import {
  FileOutlined, DownloadOutlined, EyeOutlined, LoadingOutlined,
  FolderOpenOutlined, ContainerOutlined,
} from '@ant-design/icons';

import api from '../api/client';
import { useThemeTokens } from '../hooks/useThemeTokens';
import { useT } from '../i18n';
import { useChatStore } from '../stores/chatStore';
import { MONO_STACK } from '../utils/markdown';
import {
  normalizeArtifacts, artifactDownloadUrl, isPreviewable,
  type ChatArtifact,
} from '../utils/artifacts';
import {
  reviewArtifacts, reviewedCount, canReviewDelivery,
  type ReviewedArtifact,
} from '../lib/deliveryReview';

/** The preview is a glance, not a reader: clip it to keep the thread light. */
const PREVIEW_MAX_CHARS = 20000;

/** `2.0 KB` — same scale as the composer's attachment chips. */
function humanSize(n: number): string {
  const val = Number(n) || 0;
  if (val < 1024) return `${val} B`;
  if (val < 1024 * 1024) return `${(val / 1024).toFixed(1)} KB`;
  if (val < 1024 * 1024 * 1024) return `${(val / (1024 * 1024)).toFixed(1)} MB`;
  return `${(val / (1024 * 1024 * 1024)).toFixed(1)} GB`;
}

/**
 * Ask the backend to show a file in the OS file manager.
 *
 * Returns the error text on failure (the row prints it) and null on success.
 * Throwing would take the whole thread down for a convenience action; a
 * silent catch would leave the user clicking a dead button — hence a return
 * value.
 */
async function revealInFolder(projectId: string, path: string): Promise<string | null> {
  if (!projectId) return 'no project';
  try {
    await api.post(
      `/projects/${encodeURIComponent(projectId)}/artifacts/reveal`,
      null,
      { params: { path } },
    );
    return null;
  } catch (e: any) {
    const detail = e?.response?.data?.detail;
    return typeof detail === 'string' && detail.trim()
      ? detail
      : (e?.message || 'failed');
  }
}

const ChatArtifacts: React.FC<{ artifacts?: unknown; outcome?: unknown }> = (
  { artifacts, outcome },
) => {
  const tokens = useThemeTokens();
  const t = useT();
  // The endpoints are project-scoped and the list needs its id. Read from the
  // store (the same way the Ask banner does) so a bubble does not have to be
  // threaded a projectId through the whole thread.
  const projectId = useChatStore((s) => s.currentProject?.id || '');
  const items = useMemo(() => normalizeArtifacts(artifacts), [artifacts]);

  // Nothing produced (or nothing usable arrived): render nothing at all.
  if (items.length === 0) return null;
  // A turn that spent its budget or answered nothing is not a delivery. A
  // "已交付 N 项" card under it would package unfinished work as done.
  if (!canReviewDelivery(outcome)) return null;

  const reviewed = reviewArtifacts(items);
  const good = reviewedCount(reviewed);
  const pending = reviewed.length - good;

  return (
    <div
      data-testid="chat-artifacts"
      style={{
        marginTop: 8,
        border: `1px solid ${tokens.border}`,
        borderRadius: 12,
        background: tokens.bgLay1,
        overflow: 'hidden',
      }}
    >
      <div
        data-testid="chat-artifacts-header"
        style={{
          display: 'flex', alignItems: 'center', gap: 8,
          padding: '6px 9px',
          background: tokens.toolBubble,
          borderBottom: `1px solid ${tokens.border}`,
        }}
      >
        <ContainerOutlined style={{ fontSize: 12, color: tokens.labelTertiary }} />
        <span
          data-testid="chat-artifacts-title"
          style={{ fontSize: 12, fontWeight: 600, color: tokens.labelSecondary }}
        >
          {/* One string, count included: every locale already translates this
              key, and a heading spliced from two halves breaks word order in
              most of them. */}
          {t('chat.artifacts.title', { n: items.length })}
        </span>
        <span
          data-testid="chat-artifacts-review-summary"
          style={{ fontSize: 11, color: pending > 0 ? tokens.warning : tokens.labelTertiary }}
        >
          {t('chat.artifacts.reviewSummary', { done: good, total: reviewed.length })}
        </span>
        {projectId ? (
          <span style={{ marginInlineStart: 'auto' }}>
            <RevealButton
              testId="chat-artifacts-reveal-all"
              projectId={projectId}
              path={items[0].path}
              label={t('chat.artifacts.openFolder')}
              compact={false}
            />
          </span>
        ) : null}
      </div>
      {reviewed.map((a, i) => (
        <ArtifactRow
          key={`${a.path}-${i}`}
          artifact={a}
          projectId={projectId}
          first={i === 0}
        />
      ))}
      <div
        data-testid="chat-artifacts-actions"
        style={{
          display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap',
          padding: '6px 9px', borderTop: `1px solid ${tokens.border}`,
          background: tokens.toolBubble,
        }}
      >
        {reviewed.some((a) => a.review === 'empty') && (
          <span data-testid="chat-artifacts-pending-hint"
                style={{ fontSize: 11, color: tokens.warning }}>
            {t('chat.artifacts.emptyHint', { n: pending })}
          </span>
        )}
        <span style={{ marginInlineStart: 'auto', display: 'inline-flex', gap: 8 }}>
          {projectId && (
            <button
              type="button"
              data-testid="chat-artifacts-copy-all"
              onClick={() => {
                void navigator.clipboard?.writeText(
                  reviewed.map((a) => a.path).join('\n'),
                );
              }}
              style={{
                padding: '2px 8px', borderRadius: 12, fontSize: 11,
                color: tokens.labelSecondary, background: tokens.bgLay2,
                border: `1px solid ${tokens.border}`, cursor: 'pointer',
              }}
            >
              {t('chat.artifacts.copyAll')}
            </button>
          )}
        </span>
      </div>
    </div>
  );
};

export default ChatArtifacts;

// ------------------------------------------------------------------ reveal

/**
 * "Open the folder" as a button. It owns its own pending / failed state so a
 * failed reveal cannot take the row (or the thread) with it.
 */
const RevealButton: React.FC<{
  testId: string;
  projectId: string;
  path: string;
  label: string;
  /** `true` in a row: icon only. `false` in the header: icon + word. */
  compact: boolean;
  onError?: (text: string | null) => void;
}> = ({ testId, projectId, path, label, compact, onError }) => {
  const tokens = useThemeTokens();
  const [busy, setBusy] = useState(false);

  const run = async () => {
    setBusy(true);
    const err = await revealInFolder(projectId, path);
    setBusy(false);
    onError?.(err);
  };

  if (!compact) {
    return (
      <button
        type="button"
        data-testid={testId}
        title={label}
        onClick={() => { void run(); }}
        disabled={busy}
        style={{
          display: 'inline-flex', alignItems: 'center', gap: 4,
          padding: '2px 8px', borderRadius: 12,
          background: tokens.bgLay2, color: tokens.labelSecondary,
          border: `1px solid ${tokens.border}`,
          fontSize: 12, cursor: busy ? 'default' : 'pointer',
          whiteSpace: 'nowrap',
        }}
      >
        <FolderOpenOutlined style={{ fontSize: 12 }} />
        {label}
      </button>
    );
  }

  return (
    <Button
      type="text"
      size="small"
      data-testid={testId}
      icon={busy ? <LoadingOutlined spin /> : <FolderOpenOutlined />}
      onClick={() => { void run(); }}
      aria-label={label}
      title={label}
      style={{ color: tokens.labelTertiary, fontSize: 12 }}
    />
  );
};

// -------------------------------------------------------------------- row

const ArtifactRow: React.FC<{
  artifact: ReviewedArtifact;
  /** Empty when no project is selected: the row still shows, without actions. */
  projectId: string;
  first: boolean;
}> = ({ artifact, projectId, first }) => {
  const tokens = useThemeTokens();
  const t = useT();
  const [open, setOpen] = useState(false);
  const [body, setBody] = useState('');
  const [state, setState] = useState<'idle' | 'loading' | 'ready' | 'error'>('idle');
  const [revealError, setRevealError] = useState<string | null>(null);
  const previewable = isPreviewable(artifact);
  const url = projectId ? artifactDownloadUrl(projectId, artifact.path) : '';
  const isEmpty = artifact.review === 'empty';

  const toggle = async () => {
    if (open) {
      setOpen(false);
      return;
    }
    setOpen(true);
    if (state === 'ready' || state === 'loading') return;
    setState('loading');
    try {
      const r = await api.get<string>(
        `/projects/${encodeURIComponent(projectId)}/artifacts/download`,
        {
          params: { path: artifact.path },
          responseType: 'text',
          // The file is not necessarily JSON — hand axios the raw text.
          transformResponse: [(d: unknown) => d],
        },
      );
      setBody(typeof r.data === 'string' ? r.data : String(r.data ?? ''));
      setState('ready');
    } catch {
      // A preview is a convenience; the download link above is the contract.
      // Fail into a short hint, never an error toast or a thrown render.
      setBody('');
      setState('error');
    }
  };

  return (
    <div
      data-testid="chat-artifact"
      data-path={artifact.path}
      style={{
        padding: '6px 9px',
        borderInlineStart: `3px solid ${tokens.coderAccent ?? tokens.brand}`,
        borderTop: first ? 'none' : `1px solid ${tokens.border}`,
        background: tokens.bgLay1,
        fontSize: 12,
        minWidth: 0,
      }}
    >
      <div style={{ display: 'flex', alignItems: 'center', gap: 6, minWidth: 0 }}>
        <FileOutlined style={{ fontSize: 12, color: tokens.labelTertiary, flexShrink: 0 }} />
        <span
          data-testid="chat-artifact-name"
          title={artifact.path}
          style={{
            fontWeight: 600, color: tokens.labelPrimary, minWidth: 0,
            overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap',
          }}
        >
          {artifact.name}
        </span>
        <span
          data-testid="chat-artifact-size"
          style={{ color: tokens.labelTertiary, flexShrink: 0 }}
        >
          {humanSize(artifact.size)}
        </span>
        <span
          data-testid="chat-artifact-review"
          data-review={artifact.review}
          title={isEmpty ? t('chat.artifacts.emptyFileTitle') : t('chat.artifacts.presentTitle')}
          style={{
            fontSize: 10, flexShrink: 0, padding: '1px 6px', borderRadius: 10,
            color: isEmpty ? tokens.warning : tokens.success,
            background: tokens.toolBubble,
            border: `1px solid ${isEmpty ? tokens.warning : tokens.border}`,
          }}
        >
          {isEmpty ? t('chat.artifacts.emptyFile') : t('chat.artifacts.present')}
        </span>
        <span style={{ marginInlineStart: 'auto', display: 'inline-flex',
                       alignItems: 'center', gap: 4, flexShrink: 0 }}>
          {projectId && (
            <RevealButton
              testId="chat-artifact-reveal"
              projectId={projectId}
              path={artifact.path}
              label={t('chat.artifacts.openFolderName', { name: artifact.name })}
              compact
              onError={setRevealError}
            />
          )}
          {previewable && (
            <Button
              type="text"
              size="small"
              data-testid="chat-artifact-preview"
              icon={<EyeOutlined />}
              onClick={() => { void toggle(); }}
              aria-label={open ? t('chat.artifacts.hidePreview') : t('chat.artifacts.preview')}
              style={{ color: tokens.labelTertiary, fontSize: 12 }}
            >
              {open ? t('chat.artifacts.hidePreview') : t('chat.artifacts.preview')}
            </Button>
          )}
          {url && (
            <a
              data-testid="chat-artifact-download"
              href={url}
              download={artifact.name}
              aria-label={t('chat.artifacts.downloadName', { name: artifact.name })}
              style={{
                display: 'inline-flex', alignItems: 'center', gap: 4,
                padding: '2px 8px', borderRadius: 12,
                background: tokens.bgLay2, color: tokens.labelSecondary,
                border: `1px solid ${tokens.border}`,
                fontSize: 12, textDecoration: 'none', whiteSpace: 'nowrap',
              }}
            >
              <DownloadOutlined style={{ fontSize: 12 }} />
              {t('chat.artifacts.download')}
            </a>
          )}
        </span>
      </div>

      {revealError && (
        <div
          data-testid="chat-artifact-reveal-error"
          style={{ marginTop: 4, fontSize: 12, color: tokens.warning }}
        >
          {t('chat.artifacts.openFolderFailed')}
        </div>
      )}

      {open && (
        <div data-testid="chat-artifact-preview-body" style={{ marginTop: 6 }}>
          {state === 'loading' && (
            <span style={{ color: tokens.labelTertiary, fontSize: 12 }}>
              <LoadingOutlined spin style={{ marginInlineEnd: 6 }} />
              {t('chat.artifacts.previewLoading')}
            </span>
          )}
          {state === 'error' && (
            <span
              data-testid="chat-artifact-preview-error"
              style={{ color: tokens.labelTertiary, fontSize: 12 }}
            >
              {t('chat.artifacts.previewFailed')}
            </span>
          )}
          {state === 'ready' && (
            <pre
              data-testid="chat-artifact-preview-text"
              style={{
                margin: 0, padding: '6px 8px', borderRadius: 8,
                background: tokens.toolBubble, color: tokens.labelSecondary,
                fontSize: 12, lineHeight: 1.5, fontFamily: MONO_STACK,
                whiteSpace: 'pre-wrap', wordBreak: 'break-word',
                maxHeight: 240, overflow: 'auto',
              }}
            >
              {body.length > PREVIEW_MAX_CHARS
                ? `${body.slice(0, PREVIEW_MAX_CHARS)}…`
                : body}
            </pre>
          )}
        </div>
      )}
    </div>
  );
};
