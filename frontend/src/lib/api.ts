// Thin typed client for the backend. Same-origin, cookie session.
import { startAttempt, type Outcome } from './diagnostics';
import type {
  AIScope,
  AISettingsIn,
  BulkItemPatch,
  GrocyMeta,
  IdName,
  ItemCreate,
  ItemPatch,
  LineItemCreate,
  LinePatch,
  LoginIn,
  ProductHit,
  ReceiptPatch,
  ScanOut,
  SettingsOut,
  StockActionIn,
  StockActionOut,
  StockProduct,
  StatusOut,
  SubmitResult,
  TestResult,
  TripOut,
  TripKind,
  TripSummary,
  UserOut,
} from './types';

/**
 * Machine-readable reasons the server adds to some errors:
 * - `api_key_required`: sign-in details were right, but the server couldn't get an API key by itself.
 * - `grocy_unreachable`: Grocy is down; nothing was changed.
 * - `grocy_account_invalid`: Grocy rejected this person's key, and the server has ended the session.
 *
 * And one this file adds by itself:
 * - `proxy_sign_in`: the answer came from something in front of the server (see answeredByProxy).
 */
export type ApiErrorCode = 'api_key_required' | 'grocy_unreachable' | 'grocy_account_invalid' | 'proxy_sign_in';

export class ApiError extends Error {
  /** HTTP status, or 0 when the server couldn't be reached at all. */
  readonly status: number;
  /** The server's `code` for this error, when it sent one (see ApiErrorCode). */
  readonly code: string | null;
  constructor(status: number, message: string, code: string | null = null) {
    super(message);
    this.status = status;
    this.code = code;
    this.name = 'ApiError';
  }
  get offline(): boolean {
    return this.status === 0 && this.code === null;
  }
}

function hasCode(err: unknown, code: ApiErrorCode): boolean {
  return err instanceof ApiError && err.code === code;
}

/** Grocy is down. Nothing was changed, so this is news to pass on calmly, not a failure. */
export const isGrocyUnreachable = (err: unknown) => hasCode(err, 'grocy_unreachable');
/** Grocy no longer accepts this person's account; the server has already signed them out. */
export const isAccountInvalid = (err: unknown) => hasCode(err, 'grocy_account_invalid');
/** Username and password were right, but the person has to paste an API key to finish signing in. */
export const isApiKeyRequired = (err: unknown) => hasCode(err, 'api_key_required');
/**
 * No answer came back, even after trying again: the change may or may not have
 * been made. (A change the server answered with an error was not made.)
 */
export const answerWasLost = (err: unknown) =>
  err instanceof ApiError && err.code === null && (err.status === 0 || (err.status >= 502 && err.status <= 504));
/** A single-sign-on proxy in front of the server wants the person to sign in there first. */
export const isProxySignIn = (err: unknown) => hasCode(err, 'proxy_sign_in');

type ValidationDetail = { loc?: (string | number)[]; msg?: string };

function messageFrom(status: number, body: unknown): string {
  if (body && typeof body === 'object' && 'detail' in body) {
    const detail = (body as { detail: unknown }).detail;
    if (typeof detail === 'string') return detail;
    if (Array.isArray(detail)) {
      return (detail as ValidationDetail[])
        .map((d) => {
          const field = d.loc?.filter((p) => p !== 'body').join('.') ?? '';
          const msg = d.msg ?? 'is invalid';
          return field ? `${field}: ${msg}` : msg;
        })
        .join('; ');
    }
  }
  // The server's own errors always say what went wrong (above). A bare 502-504 is
  // from a reverse proxy in front of it that gave up waiting for an answer.
  if (status >= 502 && status <= 504) return SLOW_MESSAGE;
  if (status >= 500) return 'The server hit a problem. Try again in a moment.';
  return `Request failed (${status})`;
}

function errorFrom(status: number, body: unknown): ApiError {
  const code = body && typeof body === 'object' ? (body as { code?: unknown }).code : null;
  return new ApiError(status, messageFrom(status, body), typeof code === 'string' ? code : null);
}

let unauthorizedHandler: ((err: ApiError) => void) | null = null;

/**
 * Called whenever an API call answers 401: the session expired, or Grocy
 * rejected the account and the server signed the person out (see isAccountInvalid).
 */
export function onUnauthorized(handler: (err: ApiError) => void): void {
  unauthorizedHandler = handler;
}

function handleUnauthorized(err: ApiError, quiet = false): void {
  // Being signed out by Grocy is never quiet: the person has to be told why.
  if (err.status === 401 && (!quiet || isAccountInvalid(err))) unauthorizedHandler?.(err);
}

let signInAgain: (() => Promise<boolean>) | null = null;
let signingInAgain: Promise<boolean> | null = null;

/**
 * Asked when Grocy rejected the person's key and the server signed them out, before
 * anyone is told. If it resolves true they are signed in again (a single-sign-on
 * proxy vouches for them) and the request that found out is simply made again.
 */
export function onAccountInvalid(recover: () => Promise<boolean>): void {
  signInAgain = recover;
}

let proxySignInHandler: (() => void) | null = null;

/** Called when a single-sign-on proxy in front of the server answered in its place. */
export function onProxySignIn(handler: () => void): void {
  proxySignInHandler = handler;
}

/**
 * Whether an answer came from something in front of the server, not the server: a
 * single-sign-on proxy whose own session has run out answers every request with
 * its sign-in page until the person has been there. The server's API never
 * redirects, never answers with a web page, and its 401s always carry a `detail`.
 */
function answeredByProxy(res: Response, data: unknown): boolean {
  if (res.type === 'opaqueredirect') return true;
  if (res.status === 401) return !(data && typeof data === 'object' && 'detail' in data);
  return res.ok && (res.headers.get('content-type') ?? '').includes('text/html');
}

const OFFLINE_MESSAGE = "Can't reach the server. Check your connection and try again.";
const SLOW_MESSAGE = 'The server is taking too long to answer. Try again in a moment.';

/** How long to wait before each new attempt at a change whose answer got lost. */
const RETRY_DELAYS_MS = [1000, 2500, 5000];
/** And before each new attempt at reading something. */
const READ_RETRY_DELAYS_MS = [300, 1500];

/**
 * How long one attempt may take before it is given up on and tried again. Without
 * a limit, a request stuck on a connection that died on the way (seen on iPhones
 * after reopening the app) hangs for as long as the phone allows: half a minute
 * or more with the screen stuck loading, though the server answered in 20 ms.
 */
const READ_TIMEOUT_MS = 10000;
const CHANGE_TIMEOUT_MS = 20000;

const CHANGES = new Set(['POST', 'PUT', 'PATCH', 'DELETE']);

/**
 * A fresh key for one change. Sent again with every attempt at it, so the server
 * makes the change once however many times it arrives (see backend/app/idempotency.py).
 * Not crypto.randomUUID: that needs HTTPS, and the app may be served over plain HTTP.
 */
function idempotencyKey(): string {
  const bytes = crypto.getRandomValues(new Uint8Array(16));
  return Array.from(bytes, (b) => b.toString(16).padStart(2, '0')).join('');
}

const sleep = (ms: number) => new Promise((resolve) => setTimeout(resolve, ms));

/**
 * Whether the answer to a change never arrived, so it may or may not have been
 * made: no answer at all, or a proxy in front of the server that gave up waiting.
 */
function answerLost(res: Response | null, data: unknown): boolean {
  if (res === null) return true;
  if (res.status < 502 || res.status > 504) return false;
  return !(data && typeof data === 'object' && 'detail' in data);
}

/** Tell the app the proxy wants the person, and make the error the caller gets. */
function stoppedByProxy(): ApiError {
  proxySignInHandler?.();
  return new ApiError(0, 'Your sign-in has run out. Sign in again to carry on.', 'proxy_sign_in');
}

interface RequestOptions {
  body?: unknown;
  /** Don't trigger the global sign-out handler on a plain 401 (login, boot probe). */
  quiet401?: boolean;
  /** Set on the second attempt, after signing in again (see onAccountInvalid). */
  again?: boolean;
  signal?: AbortSignal;
  /** How long one attempt may take; see READ_TIMEOUT_MS. */
  timeoutMs?: number;
  /** False: one attempt only (a poll that will simply ask again soon). */
  retry?: boolean;
}

async function request<T>(method: string, path: string, opts: RequestOptions = {}): Promise<T> {
  const init: RequestInit = {
    method,
    credentials: 'same-origin',
    headers: { Accept: 'application/json' },
    // A redirect can only be a proxy's, to its sign-in page on another site, which a
    // fetch isn't allowed to follow anyway. Unfollowed, it can be told from being offline.
    redirect: 'manual',
    signal: opts.signal,
  };
  if (opts.body instanceof FormData) {
    init.body = opts.body;
  } else if (opts.body !== undefined) {
    init.body = JSON.stringify(opts.body);
    (init.headers as Record<string, string>)['Content-Type'] = 'application/json';
  }

  // An answer that gets lost on the way back (or takes far too long) is asked for
  // again. A change is sent again under the same key, so it is made only once.
  const change = CHANGES.has(method);
  const retries = opts.retry === false ? [] : change ? RETRY_DELAYS_MS : READ_RETRY_DELAYS_MS;
  if (change) (init.headers as Record<string, string>)['Idempotency-Key'] = idempotencyKey();
  const timeoutMs = opts.timeoutMs ?? (change ? CHANGE_TIMEOUT_MS : READ_TIMEOUT_MS);

  let res: Response | null = null;
  let data: unknown = null;
  let timedOut = false;
  for (let attempt = 0; ; attempt++) {
    res = null;
    data = null;
    timedOut = false;
    const done = startAttempt(method, path, attempt + 1);
    const controller = new AbortController();
    const giveUp = () => controller.abort();
    if (opts.signal?.aborted) controller.abort();
    opts.signal?.addEventListener('abort', giveUp);
    const timer = setTimeout(() => {
      timedOut = true;
      controller.abort();
    }, timeoutMs);
    let outcome: Outcome = 'network';
    try {
      const answer = await fetch(`/api${path}`, { ...init, signal: controller.signal });
      const text = answer.status === 204 ? '' : await answer.text();
      res = answer; // only once all of it has arrived
      outcome = 'answered';
      if (text) {
        try {
          data = JSON.parse(text);
        } catch {
          data = null;
        }
      }
    } catch (err) {
      if (err instanceof DOMException && err.name === 'AbortError') {
        if (!timedOut) {
          done('aborted');
          throw err; // the caller gave up on it
        }
        outcome = 'timeout';
      }
    } finally {
      clearTimeout(timer);
      opts.signal?.removeEventListener('abort', giveUp);
    }
    done(outcome, res?.status);
    if (attempt >= retries.length || !answerLost(res, data)) break;
    await sleep(retries[attempt]);
  }
  if (res === null && timedOut) throw new ApiError(0, SLOW_MESSAGE);
  if (res === null) throw new ApiError(0, OFFLINE_MESSAGE);

  if (res.status === 204) return undefined as T;
  if (answeredByProxy(res, data)) throw stoppedByProxy();
  if (!res.ok) {
    const err = errorFrom(res.status, data);
    // Not for the sign-in calls themselves (quiet401): they are how it is done.
    if (isAccountInvalid(err) && signInAgain && !opts.quiet401 && !opts.again) {
      signingInAgain ??= signInAgain().finally(() => (signingInAgain = null));
      if (await signingInAgain) return request<T>(method, path, { ...opts, again: true });
    }
    handleUnauthorized(err, opts.quiet401);
    throw err;
  }
  return data as T;
}

const get = <T>(path: string, opts?: RequestOptions) => request<T>('GET', path, opts);
const post = <T>(path: string, body?: unknown, opts?: RequestOptions) =>
  request<T>('POST', path, { ...opts, body });
const put = <T>(path: string, body?: unknown) => request<T>('PUT', path, { body });
const patch = <T>(path: string, body?: unknown) => request<T>('PATCH', path, { body });
const del = <T>(path: string) => request<T>('DELETE', path);

/**
 * Why an upload never got an answer. An XHR can't be told not to follow redirects,
 * so a proxy sending it to its sign-in page on another site looks exactly like being
 * offline: the browser stops it at the other site. A plain request, which doesn't
 * follow them, tells the two apart (and, if it was the proxy, sends the person there).
 */
async function whyUploadFailed(): Promise<ApiError> {
  try {
    await api.status();
  } catch (err) {
    if (isProxySignIn(err)) return err as ApiError;
  }
  return new ApiError(0, OFFLINE_MESSAGE);
}

/** Upload with progress reporting (fetch can't report upload progress). */
function uploadForm<T>(path: string, form: FormData, onProgress?: (fraction: number) => void): Promise<T> {
  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest();
    xhr.open('POST', `/api${path}`);
    xhr.withCredentials = true;
    xhr.setRequestHeader('Accept', 'application/json');
    xhr.upload.onprogress = (e) => {
      if (e.lengthComputable && onProgress) onProgress(e.loaded / e.total);
    };
    xhr.onerror = () => void whyUploadFailed().then(reject);
    xhr.onload = () => {
      let data: unknown = null;
      try {
        data = xhr.responseText ? JSON.parse(xhr.responseText) : null;
      } catch {
        data = null;
      }
      // A redirect the XHR followed to a sign-in page on this same site (see answeredByProxy).
      const html = (xhr.getResponseHeader('content-type') ?? '').includes('text/html');
      if (xhr.status >= 200 && xhr.status < 300 && html) reject(stoppedByProxy());
      else if (xhr.status >= 200 && xhr.status < 300) resolve(data as T);
      else {
        const err = errorFrom(xhr.status, data);
        handleUnauthorized(err);
        reject(err);
      }
    };
    xhr.send(form);
  });
}

export const api = {
  // auth: people sign in with their Grocy account
  status: () => get<StatusOut>('/status', { quiet401: true }),
  // Signing in with a password drives Grocy's own sign-in pages: slow on a slow Grocy.
  login: (body: LoginIn) => post<UserOut>('/auth/login', body, { quiet401: true, timeoutMs: 45000 }),
  logout: () => post<void>('/auth/logout', undefined, { quiet401: true }),
  me: () => get<UserOut>('/auth/me', { quiet401: true }),

  // settings: the "instance" (household default) AI scope is for admins, the rest is for anyone
  settings: () => get<SettingsOut>('/settings'),
  saveAI: (scope: AIScope, body: AISettingsIn) => put<SettingsOut>(`/settings/ai/${scope}`, body),
  testAI: (scope: AIScope) => post<TestResult>(`/settings/ai/${scope}/test`, undefined, { timeoutMs: 60000 }),
  /** Checks the caller's own connection to Grocy. */
  testGrocy: () => post<TestResult>('/settings/grocy/test', undefined, { timeoutMs: 45000 }),

  // Grocy master data
  meta: () => get<GrocyMeta>('/grocy/meta'),
  products: (q: string, signal?: AbortSignal) =>
    get<ProductHit[]>(`/grocy/products?q=${encodeURIComponent(q)}&limit=20`, { signal }),
  createStore: (name: string) => post<IdName>('/grocy/stores', { name }),

  // trips
  trips: () => get<TripSummary[]>('/trips'),
  createTrip: (kind: TripKind = 'shopping', name = '') => post<TripOut>('/trips', { name, kind }),
  trip: (id: number) => get<TripOut>(`/trips/${id}`),
  /** Cheap check for changes made on another device; never signs the user out. */
  tripRevision: (id: number) =>
    request<{ revision: number }>('GET', `/trips/${id}/revision`, { quiet401: true, timeoutMs: 8000, retry: false }),
  renameTrip: (id: number, name: string) => patch<TripOut>(`/trips/${id}`, { name }),
  deleteTrip: (id: number) => del<void>(`/trips/${id}`),
  scan: (id: number, barcode: string) => post<ScanOut>(`/trips/${id}/scan`, { barcode }),
  addItem: (id: number, body: ItemCreate) => post<TripOut>(`/trips/${id}/items`, body),
  patchItem: (id: number, itemId: number, body: ItemPatch) =>
    patch<TripOut>(`/trips/${id}/items/${itemId}`, body),
  patchItems: (id: number, body: BulkItemPatch) => patch<TripOut>(`/trips/${id}/items`, body),
  deleteItem: (id: number, itemId: number) => del<TripOut>(`/trips/${id}/items/${itemId}`),
  uploadReceipt: (id: number, files: Blob[], onProgress?: (f: number) => void) => {
    const form = new FormData();
    files.forEach((f, i) => form.append('files', f, `receipt-${i + 1}.jpg`));
    return uploadForm<TripOut>(`/trips/${id}/receipts`, form, onProgress);
  },
  patchReceipt: (receiptId: number, body: ReceiptPatch) => patch<TripOut>(`/receipts/${receiptId}`, body),
  deleteReceipt: (receiptId: number) => del<TripOut>(`/receipts/${receiptId}`),
  reprocessReceipt: (receiptId: number, useAI: boolean) =>
    post<TripOut>(`/receipts/${receiptId}/reprocess`, { use_ai: useAI }),
  patchLine: (lineId: number, body: LinePatch) => patch<TripOut>(`/receipt-lines/${lineId}`, body),
  lineToItem: (lineId: number, body: LineItemCreate) => post<TripOut>(`/receipt-lines/${lineId}/item`, body),
  rematch: (id: number, useAI = false) =>
    post<TripOut>(`/trips/${id}/rematch${useAI ? '?use_ai=true' : ''}`, undefined, { timeoutMs: 90000 }),
  // Books every item in Grocy, one by one: a big trip on a slow Grocy takes a while.
  submit: (id: number) => post<SubmitResult>(`/trips/${id}/submit`, undefined, { timeoutMs: 120000 }),
  undo: (id: number) => post<TripOut>(`/trips/${id}/undo`, undefined, { timeoutMs: 120000 }),

  // stock: consuming and opening what's at home, straight in Grocy
  stock: () => get<StockProduct[]>('/stock'),
  stockScan: (barcode: string) => post<StockProduct>('/stock/scan', { barcode }),
  consume: (productId: number, body: StockActionIn) =>
    post<StockActionOut>(`/stock/products/${productId}/consume`, body),
  openStock: (productId: number, body: StockActionIn) =>
    post<StockActionOut>(`/stock/products/${productId}/open`, body),
  undoStock: (transactionId: string) => post<void>('/stock/undo', { transaction_id: transactionId }),
};

/** Human message for anything thrown by the client. */
export function errorMessage(err: unknown): string {
  if (err instanceof ApiError) return err.message;
  if (err instanceof Error) return err.message;
  return 'Something went wrong';
}
