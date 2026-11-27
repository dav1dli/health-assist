// Admin › Intake: the approval queue, read-only (decisions move to the web-first intake
// rework). Filters and paging are kept in the URL.

import { useState, type FormEvent } from 'react';
import { Search } from 'lucide-react';
import { useApi } from '../../../api/client.ts';
import type { IntakeItem } from '../../../api/types.ts';
import { Link, setQuery, useLocation } from '../../../app/router.tsx';
import { Async, Badge, Notice, PageHeader } from '../../../components/States.tsx';
import { dateTime } from '../../../lib/format.ts';
import { formatDay } from '../../../lib/time.ts';

const KINDS = ['laboratory', 'prescription', 'pharmacy_receipt', 'other'];
const PAGE = 50;

export default function Intake() {
  const { search } = useLocation();
  const offset = Math.max(0, Number(search.get('offset') ?? 0) || 0);
  const [query, setText] = useState(search.get('q') ?? '');
  const [kind, setKind] = useState(search.get('kind') ?? '');
  const queue = useApi<{ items: IntakeItem[]; limit: number; offset: number }>('/api/admin/intake/queue', {
    query: search.get('q'), kind: search.get('kind'), start: search.get('start'), end: search.get('end'), limit: PAGE, offset });
  const submit = (event: FormEvent) => { event.preventDefault(); setQuery({ q: query.trim() || null, kind: kind || null, offset: null }); };
  return <div className="page">
    <PageHeader eyebrow="Admin" title="Intake" subtitle="Uploaded documents and their extracted proposals."/>
    <Notice>Read-only for now: review decisions will move to the web-first intake rework.</Notice>
    <form className="filterbar" role="search" onSubmit={submit}>
      <label className="searchbox"><Search size={15} aria-hidden/><span className="visually-hidden">Search uploads</span>
        <input type="search" maxLength={200} placeholder="Search filename or title" value={query} onChange={event => setText(event.target.value)}/></label>
      <label className="filter-control">Kind<select value={kind} onChange={event => setKind(event.target.value)}><option value="">any</option>
        {KINDS.map(item => <option key={item} value={item}>{item.replace(/_/g, ' ')}</option>)}</select></label>
      <button type="submit" className="button">Apply</button>
    </form>
    <Async state={queue} empty={data => !data.items.length} emptyTitle="No uploads in the queue." loadingLabel="Loading the queue…">{data => <>
      <div className="table-scroll card flush"><table className="data-table">
        <thead><tr><th>Upload</th><th>Date</th><th>Kind</th><th>Revision</th><th>Status</th><th>Received</th></tr></thead>
        <tbody>{data.items.map(item => <tr key={item.document_id}>
          <td><Link to={`/admin/intake/${item.document_id}`}><strong>{item.title ?? item.filename}</strong></Link><br/><small className="muted">{item.filename}</small></td>
          <td>{item.display_date ? formatDay(item.display_date) : '—'}</td><td>{item.kind?.replace(/_/g, ' ') ?? '—'}</td><td>{item.revision ?? '—'}</td>
          <td><Badge tone={item.accepted ? 'good' : item.status === 'rejected' ? 'bad' : 'warn'}>{item.status.replace(/_/g, ' ')}</Badge>
            {item.clarification_count > 0 && <Badge tone="warn">{item.clarification_count} caveats</Badge>}</td>
          <td>{dateTime(item.received_at)}</td></tr>)}</tbody>
      </table></div>
      <nav className="pagination" aria-label="Pages"><span>{offset + 1}–{offset + data.items.length}</span><div>
        <button type="button" className="button small" disabled={!offset} onClick={() => setQuery({ offset: offset > PAGE ? String(offset - PAGE) : null })}>Previous</button>
        <button type="button" className="button small" disabled={data.items.length < PAGE} onClick={() => setQuery({ offset: String(offset + PAGE) })}>Next</button></div></nav>
    </>}</Async>
  </div>;
}
