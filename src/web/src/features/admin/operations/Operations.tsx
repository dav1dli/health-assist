// Admin › Operations: system status (database, migrations, worker, backups), the job
// history (paged) and a job request form.

import { useState } from 'react';
import { RefreshCw } from 'lucide-react';
import { useApi } from '../../../api/client.ts';
import type { Job, SystemStatus } from '../../../api/types.ts';
import { Link } from '../../../app/router.tsx';
import { Async, Badge, PageHeader } from '../../../components/States.tsx';
import { dateTime, shortHash } from '../../../lib/format.ts';
import { JOB_LABELS, JobRequestForm } from './JobRequestForm.tsx';

const STATE_TONE: Record<string, 'good' | 'warn' | 'bad' | 'info' | 'neutral'> = { succeeded: 'good', queued: 'info', running: 'info', failed: 'bad', cancelled: 'neutral', interrupted: 'warn' };

const BACKUP_TONE: Record<string, 'good' | 'warn' | 'bad' | 'neutral'> = { ok: 'good', failed: 'bad', never: 'warn', unknown: 'neutral' };
const BACKUP_LABEL: Record<string, string> = { ok: 'ok', failed: 'last attempt failed', never: 'no backup yet', unknown: 'unknown' };

function megabytes(bytes: number): string {
  return `${(bytes / 1048576).toFixed(bytes < 10485760 ? 1 : 0)} MB`;
}

// Last good backup (time, size, file and a short hash); a failed latest attempt adds its error code.
function backupDetail(backup: SystemStatus['backup']): string {
  if (backup.note) return backup.note;
  const parts: string[] = [];
  if (backup.last_backup_at) parts.push(`last ${dateTime(backup.last_backup_at)}`);
  if (backup.size_bytes != null) parts.push(megabytes(backup.size_bytes));
  if (backup.file_name) parts.push(backup.file_name);
  if (backup.sha256) parts.push(`sha256 ${shortHash(backup.sha256)}`);
  if (backup.status === 'failed' && backup.last_attempt_at) parts.push(`failed ${dateTime(backup.last_attempt_at)} (${backup.last_error ?? 'error'})`);
  if (backup.status === 'never') parts.push('run health-assist backup create');
  return parts.join(' · ');
}

export function JobState({ state }: { state: string }) {
  return <Badge tone={STATE_TONE[state] ?? 'neutral'}>{state}</Badge>;
}

export default function Operations() {
  const status = useApi<SystemStatus>('/api/admin/system-status', {}, false);
  const [before, setBefore] = useState<string | null>(null);
  const jobs = useApi<{ items: Job[]; next_cursor: string | null }>('/api/admin/jobs', { before, limit: 25 }, false);
  return <div className="page">
    <PageHeader eyebrow="Admin" title="Operations" subtitle="System status, jobs and their audit trail."
      actions={<button type="button" className="button" onClick={() => { status.reload(); jobs.reload(); }}><RefreshCw size={14} aria-hidden/> Refresh</button>}/>
    <Async state={status} loadingLabel="Loading system status…">{data => <>
      <dl className="status-grid">
        <div><dt>Database</dt><dd><Badge tone={data.database.state === 'ok' ? 'good' : 'bad'}>{data.database.state}</Badge></dd><dd className="muted">{data.database.server_version ?? 'unknown server'}</dd></div>
        <div><dt>Schema</dt><dd>{data.database.schema_version ?? 'none'}</dd><dd className="muted">latest file {data.database.latest_schema_file ?? '—'}</dd></div>
        <div><dt>Migrations</dt><dd>{data.migrations ? `${data.migrations.applied.length} applied` : '—'}</dd>
          <dd className="muted">{data.migrations ? `${data.migrations.pending.length} pending · ${data.migrations.changed.length} changed · ${data.migrations.unknown.length} unknown` : 'database unavailable'}</dd></div>
        <div><dt>Job worker</dt><dd>{data.jobs ? <Badge tone={data.jobs.worker_running ? 'good' : 'warn'}>{data.jobs.worker_running ? 'running' : 'not running'}</Badge> : '—'}</dd>
          <dd className="muted">{data.jobs ? `${data.jobs.active.length} of ${data.jobs.queue_limit} active` : ''}</dd></div>
        <div><dt>Backups</dt><dd><Badge tone={BACKUP_TONE[data.backup.status] ?? 'neutral'}>{BACKUP_LABEL[data.backup.status] ?? data.backup.status.replace(/_/g, ' ')}</Badge></dd>
          <dd className="muted">{backupDetail(data.backup)}</dd></div>
        <div><dt>Phone sync</dt><dd>{!data.phones ? '—' : !data.phones.length ? 'no phone paired' : <Badge tone={data.phones.some(phone => phone.quiet) ? 'warn' : 'good'}>{data.phones.some(phone => phone.quiet) ? 'no data for 2 days' : 'ok'}</Badge>}</dd>
          <dd className="muted">{(data.phones ?? []).map(phone => `${phone.label}: ${phone.last_upload_at ? `last upload ${dateTime(phone.last_upload_at)}` : 'nothing received yet'}`).join(' · ')}</dd></div>
        <div><dt>App</dt><dd>{data.app_version}</dd></div>
      </dl>
      {data.migrations && (data.migrations.pending.length > 0 || data.migrations.changed.length > 0) && <div className="banner banner-warning" role="alert"><div>
        Schema files differ from the database: pending {data.migrations.pending.join(', ') || 'none'}; changed {data.migrations.changed.join(', ') || 'none'}. Run <code>health-assist db migrate</code>.</div></div>}
      {data.jobs && <section className="card"><h2>Request a job</h2><JobRequestForm kinds={data.jobs.kinds} onDone={() => { jobs.reload(); status.reload(); }}/></section>}
    </>}</Async>
    <section className="card flush-table">
      <h2>Jobs</h2>
      <Async state={jobs} empty={data => !data.items.length} emptyTitle="No jobs requested yet." loadingLabel="Loading jobs…">{data => <>
        <div className="table-scroll"><table className="data-table">
          <thead><tr><th>Job</th><th>State</th><th>Subject</th><th>Requested</th><th>By</th><th>Reason</th></tr></thead>
          <tbody>{data.items.map(job => <tr key={job.id}>
            <td><Link to={`/admin/operations/jobs/${job.id}`}>{JOB_LABELS[job.kind] ?? job.kind}</Link></td><td><JobState state={job.state}/>{job.error_code && <code className="error-code">{job.error_code}</code>}</td>
            <td>{job.subject_key ?? '—'}</td><td>{dateTime(job.requested_at)}</td><td>{job.requested_by}</td><td className="wrap">{job.reason}</td></tr>)}</tbody>
        </table></div>
        <div className="pagination"><span/><div>
          {before && <button type="button" className="button small" onClick={() => setBefore(null)}>Newest</button>}
          {data.next_cursor && <button type="button" className="button small" onClick={() => setBefore(data.next_cursor)}>Older</button>}</div></div>
      </>}</Async>
    </section>
  </div>;
}
