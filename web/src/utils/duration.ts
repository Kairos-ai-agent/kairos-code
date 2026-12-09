/**
 * Durations in a chat status row.
 *
 * Seconds first, because that is the unit a stalled turn is measured in: the
 * difference between "12s" and "2m40s" is the difference between "working" and
 * "something is wrong". Minutes/hours keep two digits so the number does not
 * jump in width while it ticks.
 */
export const shortDuration = (seconds: number): string => {
  const s = Math.max(0, Math.floor(Number.isFinite(seconds) ? seconds : 0));
  if (s < 60) return `${s}s`;
  const m = Math.floor(s / 60);
  if (m < 60) return `${m}m${String(s % 60).padStart(2, '0')}s`;
  return `${Math.floor(m / 60)}h${String(m % 60).padStart(2, '0')}m`;
};

/**
 * Quiet for this long is no longer ordinary model latency — the UI says so.
 * One model call takes a few seconds; twenty is a stall worth naming.
 */
export const SILENT_HINT_S = 20;

/** Fallback only: the server's stream-stall guard when /status is unreachable.
 *  The authoritative value comes from the backend's
 *  ``resolve_stream_stall(None)`` via ``getRuntimeThresholds()``. */
export const STALL_LIMIT_S = 120;

/** Fallback only: ``STALL_LIMIT_S + 30``, matching the server's
 *  ``model_silence_guard_s()`` (stream stall + 30s backstop). */
export const SILENCE_GUARD_S = STALL_LIMIT_S + 30;

/** Shape of ``GET /api/update/status`` as far as the UI cares about it. All
 *  fields are optional at the wire level; a missing/old backend yields the
 *  fallbacks below rather than an error. */
export interface RuntimeThresholds {
  stream_stall_s: number;
  silence_guard_s: number;
  build_id: string;
  frontend_entry: string;
  build_time: string;
  version: string;
}

const FALLBACK: RuntimeThresholds = {
  stream_stall_s: STALL_LIMIT_S,
  silence_guard_s: SILENCE_GUARD_S,
  build_id: '',
  frontend_entry: '',
  build_time: '',
  version: '',
};

// One shared snapshot. ``getRuntimeThresholds`` is a pure, synchronous read so
// render paths can call it without awaiting anything; ``loadRuntimeThresholds``
// is the only thing that ever mutates it, and it never throws.
let snapshot: RuntimeThresholds = { ...FALLBACK };
let inFlight: Promise<RuntimeThresholds> | null = null;
let settled = false;

const positive = (value: unknown, fallback: number): number => {
  const n = Number(value);
  return Number.isFinite(n) && n > 0 ? n : fallback;
};
const text = (value: unknown): string =>
  typeof value === 'string' ? value : '';

/** Current thresholds/build fingerprint. Never throws and never blocks —
 *  before (or without) a successful server read it is exactly the old
 *  hardcoded constants, so an offline UI degrades instead of breaking. */
export function getRuntimeThresholds(): RuntimeThresholds {
  return snapshot;
}

/**
 * Fire-and-forget refresh from ``/api/update/status``. Any failure — offline
 * backend, auth redirect, non-2xx, malformed JSON, no ``fetch`` in a test
 * environment — is swallowed and leaves the fallback in place. Concurrent
 * callers share one request; a successful read is cached for the session.
 */
export function loadRuntimeThresholds(): Promise<RuntimeThresholds> {
  if (settled) return Promise.resolve(snapshot);
  if (inFlight) return inFlight;
  inFlight = (async () => {
    try {
      if (typeof fetch !== 'function') return snapshot;
      const controller = new AbortController();
      const timer = setTimeout(() => controller.abort(), 3000);
      let data: any;
      try {
        const res = await fetch('/api/update/status', {
          signal: controller.signal,
          headers: { Accept: 'application/json' },
        });
        if (!res.ok) return snapshot;
        data = await res.json();
      } finally {
        clearTimeout(timer);
      }
      const stall = positive(data?.stream_stall_s, STALL_LIMIT_S);
      snapshot = {
        stream_stall_s: stall,
        silence_guard_s: positive(data?.silence_guard_s, stall + 30),
        build_id: text(data?.build_id),
        frontend_entry: text(data?.frontend_entry),
        build_time: text(data?.build_time),
        version: text(data?.version),
      };
      settled = true;
    } catch {
      // A status read must never surface into a render or repeat forever:
      // keep the fallback and allow a later mount to try again.
    }
    return snapshot;
  })().finally(() => { inFlight = null; });
  return inFlight;
}
