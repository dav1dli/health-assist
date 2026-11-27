// Clinical › Lab results: the metric list from coverage (with search) and, per metric, the
// trend and the table of values as recorded — qualifiers, units, reference text as printed,
// origin and quality badges. Unverified units/quality are hidden unless toggled. Mapped
// intake-assay results are a separate, labelled series and never pooled with observations.

import { useMemo, useState } from 'react';
import { Search } from 'lucide-react';
import { useApi } from '../../../api/client.ts';
import type { Coverage, LabHistory, LabRow, LabSummary } from '../../../api/types.ts';
import { Link, setQuery, useLocation } from '../../../app/router.tsx';
import { SampleChart } from '../../../components/Chart.tsx';
import { Async, Badge, Empty, ErrorBanner, Loading, PageHeader } from '../../../components/States.tsx';
import { metricLabel, num, plural } from '../../../lib/format.ts';
import { isoTime, sampleSegments } from '../../../lib/plot.ts';
import { formatDay } from '../../../lib/time.ts';

type MetricEntry = { metric: string; units: string[]; count: number; last: string | null; flags: Set<string>; assay: number };

function entries(coverage: Coverage): MetricEntry[] {
  const map = new Map<string, MetricEntry>();
  const get = (metric: string) => {
    let entry = map.get(metric);
    if (!entry) { entry = { metric, units: [], count: 0, last: null, flags: new Set(), assay: 0 }; map.set(metric, entry); }
    return entry;
  };
  for (const item of coverage.items) {
    const entry = get(item.metric);
    if (item.unit && !entry.units.includes(item.unit)) entry.units.push(item.unit);
    entry.count += item.count;
    if (item.last_date && (!entry.last || item.last_date > entry.last)) entry.last = item.last_date;
    if (item.unit_status !== 'confirmed') entry.flags.add('unverified unit');
    if (item.origin !== 'clinical') entry.flags.add(item.origin);
    if (item.qualifier !== '=') entry.flags.add(`${item.qualifier} values`);
  }
  for (const item of coverage.assay_items) {
    const entry = get(item.metric);
    entry.assay += item.count;
    if (item.last_date && (!entry.last || item.last_date > entry.last)) entry.last = item.last_date;
  }
  return [...map.values()].sort((a, b) => metricLabel(a.metric).localeCompare(metricLabel(b.metric)));
}

export default function Labs({ params }: { params: Record<string, string> }) {
  const coverage = useApi<Coverage>('/api/clinical/labs');
  const [query, setSearch] = useState('');
  const list = useMemo(() => coverage.data ? entries(coverage.data) : [], [coverage.data]);
  const shown = list.filter(entry => `${entry.metric} ${metricLabel(entry.metric)}`.toLowerCase().includes(query.trim().toLowerCase()));
  const selected = params.metric ?? null;
  return <div className="page">
    <PageHeader eyebrow="Clinical" title="Lab results" subtitle="Values exactly as recorded in reviewed documents, with their reference ranges as printed."/>
    <div className={`master-detail${selected ? ' has-detail' : ''}`}>
      <aside className="card master" aria-label="Lab metrics">
        <label className="searchbox"><Search size={15} aria-hidden/><span className="visually-hidden">Search lab metrics</span>
          <input type="search" placeholder="Search tests" value={query} onChange={event => setSearch(event.target.value)}/></label>
        <Async state={coverage} empty={() => list.length === 0} emptyTitle="No lab results yet." loadingLabel="Loading lab results…">{() =>
          shown.length ? <ul className="metric-list">{shown.map(entry => <li key={entry.metric}>
            <Link to={`/clinical/labs/${encodeURIComponent(entry.metric)}`} className={entry.metric === selected ? 'active' : ''}
              aria-current={entry.metric === selected ? 'page' : undefined}>
              <strong>{metricLabel(entry.metric)}</strong>
              <span className="muted">{plural(entry.count, 'value')}{entry.assay ? ` · ${entry.assay} intake` : ''}{entry.units.length ? ` · ${entry.units.join(', ')}` : ''}</span>
              <span className="muted">{entry.last ? `last ${formatDay(entry.last)}` : ''}</span>
            </Link></li>)}</ul> : <Empty title="No test matches the search."/>}</Async>
      </aside>
      <div className="detail">{selected ? <MetricDetail metric={selected}/> : <Empty title="Choose a test">Pick a test on the left to see its history.</Empty>}</div>
    </div>
  </div>;
}

function valueText(row: { value_text: string | null; value_num: string | null; qualifier: string }) {
  if (row.value_text) return row.value_text;
  return `${row.qualifier && row.qualifier !== '=' ? `${row.qualifier} ` : ''}${row.value_num ?? '—'}`;
}

function MetricDetail({ metric }: { metric: string }) {
  const { search } = useLocation();
  const unverified = search.get('unverified') === '1';
  const history = useApi<LabHistory>(`/api/clinical/labs/${encodeURIComponent(metric)}/history`, { include_unverified: unverified });
  const summary = useApi<LabSummary>(`/api/clinical/labs/${encodeURIComponent(metric)}/summary`);
  return <section className="card" aria-labelledby="metric-title">
    <div className="detail-heading">
      <div><h2 id="metric-title">{metricLabel(metric)}</h2><code className="muted">{metric}</code></div>
      <label className="check"><input type="checkbox" checked={unverified} onChange={event => setQuery({ unverified: event.target.checked ? '1' : null }, { replace: true })}/>
        Show values with unverified units or quality</label>
    </div>
    {history.error ? <ErrorBanner error={history.error} onRetry={history.reload}/> : !history.data ? <Loading/> : <History data={history.data}/>}
    <h3>Summary per unit</h3>
    {summary.error ? <ErrorBanner error={summary.error}/> : !summary.data ? <Loading/> : summary.data.items.length ? <>
      <table className="data-table compact"><thead><tr><th>Unit</th><th>Values</th><th>Lowest</th><th>Highest</th><th>Sample mean</th></tr></thead>
        <tbody>{summary.data.items.map(item => <tr key={item.unit ?? ''}><td>{item.unit ?? '—'}</td><td>{item.count}</td><td>{item.minimum}</td><td>{item.maximum}</td><td>{num(item.sample_mean, 2)}</td></tr>)}</tbody></table>
      <p className="hint">Only exact measured values with confirmed units count here; estimates, “&lt;”/“&gt;” bounds and text-only values are left out
        {summary.data.excluded_count ? ` (${plural(summary.data.excluded_count, 'value')} excluded)` : ''}. Units are never converted or merged; the mean is not time-weighted.</p>
    </> : <p className="muted">No exact values to summarize.</p>}
  </section>;
}

function History({ data }: { data: LabHistory }) {
  // The trend draws exact measured values only; bounds, estimates and text stay in the table.
  const exact = data.items.filter(row => row.value_num !== null && row.qualifier === '=' && row.origin === 'clinical' && !row.value_text);
  const units = [...new Set(exact.map(row => row.unit ?? ''))];
  const [unit, setUnit] = useState<string | null>(null);
  const chosen = unit !== null && units.includes(unit) ? unit : units[0] ?? null;
  const points = exact.filter(row => (row.unit ?? '') === chosen && row.collection_date)
    .map(row => ({ time: Date.parse(`${row.collection_date}T12:00:00Z`), value: Number(row.value_num) }))
    .filter(point => Number.isFinite(point.time) && Number.isFinite(point.value)).sort((a, b) => a.time - b.time);
  if (!data.items.length && !data.assay_items.length) return <Empty title="No values in reviewed documents.">{data.include_unverified ? '' : 'Values with unverified units or quality are hidden; use the toggle above.'}</Empty>;
  return <>
    {points.length > 0 && <>
      {units.length > 1 && <div className="segmented" role="radiogroup" aria-label="Unit">{units.map(item => <button key={item} type="button" role="radio"
        aria-checked={item === chosen} className={item === chosen ? 'active' : ''} onClick={() => setUnit(item)}>{item || 'no unit'}</button>)}</div>}
      {points.length > 1 ? <SampleChart label={`Trend in ${chosen}`} unit={chosen ?? ''} segments={sampleSegments(points, Number.MAX_SAFE_INTEGER)}
        start={points[0].time - 86400000 * 15} end={points[points.length - 1].time + 86400000 * 15} height={200} color="#7a4fa0"
        tickLabel={time => new Intl.DateTimeFormat('en-GB', { month: 'short', year: '2-digit', timeZone: 'UTC' }).format(time)}
        readout={sample => `${formatDay(isoTime(sample.time)?.slice(0, 10) ?? '')} · ${sample.value} ${chosen}`}/>
        : <p className="muted">One value in {chosen}; a trend needs at least two.</p>}
      <p className="hint">The trend shows exact measured values of one unit; “&lt;”/“&gt;” bounds, estimates and text results appear only in the table.</p>
    </>}
    <div className="table-scroll"><table className="data-table">
      <caption>Reviewed documents ({plural(data.items.length, 'value')}, newest first)</caption>
      <thead><tr><th>Date</th><th>Value</th><th>Unit</th><th>Reference (as printed)</th><th>Status</th><th>Source</th></tr></thead>
      <tbody>{data.items.map(row => <LabTableRow key={row.id} row={row}/>)}</tbody>
    </table></div>
    {data.assay_items.length > 0 && <div className="table-scroll"><table className="data-table assay">
      <caption><Badge tone="info">intake assay</Badge> Mapped results from uploaded documents — a separate series, not pooled with the values above</caption>
      <thead><tr><th>Date</th><th>Test as printed</th><th>Result</th><th>Unit</th><th>Reference</th><th>Laboratory</th></tr></thead>
      <tbody>{data.assay_items.map(row => <tr key={row.id}><td>{row.collection_date ? formatDay(row.collection_date) : '—'}</td><td>{row.test_name}</td>
        <td className="value">{row.result_text}</td><td>{row.unit ?? '—'}</td><td>{row.reference_text ?? '—'}</td><td>{row.laboratory ?? '—'}</td></tr>)}</tbody>
    </table></div>}
  </>;
}

function LabTableRow({ row }: { row: LabRow }) {
  const citation = row.citations[0];
  return <tr>
    <td>{row.collection_date ? formatDay(row.collection_date) : '—'}{row.time_precision !== 'day' && <span className="muted"> ({row.time_precision})</span>}</td>
    <td className="value">{valueText(row)}</td>
    <td>{row.unit ?? '—'}{row.unit_status !== 'confirmed' && <Badge tone="warn" title="The unit could not be verified">unit {row.unit_status}</Badge>}</td>
    <td>{row.reference_text ?? '—'}</td>
    <td>{row.origin !== 'clinical' && <Badge tone="warn">{row.origin}</Badge>}{row.quality_status !== 'valid' && <Badge tone="bad">{row.quality_status}</Badge>}
      {row.origin === 'clinical' && row.quality_status === 'valid' && <Badge tone="good">measured</Badge>}</td>
    <td>{citation ? <span title={`${citation.path} · ${citation.record_key} · sha256 ${citation.sha256}`}>{citation.path.split('/').pop()}</span> : '—'}
      {row.citations.length > 1 && <span className="muted"> +{row.citations.length - 1}</span>}</td>
  </tr>;
}
