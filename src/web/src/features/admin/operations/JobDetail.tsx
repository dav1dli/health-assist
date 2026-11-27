// Admin › Operations › one job: state, parameters, result, audit events, cancel (queued only).

import { useState, type FormEvent } from 'react';
import { ArrowLeft } from 'lucide-react';
import { api, useApi } from '../../../api/client.ts';
import type { JobDetail as Detail } from '../../../api/types.ts';
import { Link } from '../../../app/router.tsx';
import { Dialog } from '../../../components/Dialog.tsx';
import { Async, ErrorBanner, PageHeader } from '../../../components/States.tsx';
import { dateTime } from '../../../lib/format.ts';
import { JOB_LABELS } from './JobRequestForm.tsx';
import { JobState } from './Operations.tsx';

const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

export default function JobDetail({ params }: { params: Record<string, string> }) {
  const valid = UUID.test(params.id);
  const detail = useApi<Detail>(valid ? `/api/admin/jobs/${params.id}` : null, {}, false);
  const [cancelling, setCancelling] = useState(false);
  return <div className="page">
    <Link to="/admin/operations" className="back-link"><ArrowLeft size={15} aria-hidden/> Operations</Link>
    {!valid ? <ErrorBanner error={new Error('This is not a job address.')}/> : <Async state={detail} loadingLabel="Loading the job…">{data => <>
      <PageHeader eyebrow="Job" title={JOB_LABELS[data.job.kind] ?? data.job.kind} subtitle={<><JobState state={data.job.state}/> {data.job.subject_key ? `subject ${data.job.subject_key}` : 'no subject'}</>}
        actions={data.job.state === 'queued' && <button type="button" className="button danger" onClick={() => setCancelling(true)}>Cancel job</button>}/>
      <dl className="meta-grid">
        <div><dt>Requested</dt><dd>{dateTime(data.job.requested_at)} by {data.job.requested_by}</dd></div>
        <div><dt>Started</dt><dd>{dateTime(data.job.started_at)}</dd></div>
        <div><dt>Finished</dt><dd>{dateTime(data.job.finished_at)}</dd></div>
        <div><dt>Error</dt><dd>{data.job.error_code ?? '—'}</dd></div>
        <div className="span-2"><dt>Reason</dt><dd>{data.job.reason}</dd></div>
        <div className="span-2"><dt>Parameters</dt><dd><code>{JSON.stringify(data.job.params)}</code></dd></div>
        <div className="span-2"><dt>Id</dt><dd><code>{data.job.id}</code></dd></div>
      </dl>
      <section className="card"><h2>Audit events</h2>
        <table className="data-table compact"><thead><tr><th>Event</th><th>When</th><th>Actor</th><th>Reason</th></tr></thead>
          <tbody>{data.events.map(event => <tr key={event.id}><td>{event.event}</td><td>{dateTime(event.created_at)}</td><td>{event.actor}</td><td className="wrap">{event.reason ?? '—'}</td></tr>)}</tbody></table>
        {data.events_truncated && <p className="hint">Only the first 100 events are shown.</p>}
      </section>
      <section className="card"><h2>Result</h2>
        {data.result ? <><p className="hint">Recorded {dateTime(data.result.recorded_at)} by {data.result.recorded_by}</p>
          <pre className="json">{JSON.stringify(data.result.result, null, 2)}</pre></> : <p className="muted">No result recorded.</p>}
      </section>
      <CancelDialog open={cancelling} id={data.job.id} onClose={() => setCancelling(false)} onDone={() => { setCancelling(false); detail.reload(); }}/>
    </>}</Async>}
  </div>;
}

function CancelDialog({ open, id, onClose, onDone }: { open: boolean; id: string; onClose: () => void; onDone: () => void }) {
  const [reason, setReason] = useState('');
  const [error, setError] = useState<unknown>(null);
  const [busy, setBusy] = useState(false);
  const submit = async (event: FormEvent) => {
    event.preventDefault();
    setBusy(true); setError(null);
    try { await api.post(`/api/admin/jobs/${id}/cancel`, { reason: reason.trim() }, undefined, { subject: false }); setReason(''); onDone(); }
    catch (caught) { setError(caught); } finally { setBusy(false); }
  };
  return <Dialog title="Cancel this job" open={open} onClose={onClose}>
    <form className="form-grid single" onSubmit={submit}>
      <p>Only a queued job can be cancelled. The cancellation is recorded in the job's audit trail.</p>
      <label>Reason<input required minLength={5} maxLength={500} value={reason} onChange={event => setReason(event.target.value)}/></label>
      {error !== null && <ErrorBanner error={error} title="Not cancelled."/>}
      <div className="form-actions"><button type="button" className="button" onClick={onClose}>Keep the job</button>
        <button type="submit" className="button danger" disabled={busy}>{busy ? 'Cancelling…' : 'Cancel job'}</button></div>
    </form>
  </Dialog>;
}
