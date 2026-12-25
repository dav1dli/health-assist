// Request a job (admin): kind, parameters, reason, confirmation. The subject comes only
// from the subject switcher (`?subject=`); a database check takes none.

import { useState, type FormEvent } from 'react';
import { api } from '../../../api/client.ts';
import type { Job } from '../../../api/types.ts';
import { useSession } from '../../../app/context.ts';
import { Link } from '../../../app/router.tsx';
import { ErrorBanner, Notice } from '../../../components/States.tsx';

export const JOB_LABELS: Record<string, string> = {
  database_check: 'Database check', validate_clinical: 'Validate clinical data', refresh_wellbeing: 'Refresh wellbeing stats', import_clinical: 'Import clinical data',
  intake_extract: 'Extract intake uploads',
};
const METRICS = ['all', 'sleep', 'weight', 'blood_pressure', 'heart_rate', 'spo2', 'activity'];

export function JobRequestForm({ kinds, onDone }: { kinds: string[]; onDone?: () => void }) {
  const session = useSession();
  const [kind, setKind] = useState(kinds[0] ?? '');
  const [metric, setMetric] = useState('all');
  const [start, setStart] = useState('');
  const [end, setEnd] = useState('');
  const [reason, setReason] = useState('');
  const [confirmed, setConfirmed] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const [queued, setQueued] = useState<Job | null>(null);
  const subjectName = session.subjects.find(item => item.subject_key === session.subject)?.display_name ?? session.subject;
  const submit = async (event: FormEvent) => {
    event.preventDefault();
    setBusy(true); setError(null); setQueued(null);
    const params: Record<string, string> = {};
    if (kind === 'refresh_wellbeing') {
      params.metric = metric;
      if (start) params.start = start;
      if (end) params.end = end;
    }
    try {
      const job = await api.post<Job>('/api/admin/jobs', { kind, params, reason: reason.trim(), confirmed: true, request_id: crypto.randomUUID() },
        undefined, { subject: kind !== 'database_check' });
      setQueued(job);
      setReason(''); setConfirmed(false);
      onDone?.();
    } catch (caught) { setError(caught); } finally { setBusy(false); }
  };
  return <form className="form-grid" onSubmit={submit}>
    <label>Job<select value={kind} onChange={event => setKind(event.target.value)}>{kinds.map(item => <option key={item} value={item}>{JOB_LABELS[item] ?? item}</option>)}</select></label>
    {kind === 'refresh_wellbeing' && <>
      <label>Metric<select value={metric} onChange={event => setMetric(event.target.value)}>{METRICS.map(item => <option key={item} value={item}>{item.replace(/_/g, ' ')}</option>)}</select></label>
      <label>From (optional)<input type="date" value={start} required={!!end} onChange={event => setStart(event.target.value)}/></label>
      <label>To (optional)<input type="date" value={end} required={!!start} min={start || undefined} onChange={event => setEnd(event.target.value)}/></label>
    </>}
    <label className="span-2">Reason<input required minLength={5} maxLength={500} value={reason} onChange={event => setReason(event.target.value)} placeholder="Why this job is needed (5–500 characters)"/></label>
    <p className="hint span-2">{kind === 'database_check' ? 'Checks the whole database (no subject).'
      : kind === 'validate_clinical' ? `Validates ${session.subject ? `subject ${subjectName}` : 'every subject'}.`
      : `Rebuilds derived wellbeing rows of ${subjectName}${start ? ` from ${start} to ${end}` : ' for the full history'}.`}</p>
    <label className="check span-2"><input type="checkbox" required checked={confirmed} onChange={event => setConfirmed(event.target.checked)}/> I confirm this request</label>
    <div className="form-actions span-2"><button type="submit" className="button primary" disabled={busy || !confirmed}>{busy ? 'Requesting…' : 'Request job'}</button></div>
    {error !== null && <div className="span-2"><ErrorBanner error={error} title="Not requested."/></div>}
    {queued && <div className="span-2"><Notice tone="success">Job queued: <Link to={`/admin/operations/jobs/${queued.id}`}>{JOB_LABELS[queued.kind] ?? queued.kind}</Link> ({queued.state}). The job worker runs it.</Notice></div>}
  </form>;
}
