// Admin › Data: document deletion (plan → typed filename, reason, confirmation; the audit
// is retained) and refresh/validation job requests for the selected subject.

import { useState, type FormEvent } from 'react';
import { Trash2 } from 'lucide-react';
import { ApiError, api, useApi } from '../../../api/client.ts';
import type { DeletionPlan, DocumentItem } from '../../../api/types.ts';
import { useSession } from '../../../app/context.ts';
import { Link } from '../../../app/router.tsx';
import { Dialog } from '../../../components/Dialog.tsx';
import { Async, Badge, ErrorBanner, Loading, Notice, PageHeader } from '../../../components/States.tsx';
import { formatDay } from '../../../lib/time.ts';
import { DocumentFilters, Pager, useDocuments } from '../../clinical/documents/Documents.tsx';
import { JobRequestForm } from '../operations/JobRequestForm.tsx';

export default function Data() {
  const session = useSession();
  const { offset, state } = useDocuments();
  const [target, setTarget] = useState<DocumentItem | null>(null);
  const [done, setDone] = useState<string | null>(null);
  const subjectName = session.subjects.find(item => item.subject_key === session.subject)?.display_name ?? session.subject;
  return <div className="page">
    <PageHeader eyebrow="Admin" title="Data" subtitle={`Documents and derived data of ${subjectName ?? 'the default subject'}.`}/>
    <section className="card"><h2>Refresh and validate</h2>
      <p className="hint">Wellbeing charts read derived tables; after an import, a time-zone change or manual entries, refresh them. Jobs run in the job worker; follow them in <Link to="/admin/operations">Operations</Link>.</p>
      <JobRequestForm kinds={['refresh_wellbeing', 'validate_clinical']}/>
    </section>
    <section className="card"><h2>Delete a filed document</h2>
      <p className="hint">Deleting removes a document from active use; the audit record is retained. Only documents filed from an intake upload can be deleted.</p>
      {done && <Notice tone="success">{done}</Notice>}
      <DocumentFilters/>
      <Async state={state} empty={data => !data.items.length} emptyTitle="No documents found.">{data => <>
        <div className="table-scroll"><table className="data-table">
          <thead><tr><th>Document</th><th>Date</th><th>Origin</th><th><span className="visually-hidden">Actions</span></th></tr></thead>
          <tbody>{data.items.map(item => <tr key={item.document_id}>
            <td><Link to={`/clinical/documents/${item.document_id}`}>{item.filename}</Link><br/><small className="muted">{item.path}</small></td>
            <td>{item.display_date ? formatDay(item.display_date) : '—'}</td>
            <td><Badge tone={item.origin === 'intake_upload' ? 'info' : 'neutral'}>{item.origin === 'intake_upload' ? 'uploaded' : 'imported'}</Badge></td>
            <td><button type="button" className="button small danger-outline" onClick={() => { setDone(null); setTarget(item); }}><Trash2 size={14} aria-hidden/> Delete…</button></td>
          </tr>)}</tbody>
        </table></div>
        <Pager offset={offset} count={data.items.length} next={data.next_offset}/>
      </>}</Async>
    </section>
    <Dialog title="Delete document" open={target !== null} onClose={() => setTarget(null)} wide>
      {target && <DeleteFlow document={target} onDone={message => { setTarget(null); setDone(message); state.reload(); }} onCancel={() => setTarget(null)}/>}
    </Dialog>
  </div>;
}

function DeleteFlow({ document, onDone, onCancel }: { document: DocumentItem; onDone: (message: string) => void; onCancel: () => void }) {
  const plan = useApi<DeletionPlan>(`/api/admin/documents/${document.document_id}/deletion`);
  const [typed, setTyped] = useState('');
  const [reason, setReason] = useState('');
  const [confirmed, setConfirmed] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const [busy, setBusy] = useState(false);
  if (plan.error) return <ErrorBanner error={plan.error} onRetry={plan.reload}/>;
  if (!plan.data) return <Loading label="Loading the deletion plan…"/>;
  const data = plan.data;
  const matches = typed === data.filename;
  const submit = async (event: FormEvent) => {
    event.preventDefault();
    setBusy(true); setError(null);
    try {
      await api.post(`/api/admin/documents/${data.document_id}/delete`, {
        source_sha256: data.source_sha256, revision: data.revision, proposal_sha256: data.proposal_sha256, accepted: data.accepted,
        filename: typed, reason: reason.trim(), confirmed: true });
      onDone(`${data.filename} was removed from active use; the audit record is retained.`);
    } catch (caught) {
      setError(caught);
      if (caught instanceof ApiError && caught.code === 'deletion_conflict') plan.reload();
    } finally { setBusy(false); }
  };
  return <div className="deletion">
    <dl className="meta-grid">
      <div className="span-2"><dt>Filename</dt><dd><strong>{data.filename}</strong></dd></div>
      <div><dt>Document</dt><dd>{data.document_id}</dd></div>
      <div><dt>Mapped results affected</dt><dd>{data.affected_mapped_results}</dd></div>
      <div className="span-2"><dt>SHA-256</dt><dd><code className="wrap">{data.source_sha256}</code></dd></div>
    </dl>
    {!data.can_delete ? <>
      <Notice tone="warning"><strong>This document cannot be deleted.</strong> {data.protected_message ?? data.protected_reason}</Notice>
      <div className="form-actions"><button type="button" className="button" onClick={onCancel}>Close</button></div>
    </> : <form className="form-grid single" onSubmit={submit}>
      <label>Type the filename <strong>{data.filename}</strong> to confirm
        <input value={typed} onChange={event => setTyped(event.target.value)} autoComplete="off" spellCheck={false} aria-invalid={typed !== '' && !matches}/></label>
      {typed !== '' && !matches && <p className="hint error-text">The filename does not match.</p>}
      <label>Reason<input required minLength={5} maxLength={500} value={reason} onChange={event => setReason(event.target.value)}/></label>
      <label className="check"><input type="checkbox" checked={confirmed} onChange={event => setConfirmed(event.target.checked)}/> I understand the document leaves the library and its mapped results stop counting</label>
      {error !== null && <ErrorBanner error={error} title="Not deleted."/>}
      <div className="form-actions"><button type="button" className="button" onClick={onCancel}>Cancel</button>
        <button type="submit" className="button danger" disabled={!matches || !confirmed || reason.trim().length < 5 || busy}>{busy ? 'Deleting…' : 'Delete document'}</button></div>
    </form>}
  </div>;
}
