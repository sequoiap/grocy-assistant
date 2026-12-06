// What the phone saw of its own requests, for the ones that were slow or failed.
//
// The server's logs can only say how long it took to answer; when a phone waits
// half a minute for an answer the server sent in 20 ms, the time went somewhere
// between the two, and only the phone knows. These reports are logged by the
// server next to its own "Slow request" lines (POST /api/client-timing). Nothing
// is stored.

/** Requests that took at least this long (or failed) are reported. */
const SLOW_MS = 2000;
const MAX_QUEUED = 50;

export type Outcome = 'answered' | 'timeout' | 'network' | 'aborted';

export interface AttemptReport {
  method: string;
  path: string;
  /** 1 for the first try, 2 for the first retry, and so on. */
  attempt: number;
  outcome: Outcome;
  status: number | null;
  ms: number;
  /** The phone's clock when the attempt started, to line up with the server's logs. */
  started_at: string;
  /** How long the app had been in front when the attempt started. */
  since_visible_ms: number | null;
  timing: ResourceTimingReport | null;
}

/** From the browser's Resource Timing entry for the attempt, when it made one. */
export interface ResourceTimingReport {
  protocol: string | null;
  /** No new connection was made: the request went out on one already open. */
  reused_connection: boolean;
  dns_ms: number;
  connect_ms: number;
  /** From the start of the fetch to the request being sent (queued behind others, or opening a connection). */
  before_request_ms: number;
  /** From the request being sent to the first byte of the answer. */
  wait_ms: number;
  download_ms: number;
}

const queue: AttemptReport[] = [];
let flushTimer: ReturnType<typeof setTimeout> | null = null;
let visibleSince: number | null = null;

export function installDiagnostics(): void {
  try {
    performance.setResourceTimingBufferSize(500);
    performance.addEventListener('resourcetimingbufferfull', () => performance.clearResourceTimings());
  } catch {
    /* older browsers: the entries still come, just fewer of them */
  }
  if (document.visibilityState === 'visible') visibleSince = performance.now();
  document.addEventListener('visibilitychange', () => {
    if (document.visibilityState === 'visible') {
      visibleSince = performance.now();
    } else {
      visibleSince = null;
      sendNow(true); // the app may not come back; don't lose what's queued
    }
  });
}

/** Call when an attempt starts; call the function it returns when it ends. */
export function startAttempt(method: string, path: string, attempt: number): (outcome: Outcome, status?: number) => void {
  const start = performance.now();
  const startedAt = new Date().toISOString();
  const sinceVisible = visibleSince === null ? null : Math.round(start - visibleSince);
  return (outcome, status) => {
    const ms = Math.round(performance.now() - start);
    if (outcome === 'aborted') return; // the app gave up on purpose (a newer search, say)
    if (outcome === 'answered' && ms < SLOW_MS) return;
    queue.push({
      method,
      path,
      attempt,
      outcome,
      status: status ?? null,
      ms,
      started_at: startedAt,
      since_visible_ms: sinceVisible,
      timing: resourceTiming(path, start),
    });
    if (queue.length > MAX_QUEUED) queue.splice(0, queue.length - MAX_QUEUED);
    flushSoon();
  };
}

function resourceTiming(path: string, start: number): ResourceTimingReport | null {
  try {
    const url = new URL(`/api${path}`, location.origin).href;
    const entries = performance.getEntriesByName(url, 'resource') as PerformanceResourceTiming[];
    const entry = [...entries].reverse().find((e) => e.startTime >= start - 5);
    if (!entry) return null;
    const round = (n: number) => Math.max(0, Math.round(n));
    return {
      protocol: entry.nextHopProtocol || null,
      reused_connection: entry.connectStart === entry.connectEnd,
      dns_ms: round(entry.domainLookupEnd - entry.domainLookupStart),
      connect_ms: round(entry.connectEnd - entry.connectStart),
      before_request_ms: round(entry.requestStart - entry.startTime),
      wait_ms: round(entry.responseStart - entry.requestStart),
      download_ms: round(entry.responseEnd - entry.responseStart),
    };
  } catch {
    return null;
  }
}

function flushSoon(delay = 1500): void {
  if (flushTimer !== null) return;
  // A moment later: whatever stalled this request may still be in the way.
  flushTimer = setTimeout(() => {
    flushTimer = null;
    sendNow(false);
  }, delay);
}

function sendNow(leaving: boolean): void {
  if (!queue.length) return;
  const reports = queue.splice(0, queue.length);
  const body = JSON.stringify({ reports });
  if (leaving && navigator.sendBeacon?.('/api/client-timing', new Blob([body], { type: 'application/json' }))) {
    return;
  }
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), 10000);
  fetch('/api/client-timing', {
    method: 'POST',
    credentials: 'same-origin',
    headers: { 'Content-Type': 'application/json' },
    body,
    keepalive: true,
    redirect: 'manual',
    signal: controller.signal,
  })
    .then((res) => {
      if (!res.ok) throw new Error(String(res.status));
    })
    .catch(() => {
      // Put them back for the next try, oldest first, within the limit.
      queue.unshift(...reports.slice(-(MAX_QUEUED - queue.length)));
      flushSoon(15000);
    })
    .finally(() => clearTimeout(timer));
}
