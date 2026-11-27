// Start-up gate and session: `/api/status` first (database unavailable → full-page message
// with automatic retry and no menu), then `/api/me` (no role → "No access" with the
// identity), then the shell. A 503 `database_unavailable` from any later call re-checks the
// status; a 401 shows the sign-in problem page.

import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { DatabaseZap, KeyRound, ShieldOff } from 'lucide-react';
import { ApiError, api, onApiEvent, setRequestSubject, useApi } from '../api/client.ts';
import type { Me, Status, Subject } from '../api/types.ts';
import { Loading } from '../components/States.tsx';
import { SessionContext, type Session } from './context.ts';
import { Shell } from './Shell.tsx';
import { useLocation } from './router.tsx';

const BACKOFF = [2, 4, 8, 15, 30];

type Gate =
  | { kind: 'checking' }
  | { kind: 'unavailable'; reason: 'database' | 'server'; attempt: number }
  | { kind: 'auth'; code: string; message: string }
  | { kind: 'ready'; status: Status };

export function App() {
  const [gate, setGate] = useState<Gate>({ kind: 'checking' });
  const attempts = useRef(0);
  const [tick, setTick] = useState(0);

  const check = useCallback(async () => {
    try {
      const status = await api.get<Status>('/api/status', undefined, { quiet: true, subject: false });
      if (status.database === 'unavailable') {
        setGate({ kind: 'unavailable', reason: 'database', attempt: attempts.current });
        attempts.current += 1;
      } else {
        attempts.current = 0;
        setGate(current => current.kind === 'ready' && current.status.database === status.database
          && current.status.schema_version === status.schema_version ? current : { kind: 'ready', status });
      }
    } catch (caught) {
      if (caught instanceof ApiError && caught.status === 401) {
        setGate({ kind: 'auth', code: caught.code, message: caught.message });
      } else {
        setGate({ kind: 'unavailable', reason: 'server', attempt: attempts.current });
        attempts.current += 1;
      }
    }
  }, []);

  useEffect(() => { void check(); }, [check, tick]);
  const retry = useCallback(() => setTick(value => value + 1), []);
  useEffect(() => onApiEvent(event => {
    if (event.kind === 'unavailable') void check();
    else setGate({ kind: 'auth', code: event.code, message: event.message });
  }), [check]);

  if (gate.kind === 'checking') return <div className="gate"><Loading label="Connecting…"/></div>;
  if (gate.kind === 'auth') return <AuthProblem code={gate.code} message={gate.message}/>;
  if (gate.kind === 'unavailable') return <Unavailable reason={gate.reason} attempt={gate.attempt} onRetry={retry}/>;
  return <Session status={gate.status}/>;
}

function Unavailable({ reason, attempt, onRetry }: { reason: 'database' | 'server'; attempt: number; onRetry: () => void }) {
  const delay = BACKOFF[Math.min(attempt, BACKOFF.length - 1)];
  const [left, setLeft] = useState(delay);
  useEffect(() => {
    setLeft(delay);
    const started = Date.now();
    const timer = window.setInterval(() => {
      const remaining = delay - Math.floor((Date.now() - started) / 1000);
      setLeft(Math.max(0, remaining));
      if (remaining <= 0) { window.clearInterval(timer); onRetry(); }
    }, 250);
    return () => window.clearInterval(timer);
  }, [attempt, delay, onRetry]);
  return <main className="gate" aria-labelledby="gate-title">
    <div className="gate-card">
      <DatabaseZap size={32} aria-hidden/>
      <h1 id="gate-title">{reason === 'database' ? 'Database unavailable' : 'Server unreachable'}</h1>
      <p>{reason === 'database'
        ? 'Health Assist cannot reach its database right now. Your data is not affected; the app reconnects automatically.'
        : 'The Health Assist server did not answer. The app retries automatically.'}</p>
      <p className="muted" role="status" aria-live="polite">Retrying in {left} s…</p>
      <button type="button" className="button primary" onClick={onRetry}>Retry now</button>
    </div>
  </main>;
}

function AuthProblem({ code, message }: { code: string; message: string }) {
  return <main className="gate" aria-labelledby="gate-title">
    <div className="gate-card">
      <KeyRound size={32} aria-hidden/>
      <h1 id="gate-title">Sign-in problem</h1>
      <p>{message}</p>
      <p className="muted">Reload the page to sign in again. If this keeps happening, the proxy in front of the app is misconfigured (<code>{code}</code>).</p>
      <button type="button" className="button primary" onClick={() => window.location.reload()}>Reload</button>
    </div>
  </main>;
}

function NoAccess({ me }: { me: Me }) {
  return <main className="gate" aria-labelledby="gate-title">
    <div className="gate-card">
      <ShieldOff size={32} aria-hidden/>
      <h1 id="gate-title">No access</h1>
      <p>You are signed in as <strong>{me.identity}</strong> ({me.auth_method === 'google' ? 'Google account' : 'local account'}), but this account has no access to Health Assist.</p>
      <p className="muted">Ask an administrator to grant access to this identity, then reload the page.</p>
      <button type="button" className="button" onClick={() => window.location.reload()}>Reload</button>
    </div>
  </main>;
}

function Session({ status }: { status: Status }) {
  const location = useLocation();
  const me = useApi<Me>('/api/me', {}, false);
  const isAdmin = me.data?.role === 'admin';
  const subjectParam = location.search.get('subject');
  // Before any child renders: only admins send ?subject= (others are bound to theirs).
  setRequestSubject(isAdmin ? subjectParam : null);
  const others = useApi<{ subjects: Subject[] }>(me.data?.role && !isAdmin ? '/api/subjects' : null, {}, false);

  const session = useMemo<Session | null>(() => {
    const data = me.data;
    if (!data || !data.role) return null;
    const subjects = data.subjects ?? others.data?.subjects ?? [];
    const subject = isAdmin ? (subjectParam ?? data.subject) : data.subject;
    return {
      status, me: data, role: data.role, canWrite: data.role !== 'reader', isAdmin, subject, subjects,
      timeZone: subjects.find(item => item.subject_key === subject)?.home_timezone ?? undefined,
      refreshMe: me.reload,
    };
  }, [me.data, me.reload, others.data, isAdmin, subjectParam, status]);

  if (me.error) {
    return <main className="gate"><div className="gate-card"><h1>Could not load your account</h1><p>{me.error.message}</p>
      <button type="button" className="button primary" onClick={me.reload}>Retry</button></div></main>;
  }
  if (!me.data) return <div className="gate"><Loading label="Loading your account…"/></div>;
  if (!me.data.role) return <NoAccess me={me.data}/>;
  if (!session) return <div className="gate"><Loading/></div>;
  return <SessionContext.Provider value={session}><Shell/></SessionContext.Provider>;
}
