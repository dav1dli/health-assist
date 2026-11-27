// Shared loading, empty, error and notice states. Every screen uses these so the three
// states look and read the same everywhere.

import { AlertTriangle, Info, Loader2, RefreshCw } from 'lucide-react';
import type { ReactNode } from 'react';
import { ApiError, errorText } from '../api/client.ts';
import { ErrorBoundary } from './ErrorBoundary.tsx';

export function Loading({ label = 'Loading…' }: { label?: string }) {
  return <div className="state state-loading" role="status" aria-live="polite"><Loader2 className="spin" size={18} aria-hidden/>{label}</div>;
}

export function Empty({ title, children }: { title: string; children?: ReactNode }) {
  return <div className="state state-empty" role="status"><strong>{title}</strong>{children && <span>{children}</span>}</div>;
}

const FRIENDLY: Record<string, string> = {
  forbidden: 'Your role does not allow this.',
  no_access: 'This account has no access.',
  subject_forbidden: 'You can only see your own subject.',
  subject_not_found: 'The selected subject does not exist. Pick another subject.',
  schema_not_initialized: 'The database schema has not been initialized.',
  rate_limited: 'Too many requests. Wait a minute and try again.',
};

export function ErrorBanner({ error, onRetry, title }: { error: unknown; onRetry?: () => void; title?: string }) {
  const message = error instanceof ApiError ? (FRIENDLY[error.code] ?? error.message) : errorText(error);
  return <div className="banner banner-error" role="alert">
    <AlertTriangle size={16} aria-hidden/>
    <div><strong>{title ?? 'Could not load this.'}</strong> <span>{message}</span>
      {error instanceof ApiError && error.code && <code className="error-code">{error.code}</code>}</div>
    {onRetry && <button type="button" className="button small" onClick={onRetry}><RefreshCw size={14} aria-hidden/> Retry</button>}
  </div>;
}

export function Notice({ children, tone = 'info' }: { children: ReactNode; tone?: 'info' | 'warning' | 'success' }) {
  return <div className={`banner banner-${tone}`} role={tone === 'warning' ? 'alert' : 'status'}><Info size={16} aria-hidden/><div>{children}</div></div>;
}

/** Loading / error / empty / content switch for one request. */
export function Async<T>({ state, empty, emptyTitle, children, loadingLabel }: {
  state: { data: T | null; error: unknown; loading: boolean; reload?: () => void };
  empty?: (data: T) => boolean; emptyTitle?: string; loadingLabel?: string;
  children: (data: T) => ReactNode;
}) {
  if (state.error instanceof ApiError && state.error.code === 'schema_not_initialized') {
    return <Empty title="The database schema has not been initialized.">Nothing can be shown until the schema is applied.</Empty>;
  }
  if (state.error) return <ErrorBanner error={state.error} onRetry={state.reload}/>;
  if (state.data === null) return state.loading ? <Loading label={loadingLabel}/> : null;
  if (empty?.(state.data)) return <Empty title={emptyTitle ?? 'Nothing to show yet.'}/>;
  return <ErrorBoundary resetKey={state.data}><AsyncContent render={children} data={state.data}/></ErrorBoundary>;
}

/** Renders the content inside the boundary, so a render error stays in this card. */
function AsyncContent<T>({ render, data }: { render: (data: T) => ReactNode; data: T }) {
  return <>{render(data)}</>;
}

export function Badge({ children, tone = 'neutral', title }: { children: ReactNode; tone?: 'neutral' | 'good' | 'warn' | 'bad' | 'info' | 'clinical' | 'wellbeing'; title?: string }) {
  return <span className={`badge badge-${tone}`} title={title}>{children}</span>;
}

export function PageHeader({ eyebrow, title, subtitle, actions }: { eyebrow?: string; title: string; subtitle?: ReactNode; actions?: ReactNode }) {
  return <header className="page-heading">
    <div>{eyebrow && <p className="eyebrow">{eyebrow}</p>}<h1>{title}</h1>{subtitle && <p className="subheading">{subtitle}</p>}</div>
    {actions && <div className="page-actions">{actions}</div>}
  </header>;
}
