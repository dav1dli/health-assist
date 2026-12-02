// Clinical › Intake: upload documents (user, admin) and the queue of uploads in progress or
// awaiting a decision. The queue refreshes itself while extractions or drafts are running.
// Filters and paging are kept in the URL.

import { useEffect, useRef, useState, type DragEvent, type FormEvent } from 'react';
import { Search, Upload } from 'lucide-react';
import { errorText, uploadFile, useApi } from '../../../api/client.ts';
import type { IntakeItem, IntakeStatus, UploadResult } from '../../../api/types.ts';
import { useSession } from '../../../app/context.ts';
import { Link, setQuery, useLocation } from '../../../app/router.tsx';
import { Async, Badge, Notice, PageHeader } from '../../../components/States.tsx';
import { seenRevision } from '../../../lib/seen.ts';
import { dateTime } from '../../../lib/format.ts';
import { formatDay } from '../../../lib/time.ts';

const KINDS = ['laboratory', 'prescription', 'pharmacy_receipt', 'other'];
const PAGE = 50;
const MAX_BYTES = 10 * 1024 * 1024;
const ACCEPT = '.pdf,.jpg,.jpeg,.png,.md,application/pdf,image/jpeg,image/png,text/markdown';
export const RUNNING: IntakeStatus[] = ['extracting', 'draft_requested', 'drafting'];

export const STATUS: Record<IntakeStatus, { label: string; tone: 'neutral' | 'good' | 'warn' | 'bad' | 'info' }> = {
  extracting: { label: 'reading text…', tone: 'info' },
  extraction_failed: { label: 'text not readable', tone: 'bad' },
  draft_requested: { label: 'draft requested', tone: 'info' },
  drafting: { label: 'agent drafting…', tone: 'info' },
  draft_failed: { label: 'draft failed', tone: 'bad' },
  awaiting_draft: { label: 'needs a draft', tone: 'warn' },
  pending: { label: 'ready for review', tone: 'warn' },
  needs_review: { label: 'deferred', tone: 'warn' },
  rejected: { label: 'rejected', tone: 'bad' },
  accepted: { label: 'accepted', tone: 'good' },
};

export default function Intake() {
  const session = useSession();
  const { search } = useLocation();
  const offset = Math.max(0, Number(search.get('offset') ?? 0) || 0);
  const [query, setText] = useState(search.get('q') ?? '');
  const [kind, setKind] = useState(search.get('kind') ?? '');
  const queue = useApi<{ items: IntakeItem[]; limit: number; offset: number }>('/api/intake/queue', {
    query: search.get('q'), kind: search.get('kind'), start: search.get('start'), end: search.get('end'), limit: PAGE, offset });
  const running = !!queue.data?.items.some(item => RUNNING.includes(item.status));
  useEffect(() => {
    if (!running) return;
    const timer = setInterval(queue.reload, 4000);
    return () => clearInterval(timer);
  }, [running, queue.reload]);
  const submit = (event: FormEvent) => { event.preventDefault(); setQuery({ q: query.trim() || null, kind: kind || null, offset: null }); };
  return <div className="page">
    <PageHeader eyebrow="Clinical" title="Intake" subtitle="Upload documents, review the extracted facts and file them into the record."/>
    {session.canWrite && <UploadCard onUploaded={queue.reload}/>}
    <form className="filterbar" role="search" onSubmit={submit}>
      <label className="searchbox"><Search size={15} aria-hidden/><span className="visually-hidden">Search uploads</span>
        <input type="search" maxLength={200} placeholder="Search filename or title" value={query} onChange={event => setText(event.target.value)}/></label>
      <label className="filter-control">Kind<select value={kind} onChange={event => setKind(event.target.value)}><option value="">any</option>
        {KINDS.map(item => <option key={item} value={item}>{item.replace(/_/g, ' ')}</option>)}</select></label>
      <button type="submit" className="button">Apply</button>
    </form>
    <Async state={queue} empty={data => !data.items.length} emptyTitle="Nothing in the intake queue." loadingLabel="Loading the queue…">{data => <>
      <div className="table-scroll card flush"><table className="data-table">
        <thead><tr><th>Upload</th><th>Date</th><th>Kind</th><th>Revision</th><th>Status</th><th>Received</th></tr></thead>
        <tbody>{data.items.map(item => <tr key={item.document_id}>
          <td><Link to={`/clinical/intake/${item.document_id}`}><strong>{item.title ?? item.filename}</strong></Link><br/><small className="muted">{item.filename}</small></td>
          <td>{item.display_date ? formatDay(item.display_date) : '—'}</td><td>{item.kind?.replace(/_/g, ' ') ?? '—'}</td><td>{item.revision ?? '—'}</td>
          <td><Badge tone={STATUS[item.status]?.tone ?? 'neutral'}>{STATUS[item.status]?.label ?? item.status}</Badge>
            {item.revision !== null && (seenRevision(item.document_id) ?? 0) < item.revision && item.status !== 'drafting'
              && item.status !== 'draft_requested' && <Badge tone="info">new revision</Badge>}
            {item.clarification_count > 0 && <Badge tone="warn">{item.clarification_count} open questions</Badge>}
            {item.review_intent_count > 0 && <Badge tone="info">Telegram choice to confirm</Badge>}</td>
          <td>{dateTime(item.received_at)}</td></tr>)}</tbody>
      </table></div>
      <nav className="pagination" aria-label="Pages"><span>{offset + 1}–{offset + data.items.length}</span><div>
        <button type="button" className="button small" disabled={!offset} onClick={() => setQuery({ offset: offset > PAGE ? String(offset - PAGE) : null })}>Previous</button>
        <button type="button" className="button small" disabled={data.items.length < PAGE} onClick={() => setQuery({ offset: String(offset + PAGE) })}>Next</button></div></nav>
    </>}</Async>
  </div>;
}

type Sent = { name: string; result?: UploadResult; error?: string };

function UploadCard({ onUploaded }: { onUploaded: () => void }) {
  const input = useRef<HTMLInputElement>(null);
  const [sent, setSent] = useState<Sent[]>([]);
  const [busy, setBusy] = useState(false);
  const [over, setOver] = useState(false);
  const send = async (files: File[]) => {
    if (!files.length) return;
    setBusy(true);
    const results: Sent[] = [];
    for (const file of files) {
      if (file.size > MAX_BYTES) { results.push({ name: file.name, error: 'larger than 10 MiB' }); continue; }
      try {
        results.push({ name: file.name, result: await uploadFile<UploadResult>('/api/intake/uploads', file, { filename: file.name }) });
      } catch (caught) {
        results.push({ name: file.name, error: errorText(caught) });
      }
      setSent([...results]);
    }
    setSent(results);
    setBusy(false);
    if (input.current) input.current.value = '';
    onUploaded();
  };
  const drop = (event: DragEvent) => { event.preventDefault(); setOver(false); void send(Array.from(event.dataTransfer.files)); };
  return <section className="card upload-card" aria-labelledby="upload-title">
    <h2 id="upload-title">Upload documents</h2>
    <div className={`dropzone${over ? ' over' : ''}`} onDragOver={event => { event.preventDefault(); setOver(true); }}
      onDragLeave={() => setOver(false)} onDrop={drop}>
      <Upload size={22} aria-hidden/>
      <p>Drop files here or <label className="link-button">choose files<input ref={input} type="file" multiple accept={ACCEPT}
        className="visually-hidden" disabled={busy} onChange={event => void send(Array.from(event.target.files ?? []))}/></label></p>
      <p className="hint">PDF, JPEG, PNG or Markdown (.md), at most 10 MiB each. The text is read on this server (no outside service);
        nothing is filed until you review and accept it.</p>
    </div>
    {busy && <p className="muted">Uploading…</p>}
    {sent.length > 0 && <ul className="upload-results">{sent.map((item, index) => <li key={index}>
      {item.result ? <><Link to={`/clinical/intake/${item.result.document_id}`}>{item.result.filename}</Link>{' '}
        {item.result.duplicate ? <Badge tone="neutral">already uploaded</Badge> : <Badge tone="good">uploaded</Badge>}</>
        : <>{item.name} <Badge tone="bad">not uploaded</Badge> <span className="muted">{item.error}</span></>}
    </li>)}</ul>}
    {sent.some(item => item.result && !item.result.duplicate) && <Notice>The text is being read; the queue updates by itself.</Notice>}
  </section>;
}
