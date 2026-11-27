// Clinical › Documents: filed documents with search and filters (kept in the URL), paged.

import { useState, type FormEvent } from 'react';
import { FileText, Search } from 'lucide-react';
import { useApi } from '../../../api/client.ts';
import type { DocumentList } from '../../../api/types.ts';
import { Link, setQuery, useLocation } from '../../../app/router.tsx';
import { Async, Badge, PageHeader } from '../../../components/States.tsx';
import { formatDay } from '../../../lib/time.ts';

const PAGE = 50;

export function DocumentFilters({ basePath = '' }: { basePath?: string }) {
  const { search } = useLocation();
  const [query, setText] = useState(search.get('q') ?? '');
  const [kind, setKind] = useState(search.get('kind') ?? '');
  const [start, setStart] = useState(search.get('start') ?? '');
  const [end, setEnd] = useState(search.get('end') ?? '');
  const submit = (event: FormEvent) => {
    event.preventDefault();
    setQuery({ q: query.trim() || null, kind: kind.trim() || null, start: start || null, end: end || null, offset: null });
  };
  return <form className="filterbar" onSubmit={submit} role="search" data-base={basePath}>
    <label className="searchbox"><Search size={15} aria-hidden/><span className="visually-hidden">Search documents</span>
      <input type="search" placeholder="Search filename, path or text" maxLength={200} value={query} onChange={event => setText(event.target.value)}/></label>
    <label className="filter-control">Kind<input value={kind} maxLength={100} placeholder="any" onChange={event => setKind(event.target.value)}/></label>
    <label className="filter-control">From<input type="date" value={start} onChange={event => setStart(event.target.value)}/></label>
    <label className="filter-control">To<input type="date" value={end} onChange={event => setEnd(event.target.value)}/></label>
    <button type="submit" className="button">Apply</button>
  </form>;
}

export function useDocuments() {
  const { search } = useLocation();
  const offset = Math.max(0, Number(search.get('offset') ?? 0) || 0);
  return { offset, state: useApi<DocumentList>('/api/clinical/documents', {
    query: search.get('q'), kind: search.get('kind'), start: search.get('start'), end: search.get('end'), limit: PAGE, offset }) };
}

export function Pager({ offset, count, next }: { offset: number; count: number; next: number | null }) {
  if (!offset && next === null) return null;
  return <nav className="pagination" aria-label="Pages">
    <span>{count ? `${offset + 1}–${offset + count}` : 'none'}</span>
    <div>
      <button type="button" className="button small" disabled={!offset} onClick={() => setQuery({ offset: offset > PAGE ? String(offset - PAGE) : null })}>Previous</button>
      <button type="button" className="button small" disabled={next === null} onClick={() => setQuery({ offset: String(next) })}>Next</button>
    </div>
  </nav>;
}

export default function Documents() {
  const { offset, state } = useDocuments();
  return <div className="page">
    <PageHeader eyebrow="Clinical" title="Documents" subtitle="Filed medical documents and their originals."/>
    <DocumentFilters/>
    <Async state={state} empty={data => !data.items.length} emptyTitle="No documents found." loadingLabel="Loading documents…">{data => <>
      <div className="table-scroll card flush"><table className="data-table">
        <thead><tr><th>Document</th><th>Date</th><th>Kind</th><th>Records</th><th>Values</th><th>Origin</th></tr></thead>
        <tbody>{data.items.map(item => <tr key={item.document_id}>
          <td><Link to={`/clinical/documents/${item.document_id}`} className="doc-link"><FileText size={16} aria-hidden/>
            <span><strong>{item.filename}</strong><small>{item.path}</small></span></Link></td>
          <td>{item.display_date ? formatDay(item.display_date) : '—'}</td><td>{item.kind.replace(/_/g, ' ')}</td>
          <td>{item.record_count}</td><td>{item.observation_count}</td>
          <td><Badge tone={item.origin === 'intake_upload' ? 'info' : 'neutral'}>{item.origin === 'intake_upload' ? 'uploaded' : 'imported'}</Badge></td>
        </tr>)}</tbody>
      </table></div>
      <Pager offset={offset} count={data.items.length} next={data.next_offset}/>
    </>}</Async>
  </div>;
}
