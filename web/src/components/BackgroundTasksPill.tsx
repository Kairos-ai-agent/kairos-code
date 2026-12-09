/**
 * BackgroundTasksPill — the compact "N 个后台任务运行中" chip above the composer.
 *
 * Why a pill and not a strip: a durable task keeps running when you switch
 * project or open another session, so its progress must not cost the thread any
 * vertical space. This is a status light with a hook — click it to see what is
 * actually running, to stop what you no longer want, and to resume one that
 * paused. Dropping *cancels* the task server-side: a task you cannot see is a
 * task that keeps spending tokens, so "remove" has to mean stop, not hide.
 *
 * It is also the only surface that lists background work now that the full-width
 * status strip is gone, which is why `paused` rows live here: without them a
 * task that stopped to ask for the user would be unreachable.
 *
 * `failed` rows are here for the same reason. A turn that died at step 26 is 26
 * steps of work, and before this it existed nowhere the user could act on it —
 * not the pill, not the thread. Network drops no longer produce this state at
 * all (they pause and retry), so a failed row now means a real verdict, and it
 * stays reachable for a few hours instead of being silently reaped.
 *
 * Deliberately dumb: no transport here, the Chat page owns the list and the
 * cancel/resume calls.
 */
import React, { useEffect, useLayoutEffect, useRef, useState } from 'react';
import { Button, Tooltip } from 'antd';
import { ClockCircleOutlined, CloseOutlined } from '@ant-design/icons';

import { useT } from '../i18n';
import { toolLabel } from '../lib/toolLabels';
import { useThemeTokens } from '../hooks/useThemeTokens';
import { shortDuration, getRuntimeThresholds, loadRuntimeThresholds }
  from '../utils/duration';
import type { ChatTask } from '../api/client';

interface Props {
  /** Live + paused + recently failed tasks, across projects. */
  tasks: ChatTask[];
  onCancel: (task: ChatTask) => void | Promise<void>;
  onResume: (task: ChatTask) => void | Promise<void>;
  /**
   * Reports the panel's open state and its measured height.
   *
   * The panel opens DOWNWARD — below the pill, which sits directly on top of
   * the composer. The only way that direction can avoid covering the text box
   * is for everything above the composer to slide up by exactly the panel's
   * height, and only the page (which owns that column) can do the sliding.
   * The height is measured rather than assumed because a row grows a progress
   * line or a usage line while the panel is open.
   */
  onOpenChange?: (open: boolean, panelHeight: number) => void;
}

/** Long enough to recognize the request, short enough to fit one row. */
const NAME_MAX = 30;

/**
 * Distance between the pill's bottom edge and the panel's top edge. The page
 * adds this to the panel height when it lifts the column, so the panel's own
 * bottom edge lands exactly on the pill's original bottom edge — the text box
 * never moves and never gets covered.
 */
export const BG_TASKS_PANEL_GAP = 6;

/**
 * How far the column above the composer must lift for a panel this tall.
 *
 * Zero when the panel is closed, when nothing is listed (the pill itself is
 * gone), or before the first measurement — lifting by the bare gap would nudge
 * the transcript for no reason. Exported and pure so the rule is testable
 * without rendering the whole page.
 */
export const columnLiftFor = (
  taskCount: number, open: boolean, height: number,
): number => (taskCount > 0 && open && height > 0
  ? height + BG_TASKS_PANEL_GAP
  : 0);

/**
 * The panel drops out of the pill: mounted 8px high, settled at rest.
 *
 * A CSS transition cannot do this on mount (there is no previous state to
 * transition from), and rc-motion is not worth pulling in for one element.
 * Reduced motion drops the travel and keeps the fade, so the panel still
 * appears without anything sliding.
 */
const DROP_KEYFRAMES = `
@keyframes kc-bg-tasks-drop {
  from { opacity: 0; transform: translateY(-8px); }
  to   { opacity: 1; transform: translateY(0); }
}
@media (prefers-reduced-motion: reduce) {
  [data-testid="bg-tasks-panel"] {
    animation: kc-bg-tasks-fade 120ms ease-out !important;
  }
}
@keyframes kc-bg-tasks-fade {
  from { opacity: 0; }
  to   { opacity: 1; }
}`;

const shortName = (task: ChatTask, fallback: string): string => {
  const first = String(task.message || '').split('\n')[0].trim();
  if (!first) return fallback;
  return first.length > NAME_MAX ? `${first.slice(0, NAME_MAX)}…` : first;
};

type RowState = 'live' | 'paused' | 'failed';

/**
 * Cumulative spend, kept language-neutral on purpose: "$0.42 · 12.4k tokens"
 * needs no locale key and reads the same beside a Chinese or English row.
 * This is accounting only — the backend deliberately has no automatic cap.
 */
const usageLine = (usage?: ChatTask['usage']): string => {
  if (!usage) return '';
  const usd = Number(usage.cost_usd || 0);
  const tokens = Number(usage.tokens || 0);
  if (!Number.isFinite(usd) || !Number.isFinite(tokens)) return '';
  if (usd <= 0 && tokens <= 0) return '';
  const tok = tokens >= 1000 ? `${(tokens / 1000).toFixed(1)}k` : String(tokens);
  return `$${usd.toFixed(2)} · ${tok} tokens`;
};

/**
 * Three states, not two: a task that is waiting for the user and a task that
 * died are both "not running", but only one of them is still holding its
 * place in the list as a decision the user can make.
 */
const rowState = (task: ChatTask): RowState =>
  task.status === 'queued' || task.status === 'running'
    ? 'live'
    : task.status === 'failed' ? 'failed' : 'paused';

/**
 * Why a task is sitting there instead of running. Without it "paused" reads as
 * a bug ("it just stopped"), when in fact the usual cause is the app being
 * restarted while the turn was running — which the backend now recovers from
 * by itself.
 */
const reasonKey = (task: ChatTask): string => {
  if (task.status === 'failed') {
    // A bad key / model / URL is not a transient failure: retrying it blindly
    // just burns another call. Say what the user actually has to do.
    return task.failure_action === 'manual'
      ? 'chat.page.bgTaskReasonManual'
      : 'chat.page.bgTaskReasonFailed';
  }
  if (task.status !== 'paused') return '';
  switch (task.reason) {
    case 'restart':
      return task.auto_resume_pending
        ? 'chat.page.bgTaskReasonRestart'
        : 'chat.page.bgTaskReasonRestartIdle';
    case 'network':
      // A silent provider and a dropped socket share the "network" bucket for
      // retrying, but not for reading: "连接中断" would send the user looking
      // at their own network when the model simply never answered.
      if (task.failure_kind === 'timeout') {
        return task.auto_resume_pending
          ? 'chat.page.bgTaskReasonStalled'
          : 'chat.page.bgTaskReasonStalledIdle';
      }
      return task.auto_resume_pending
        ? 'chat.page.bgTaskReasonNetwork'
        : 'chat.page.bgTaskReasonNetworkIdle';
    case 'timeout':
      // The whole-turn budget ran out: the provider is alive but too slow
      // for the budget. Same reading as a stalled network call.
      return task.auto_resume_pending
        ? 'chat.page.bgTaskReasonStalled'
        : 'chat.page.bgTaskReasonStalledIdle';
    case 'idle':
      return 'chat.page.bgTaskReasonIdle';
    case 'user':
      return 'chat.page.bgTaskReasonUser';
    default:
      return '';
  }
};

const dotColor = (state: RowState, tokens: ReturnType<typeof useThemeTokens>) =>
  state === 'live' ? tokens.success
    : state === 'failed' ? tokens.danger : tokens.warning;

const BackgroundTasksPill: React.FC<Props> = ({
  tasks, onCancel, onResume, onOpenChange,
}) => {
  const t = useT();
  const tokens = useThemeTokens();
  const [hover, setHover] = useState(false);
  const [open, setOpen] = useState(false);
  const wrapRef = useRef<HTMLDivElement>(null);
  const pillRef = useRef<HTMLButtonElement>(null);
  const panelRef = useRef<HTMLDivElement>(null);
  // D-6: warm the shared runtime-status cache so the build fingerprint is
  // available to the diagnostic title. No state is set here — a slow or
  // missing backend must never schedule an extra render or throw.
  useEffect(() => { void loadRuntimeThresholds(); }, []);

  // A panel over an empty list is a dead surface: the last row can be
  // cancelled from inside it, so closing itself is a real transition.
  useEffect(() => {
    if (!tasks.length) setOpen(false);
  }, [tasks.length]);

  // Read the callback through a ref so the measuring effect below depends on
  // `open` alone. A parent that passes an inline arrow would otherwise give
  // the effect a new dependency every render — and since the effect calls back
  // into that parent's state, that is a render loop, not a theory.
  const onOpenChangeRef = useRef(onOpenChange);
  useLayoutEffect(() => { onOpenChangeRef.current = onOpenChange; }, [onOpenChange]);

  // Hand the page the exact height to lift by, and keep it current: a live row
  // gains and loses its progress line, and a resume turns a paused row into a
  // running one. A stale number would either leave a gap under the panel or
  // push the panel down over the composer — the two failures this whole
  // arrangement exists to avoid.
  useLayoutEffect(() => {
    if (!open) {
      onOpenChangeRef.current?.(false, 0);
      return;
    }
    const el = panelRef.current;
    if (!el) return;
    const report = () => onOpenChangeRef.current?.(true, el.offsetHeight);
    report();
    if (typeof ResizeObserver === 'undefined') return;
    const observer = new ResizeObserver(report);
    observer.observe(el);
    return () => {
      observer.disconnect();
      // Closing (or unmounting because the last task went away) must put the
      // column back where it was; without this the page keeps a stale lift.
      onOpenChangeRef.current?.(false, 0);
    };
  }, [open]);

  // Both dismissals the platform expects: a click anywhere outside (including
  // the thread behind the panel) and Esc. `mousedown` rather than `click` so
  // the panel is gone before the thing you clicked reacts — with `click` the
  // first click on a button behind it would both close the panel and fire the
  // button, which is never what the user meant.
  useEffect(() => {
    if (!open) return;
    const onPointerDown = (event: MouseEvent) => {
      if (wrapRef.current?.contains(event.target as Node)) return;
      setOpen(false);
    };
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key !== 'Escape') return;
      setOpen(false);
      pillRef.current?.focus();
    };
    document.addEventListener('mousedown', onPointerDown);
    document.addEventListener('keydown', onKeyDown);
    return () => {
      document.removeEventListener('mousedown', onPointerDown);
      document.removeEventListener('keydown', onKeyDown);
    };
  }, [open]);

  if (!tasks.length) return null;

  const liveCount = tasks.filter((task) => rowState(task) === 'live').length;
  const failedCount = tasks.filter((task) => rowState(task) === 'failed').length;
  const pausedCount = tasks.length - liveCount - failedCount;

  // Two truths, one label: "running" is the headline only while something is.
  // With nothing live but something paused, saying "1 running" would be a lie
  // and saying nothing would hide work that is waiting on the user.
  const label = liveCount > 0
    ? t(liveCount === 1
      ? 'chat.page.bgTasksRunning'
      : 'chat.page.bgTasksRunningMany').replace('{count}', String(liveCount))
    : pausedCount > 0
      ? t('chat.page.bgTasksPaused').replace('{count}', String(pausedCount))
      : t('chat.page.bgTasksFailed').replace('{count}', String(failedCount));

  // D-6: the pill is the one always-available diagnostic surface, so carry
  // the build id in its tooltip. Fall back to the plain label when the runtime
  // status was never readable (offline / older backend).
  const buildId = getRuntimeThresholds().build_id;
  const diagTitle = buildId ? `build ${buildId}` : label;

  const list = (
    <div style={{
      minWidth: 296,       maxWidth: 368,
      // The height cap lives on the panel, not here: a scroller inside a
      // scroller makes the wheel ambiguous (whichever element the pointer
      // happens to be over wins). One bound, one scrollbar.
    }} data-testid="bg-tasks-list">
      <div style={{
        fontSize: 11, letterSpacing: 0.4, color: tokens.labelTertiary,
        padding: '2px 4px 6px',
      }}>
        {t('chat.page.bgTasksTitle')}
      </div>
      {tasks.map((task) => {
        const name = shortName(task, t('chat.page.bgTaskUntitled'));
        const state = rowState(task);
        const reason = reasonKey(task);
        return (
          <div
            key={task.id}
            data-testid="bg-task-row"
            data-task-id={task.id}
            data-status={task.status}
            style={{
              display: 'flex', alignItems: 'center', gap: 8,
              padding: '6px 4px',
            }}
          >
            <span aria-hidden style={{
              flex: '0 0 auto', width: 6, height: 6, borderRadius: '50%',
              background: dotColor(state, tokens),
            }} />
            <div style={{ flex: 1, minWidth: 0 }}>
              <div
                title={String(task.message || '')}
                data-testid="bg-task-name"
                style={{
                  fontSize: 12,
                  color: state === 'live'
                    ? tokens.labelPrimary : tokens.labelSecondary,
                  overflow: 'hidden', textOverflow: 'ellipsis',
                  whiteSpace: 'nowrap',
                }}
              >
                {name}
              </div>
              {/* A live row says where it is, not just that it exists: "running"
                  alone cannot answer the only question a long task raises —
                  is it moving, or is it stuck at step 18? */}
              {state === 'live' && task.steps > 0 ? (
                <div
                  data-testid="bg-task-progress"
                  style={{
                    marginTop: 1, fontSize: 11, color: tokens.labelTertiary,
                    overflow: 'hidden', textOverflow: 'ellipsis',
                    whiteSpace: 'nowrap',
                  }}
                >
                  {[
                    // Lead with what it is waiting on: "step 31" is the same
                    // sentence for a healthy turn and a dead provider.
                    task.live && task.live.phase !== 'streaming'
                      ? t('chat.status.waitingModel', {
                          model: task.live.model || task.live.provider || 'model',
                          time: shortDuration(task.live.phase_s || 0),
                        })
                      : '',
                    t('chat.status.taskProgress', {
                      steps: task.steps,
                      tool: task.last_tool ? toolLabel(task.last_tool, t) : '—',
                    }),
                    task.elapsed_s > 0
                      ? t('chat.status.taskElapsed', {
                          time: shortDuration(task.elapsed_s),
                        })
                      : '',
                  ].filter(Boolean).join(' · ')}
                </div>
              ) : null}
              {usageLine(task.usage) ? (
                <div
                  data-testid="bg-task-usage"
                  style={{
                    marginTop: 1, fontSize: 11, color: tokens.labelTertiary,
                    overflow: 'hidden', textOverflow: 'ellipsis',
                    whiteSpace: 'nowrap',
                  }}
                >
                  {usageLine(task.usage)}
                </div>
              ) : null}
              {reason ? (
                <div
                  data-testid="bg-task-reason"
                  style={{
                    marginTop: 1, fontSize: 11, color: tokens.labelTertiary,
                    overflow: 'hidden', textOverflow: 'ellipsis',
                    whiteSpace: 'nowrap',
                  }}
                >
                  {t(reason)}
                </div>
              ) : null}
              {/* The post-mortem: a paused row keeps what it was waiting on,
                  frozen into its checkpoint at pause time. Without it the only
                  visible fact about a stall was the last step that finished. */}
              {state !== 'live' && task.live ? (
                <div
                  data-testid="bg-task-wait"
                  style={{
                    marginTop: 1, fontSize: 11, color: tokens.labelTertiary,
                    overflow: 'hidden', textOverflow: 'ellipsis',
                    whiteSpace: 'nowrap',
                  }}
                >
                  {t('chat.status.pausedWait', {
                    model: task.live.model || task.live.provider || 'model',
                    time: shortDuration(
                      task.live.phase_s || task.live.silent_s || 0),
                  })}
                </div>
              ) : null}
            </div>
            {task.project_name ? (
              <span style={{
                flex: '0 1 auto', maxWidth: 60, fontSize: 11,
                color: tokens.labelTertiary,
                overflow: 'hidden', textOverflow: 'ellipsis',
                whiteSpace: 'nowrap',
              }}>
                {task.project_name}
              </span>
            ) : null}
            {state !== 'live' && (
              <Button
                type="link"
                size="small"
                data-testid="bg-task-resume"
                aria-label={`${t('chat.page.taskResume')}: ${name}`}
                onClick={() => { void onResume(task); }}
                style={{
                  flex: '0 0 auto', padding: '0 4px', fontSize: 12,
                  height: 22, color: tokens.brand,
                  // The accent in this theme is near-black, so a bare link would
                  // be indistinguishable from the task name beside it.
                  textDecoration: 'underline', textUnderlineOffset: 2,
                }}
              >
                {t('chat.page.taskResume')}
              </Button>
            )}
            <Tooltip title={t('chat.page.taskCancel')} placement="left">
              <Button
                type="text"
                size="small"
                shape="circle"
                icon={<CloseOutlined style={{ fontSize: 10 }} />}
                data-testid="bg-task-remove"
                aria-label={`${t('chat.page.taskCancel')}: ${name}`}
                onClick={() => { void onCancel(task); }}
              />
            </Tooltip>
          </div>
        );
      })}
    </div>
  );

  return (
    <div ref={wrapRef} style={{ position: 'relative', display: 'inline-flex' }}>
      <style>{DROP_KEYFRAMES}</style>
      {open && (
        <div
          ref={panelRef}
          data-testid="bg-tasks-panel"
          role="dialog"
          aria-label={label}
          style={{
            position: 'absolute',
            // Opens DOWNWARD from the pill, the direction a menu under a
            // trigger is expected to go. Covering the composer is prevented by
            // the page lifting this whole column by the panel's height, not by
            // flipping the panel upward — an upward panel covered the tail of
            // the reply the user was reading.
            top: `calc(100% + ${BG_TASKS_PANEL_GAP}px)`,
            left: 0,
            zIndex: 40,
            padding: 8,
            borderRadius: 14,
            // One scroll bound for the whole panel. The list inside no longer
            // scrolls on its own: two nested scrollers make the wheel
            // ambiguous, since whichever element the pointer is over wins.
            // The cap is low enough that the lift never pushes the thread's
            // own top edge under the topbar on a short window.
            maxHeight: 'min(320px, 46vh)',
            overflowY: 'auto',
            background: tokens.bgMenu,
            border: `1px solid ${tokens.border}`,
            boxShadow: '0 18px 44px rgba(15, 28, 60, 0.24)',
            backdropFilter: 'blur(28px) saturate(180%)',
            WebkitBackdropFilter: 'blur(28px) saturate(180%)',
            animation: 'kc-bg-tasks-drop 170ms cubic-bezier(0.22, 0.9, 0.24, 1)',
          }}
        >
          {list}
        </div>
      )}
      <button
        ref={pillRef}
        type="button"
        data-testid="bg-tasks-pill"
        aria-label={label}
        aria-haspopup="dialog"
        aria-expanded={open}
        title={diagTitle}
        style={{
          display: 'inline-flex', alignItems: 'center', gap: 6,
          flex: '0 0 auto',
          height: 28, padding: '0 12px', borderRadius: 999,
          border: `1px solid ${tokens.border}`,
          background: hover || open ? tokens.bgLay2 : tokens.bgElevated,
          // The dot's colour, so the closed pill already tells you whether the
          // thing it lists is live, waiting, or dead.
          color: liveCount > 0
            ? tokens.labelSecondary
            : pausedCount > 0 ? tokens.warning : tokens.danger,
          fontSize: 12, lineHeight: 1, whiteSpace: 'nowrap',
          cursor: 'pointer', boxShadow: '0 1px 2px rgba(0,0,0,0.05)',
          transition: 'background 120ms ease',
        }}
        onMouseEnter={() => setHover(true)}
        onMouseLeave={() => setHover(false)}
        onClick={() => setOpen((v) => !v)}
      >
        <ClockCircleOutlined style={{ fontSize: 13 }} />
        <span data-testid="bg-tasks-count">{label}</span>
      </button>
    </div>
  );
};

export default BackgroundTasksPill;
