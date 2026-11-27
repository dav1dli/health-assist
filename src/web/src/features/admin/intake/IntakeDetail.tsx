// Admin › Intake › one upload: metadata, the original, the latest proposal and decisions.

import { ArrowLeft } from 'lucide-react';
import { apiUrl, useApi } from '../../../api/client.ts';
import type { IntakeDetail as Detail } from '../../../api/types.ts';
import { Link } from '../../../app/router.tsx';
import { Async, Badge, ErrorBanner, PageHeader } from '../../../components/States.tsx';
import { OriginalViewer } from '../../../components/Viewers.tsx';
import { dateTime, shortHash } from '../../../lib/format.ts';

const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

function Payload({ value }: { value: unknown }) {
  if (value === null || typeof value !== 'object') return <span>{value === null ? '—' : String(value)}</span>;
  if (Array.isArray(value)) return value.length ? <ol className="payload-list">{value.map((item, index) => <li key={index}><Payload value={item}/></li>)}</ol> : <span>none</span>;
  return <dl className="payload">{Object.entries(value).map(([key, item]) => <div key={key}><dt>{key.replace(/_/g, ' ')}</dt><dd><Payload value={item}/></dd></div>)}</dl>;
}

export default function IntakeDetail({ params }: { params: Record<string, string> }) {
  const valid = UUID.test(params.id);
  const detail = useApi<Detail>(valid ? `/api/admin/intake/documents/${params.id}` : null);
  return <div className="page">
    <Link to="/admin/intake" className="back-link"><ArrowLeft size={15} aria-hidden/> Intake</Link>
    {!valid ? <ErrorBanner error={new Error('This is not an upload address.')}/> : <Async state={detail} loadingLabel="Loading the upload…">{data => <>
      <PageHeader eyebrow="Upload" title={data.filename} subtitle={<>{data.media_type} · {data.bytes.toLocaleString('en-GB')} bytes{data.page_count ? ` · ${data.page_count} pages` : ''}
        {' '}<Badge tone={data.original_verified ? 'good' : 'bad'}>{data.original_verified ? 'original verified' : 'original not verified'}</Badge></>}/>
      <dl className="meta-grid">
        <div><dt>Received</dt><dd>{dateTime(data.received_at)}</dd></div>
        <div><dt>Extraction</dt><dd>{data.extraction_method ?? '—'}</dd></div>
        <div className="span-2"><dt>SHA-256</dt><dd><code className="wrap">{data.source_sha256}</code></dd></div>
      </dl>
      <div className="split">
        <section className="card pane" aria-label="Original"><h2>Original</h2>
          <OriginalViewer src={apiUrl(`/api/admin/intake/documents/${data.document_id}/original`)} mediaType={data.media_type} filename={data.filename}/></section>
        <section className="card pane"><h2>Latest proposal</h2>
          {data.proposal ? <><p className="hint">Revision {data.proposal.revision} · {shortHash(data.proposal.sha256)} · {dateTime(data.proposal.created_at)}
            {!data.proposal.hash_verified && ' · hash as stored (not re-verified)'}</p><Payload value={data.proposal.payload}/></> : <p className="muted">No proposal yet.</p>}
          <h3>Decisions</h3>
          {data.decisions.length ? <table className="data-table compact"><thead><tr><th>Decision</th><th>Revision</th><th>By</th><th>When</th><th>Reason</th></tr></thead>
            <tbody>{data.decisions.map(item => <tr key={item.id}><td><Badge tone={item.decision === 'accept' ? 'good' : 'bad'}>{item.decision}</Badge></td><td>{item.revision}</td>
              <td>{item.reviewer}</td><td>{dateTime(item.decided_at)}</td><td className="wrap">{item.reason}</td></tr>)}</tbody></table> : <p className="muted">No decisions.</p>}
          {data.review_intents.length > 0 && <><h3>Review intents</h3><Payload value={data.review_intents}/></>}
        </section>
      </div>
    </>}</Async>}
  </div>;
}
