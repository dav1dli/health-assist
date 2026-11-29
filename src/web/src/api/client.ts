// The single API client. Every request goes through `request()`, which
//   * adds the admin's selected subject (`?subject=`, from the page URL) to API calls,
//   * reads the backend's error envelope `{error, message, ...extra}` (never trusts a non-JSON
//     body), and turns network failures into an ApiError too,
//   * reports `503 database_unavailable` and `401` globally (the status gate switches to the
//     "Database unavailable" or "Sign-in problem" page),
//   * retries GETs after `429 rate_limited` with a short backoff.

import { useCallback, useEffect, useState } from 'react';

export class ApiError extends Error {
  readonly status: number;
  readonly code: string;
  readonly extra: Record<string, unknown>;

  constructor(status: number, code: string, message: string, extra: Record<string, unknown> = {}) {
    super(message);
    this.status = status;
    this.code = code;
    this.extra = extra;
  }
}

export type ApiEvent = { kind: 'unavailable' } | { kind: 'unauthenticated'; code: string; message: string };
const listeners = new Set<(event: ApiEvent) => void>();

export function onApiEvent(listener: (event: ApiEvent) => void): () => void {
  listeners.add(listener);
  return () => { listeners.delete(listener); };
}

function emit(event: ApiEvent) {
  for (const listener of listeners) listener(event);
}

let currentSubject: string | null = null;

/** Set by the app shell from `?subject=` (admins only; others never send one). */
export function setRequestSubject(subject: string | null) {
  currentSubject = subject;
}

export type Params = Record<string, string | number | boolean | null | undefined>;
const NO_SUBJECT = new Set(['/api/status', '/api/healthz']);

/** Absolute API URL with query parameters and (unless `subject: false`) the admin's subject. */
export function apiUrl(path: string, params: Params = {}, subject: boolean = true): string {
  const query = new URLSearchParams();
  for (const [key, value] of Object.entries(params)) {
    if (value !== null && value !== undefined && value !== '') query.set(key, String(value));
  }
  if (subject && currentSubject && !NO_SUBJECT.has(path) && !query.has('subject')) query.set('subject', currentSubject);
  const text = query.toString();
  return text ? `${path}?${text}` : path;
}

type Options = { params?: Params; body?: unknown; signal?: AbortSignal; subject?: boolean; quiet?: boolean };

const sleep = (ms: number, signal?: AbortSignal) => new Promise<void>((resolve, reject) => {
  const timer = setTimeout(resolve, ms);
  signal?.addEventListener('abort', () => { clearTimeout(timer); reject(signal.reason); }, { once: true });
});

async function envelope(response: Response): Promise<ApiError> {
  let body: unknown = null;
  if ((response.headers.get('content-type') ?? '').includes('application/json')) {
    try {
      body = await response.json();
    } catch {
      body = null;
    }
  }
  if (body && typeof body === 'object' && typeof (body as { error?: unknown }).error === 'string') {
    const { error, message, ...extra } = body as { error: string; message?: unknown };
    return new ApiError(response.status, error, typeof message === 'string' ? message : `Request failed (${response.status}).`, extra);
  }
  return new ApiError(response.status, `http_${response.status}`, `Request failed (${response.status}).`);
}

export async function request<T>(method: string, path: string, options: Options = {}): Promise<T> {
  const url = apiUrl(path, options.params, options.subject ?? true);
  for (let attempt = 0; ; attempt += 1) {
    let response: Response;
    try {
      response = await fetch(url, {
        method, signal: options.signal, cache: 'no-store', credentials: 'same-origin',
        headers: options.body === undefined ? { Accept: 'application/json' }
          : { Accept: 'application/json', 'Content-Type': 'application/json' },
        body: options.body === undefined ? undefined : JSON.stringify(options.body),
      });
    } catch (caught) {
      if (options.signal?.aborted) throw caught;
      throw new ApiError(0, 'network_error', 'The server could not be reached. Check the connection and try again.');
    }
    if (response.ok) {
      if (response.status === 204) return undefined as T;
      return await response.json() as T;
    }
    const error = await envelope(response);
    if (response.status === 429 && method === 'GET' && attempt < 2) {
      await sleep(1500 * (attempt + 1), options.signal);
      continue;
    }
    if (!options.quiet) {
      if (response.status === 503 && error.code === 'database_unavailable') emit({ kind: 'unavailable' });
      if (response.status === 401) emit({ kind: 'unauthenticated', code: error.code, message: error.message });
    }
    throw error;
  }
}

export const api = {
  get: <T>(path: string, params?: Params, options: Omit<Options, 'params' | 'body'> = {}) =>
    request<T>('GET', path, { ...options, params }),
  post: <T>(path: string, body: unknown, params?: Params, options: Omit<Options, 'params' | 'body'> = {}) =>
    request<T>('POST', path, { ...options, body, params }),
  put: <T>(path: string, body: unknown, params?: Params) => request<T>('PUT', path, { body, params }),
  patch: <T>(path: string, body: unknown, params?: Params) => request<T>('PATCH', path, { body, params }),
};

/** POST a file as the raw request body (`application/octet-stream`); used by intake uploads. */
export async function uploadFile<T>(path: string, file: Blob, params: Params = {}): Promise<T> {
  let response: Response;
  try {
    response = await fetch(apiUrl(path, params), {
      method: 'POST', cache: 'no-store', credentials: 'same-origin',
      headers: { Accept: 'application/json', 'Content-Type': 'application/octet-stream' }, body: file,
    });
  } catch {
    throw new ApiError(0, 'network_error', 'The server could not be reached. Check the connection and try again.');
  }
  if (response.ok) return await response.json() as T;
  const error = await envelope(response);
  if (response.status === 503 && error.code === 'database_unavailable') emit({ kind: 'unavailable' });
  if (response.status === 401) emit({ kind: 'unauthenticated', code: error.code, message: error.message });
  throw error;
}

export function errorText(error: unknown): string {
  if (error instanceof ApiError) return error.message;
  if (error instanceof Error) return error.message;
  return 'Something went wrong.';
}

export type Loaded<T> = { data: T | null; error: ApiError | null; loading: boolean; reload: () => void };

/** GET `path` (null = nothing to load) whenever the URL changes; aborts stale requests and
 * keeps the previous data while a new request is running. */
export function useApi<T>(path: string | null, params: Params = {}, subject = true): Loaded<T> {
  const url = path === null ? null : apiUrl(path, params, subject);
  const [state, setState] = useState<{ data: T | null; error: ApiError | null; loading: boolean; url: string | null }>(
    { data: null, error: null, loading: url !== null, url: null });
  const [counter, setCounter] = useState(0);
  useEffect(() => {
    if (url === null) {
      setState({ data: null, error: null, loading: false, url: null });
      return;
    }
    const controller = new AbortController();
    setState(current => ({ ...current, loading: true, error: null, data: current.url === url ? current.data : null }));
    // `url` already carries the subject and parameters.
    request<T>('GET', url, { signal: controller.signal, subject: false })
      .then(data => { if (!controller.signal.aborted) setState({ data, error: null, loading: false, url }); })
      .catch(caught => {
        if (controller.signal.aborted) return;
        const error = caught instanceof ApiError ? caught : new ApiError(0, 'client_error', errorText(caught));
        setState({ data: null, error, loading: false, url });
      });
    return () => controller.abort();
  }, [url, counter]);
  const reload = useCallback(() => setCounter(value => value + 1), []);
  return { data: state.url === url ? state.data : null, error: state.url === url ? state.error : null,
           loading: state.loading || state.url !== url, reload };
}
