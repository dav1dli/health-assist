// Clinical › Documents › one document: metadata and trust note, the original (PDF, image,
// Markdown) next to the stored text (paged), linked observations as recorded and, for
// uploaded documents, the accepted proposal's results.

import { useEffect, useState } from 'react';
import { ArrowLeft } from 'lucide-react';
import { api, apiUrl, useApi } from '../../../api/client.ts';
import type { DocumentDetail as Detail } from '../../../api/types.ts';
import { Link, navigate } from '../../../app/router.tsx';
import { useSession } from '../../../app/context.ts';
import { Async, Badge, ErrorBanner, PageHeader } from '../../../components/States.tsx';
import { OriginalViewer, TextViewer } from '../../../components/Viewers.tsx';
import { dateTime, metricLabel, plural, shortHash } from '../../../lib/format.ts';
import { formatDay } from '../../../lib/time.ts';

const TEXT_PAGE = 8000;

export default function DocumentDetail({ params }: { params: Record<string, string> }) {
  const id = params.id;
  const valid = /^\d{1,18}$/.test(id);
  const detail = useApi<Detail>(valid ? `/api/clinical/documents/${id}` : null, { limit: TEXT_PAGE });
  return <div className="page">
    <Link to="/clinical/documents" className="back-link"><ArrowLeft size={15} aria-hidden/> Documents</Link>
    {!valid ? <ErrorBanner error={new Error('This is not a document address.')}/> :
      <Async state={detail} loadingLabel="Loading the document…">{data => <Body data={data}/>}</Async>}
  </div>;
}

function Body({ data }: { data: Detail }) {
  const [text, setText] = useState(data.text);
  const [next, setNext] = useState(data.next_offset);
  const [error, setError] = useState<unknown>(null);
  const [tab, setTab] = useState<'original' | 'text'>(data.original ? 'original' : 'text');
  useEffect(() => { setText(data.text); setNext(data.next_offset); }, [data]);
  const more = async () => {
    try {
      const page = await api.get<Detail>(`/api/clinical/documents/${data.document_id}`, { offset: next, limit: TEXT_PAGE });
      setText(current => current + page.text);
      setNext(page.next_offset);
    } catch (caught) { setError(caught); }
  };
  const markdown = data.path.toLowerCase().endsWith('.md');
  const original = apiUrl(`/api/clinical/documents/${data.document_id}/original`);
  return <>
    <PageHeader eyebrow="Clinical document" title={data.filename} subtitle={<>{data.kind.replace(/_/g, ' ')} · {data.display_date ? formatDay(data.display_date) : 'no date'} · {plural(data.observation_count, 'value')}</>}
      actions={data.origin !== 'intake_upload' && data.original ? <SendToIntake documentId={data.document_id}/> : undefined}/>
    <dl className="meta-grid">
      <div><dt>Path</dt><dd>{data.path}</dd></div>
      <div><dt>Origin</dt><dd>{data.origin === 'intake_upload' ? 'uploaded through intake' : 'imported from a bundle'}</dd></div>
      <div><dt>Imported</dt><dd>{dateTime(data.imported_at)}</dd></div>
      <div><dt>SHA-256</dt><dd title={data.source_sha256}><code>{shortHash(data.source_sha256, 16)}…</code></dd></div>
    </dl>
    {data.trust_note && <p className="trust-note">{data.trust_note}</p>}
    <div className="split">
      <section className="card pane" aria-label="Document content">
        <div className="tabs small" role="tablist">
          {data.original && <button type="button" role="tab" aria-selected={tab === 'original'} className={`tab${tab === 'original' ? ' active' : ''}`} onClick={() => setTab('original')}>Original</button>}
          <button type="button" role="tab" aria-selected={tab === 'text'} className={`tab${tab === 'text' ? ' active' : ''}`} onClick={() => setTab('text')}>Stored text</button>
        </div>
        {tab === 'original' && data.original ? <OriginalViewer src={original} mediaType={data.original.media_type} filename={data.filename}/> : <>
          {!data.original && <p className="hint">The original file cannot be served for this document; the stored text is shown.</p>}
          {text ? <TextViewer text={text} markdown={markdown}/> : <p className="muted">No stored text.</p>}
          {next !== null && <p><button type="button" className="button small" onClick={() => void more()}>Load more text</button>
            <span className="muted"> {text.length.toLocaleString('en-GB')} of {data.total_chars.toLocaleString('en-GB')} characters</span></p>}
          {error !== null && <ErrorBanner error={error}/>}
        </>}
      </section>
      <section className="card pane" aria-labelledby="linked-title">
        <h2 id="linked-title">Values from this document</h2>
        {data.observations.length ? <div className="table-scroll"><table className="data-table compact">
          <thead><tr><th>Test</th><th>Value</th><th>Reference</th><th>Date</th></tr></thead>
          <tbody>{data.observations.map(row => <tr key={row.id}>
            <td><Link to={`/clinical/labs/${encodeURIComponent(row.metric)}`}>{metricLabel(row.metric)}</Link></td>
            <td className="value">{row.value_text ?? `${row.qualifier !== '=' ? `${row.qualifier} ` : ''}${row.value_num ?? '—'}`} {row.unit}
              {row.unit_status !== 'confirmed' && <Badge tone="warn">unit {row.unit_status}</Badge>}
              {row.origin !== 'clinical' && <Badge tone="warn">{row.origin}</Badge>}{row.quality_status !== 'valid' && <Badge tone="bad">{row.quality_status}</Badge>}</td>
            <td>{row.reference_text ?? '—'}</td><td>{row.collection_date ? formatDay(row.collection_date) : '—'}</td></tr>)}</tbody>
        </table></div> : <p className="muted">No values are linked to this document.</p>}
        {data.observations_truncated && <p className="hint">Only the first 500 values are listed.</p>}
        {data.accepted_proposal && <>
          <h3>Accepted intake proposal</h3>
          <p className="hint">Revision {data.accepted_proposal.revision} · proposal {shortHash(data.accepted_proposal.proposal_sha256)}</p>
          {data.accepted_proposal.laboratory_results.length ? <table className="data-table compact">
            <thead><tr><th>Test as printed</th><th>Result</th><th>Reference</th><th>Date</th></tr></thead>
            <tbody>{data.accepted_proposal.laboratory_results.map((row, index) => <tr key={index}>
              <td>{String(row.test_name ?? '')}</td><td className="value">{String(row.result_text ?? '')} {String(row.unit ?? '')}</td>
              <td>{String(row.reference_text ?? '—')}</td><td>{row.collection_date ? formatDay(String(row.collection_date)) : '—'}</td></tr>)}</tbody>
          </table> : <p className="muted">No laboratory results in the proposal.</p>}
        </>}
      </section>
    </div>
  </>;
}

/** Copy an imported document's original into intake, e.g. to read a lab history table into values. */
function SendToIntake({ documentId }: { documentId: number }) {
  const session = useSession();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<unknown>(null);
  if (!session.canWrite) return null;
  const send = async () => {
    setBusy(true); setError(null);
    try {
      const result = await api.post<{ document_id: string }>(`/api/intake/from-document/${documentId}`, {});
      navigate(`/clinical/intake/${result.document_id}`);
    } catch (caught) { setError(caught); setBusy(false); }
  };
  return <span>
    <button type="button" className="button" disabled={busy} onClick={() => void send()}
      title="Copy this document into Intake, where its lab table can be read into values for review">{busy ? 'Sending…' : 'Send to intake'}</button>
    {error !== null && <ErrorBanner error={error}/>}
  </span>;
}
