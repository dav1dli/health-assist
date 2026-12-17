// Clinical › Clinical stats: the metabolic panel (docs/spec/clinical-stats.md). Per metric the
// values of every report combined (imported reports and mapped intake documents), the latest
// value with its classification, a chart with the classification bands of the cited source,
// and the values as a table. Nothing here is a diagnosis; the page says so.

import { useState } from 'react';
import { useApi } from '../../../api/client.ts';
import { useSession } from '../../../app/context.ts';
import { Link } from '../../../app/router.tsx';
import { LabChart, type HorizontalBand, type LabPoint } from '../../../components/Chart.tsx';
import { Async, Badge, Notice, PageHeader } from '../../../components/States.tsx';
import { formatDay } from '../../../lib/time.ts';

type Band = { lower: string | null; category: string; label: string; tone: Tone };
type Tone = 'good' | 'warn' | 'bad' | 'info';
type Source = { kind: 'reviewed_document' | 'intake_document'; document_id: number | null; path?: string | null; filename?: string | null;
  test_name?: string; result_text?: string; metric?: string };
type Point = { date: string; qualifier: string; value: string; original: { value: string; unit: string | null }; converted: boolean;
  category: string | null; category_label: string | null; tone: Tone | null; sources: Source[] };
export type StatMetric = { key: string; label: string; display_unit: string; decimals: number; bands: Band[]; sex_bands: Record<string, Band[]>;
  goals: { value: string; label: string }[]; source: { name: string; detail: string; url: string }; note: string; accepted_units: string[];
  points: Point[]; latest: Point | null; excluded: { reason: string; count: number }[]; sex: string | null; disclaimer: string };
type Criterion = { key: string; label: string; rule: string; value: string | null; unit: string | null; date: string | null; met: boolean | null };
type Mets = { criteria: Criterion[]; met: number; known: number; threshold: number; source: { name: string; detail: string; url: string }; note: string };
type Panel = { sex: string | null; metrics: StatMetric[]; metabolic_syndrome: Mets; disclaimer: string };
type MappingSummary = { unmapped: { count: number; status: string }[]; needs_decision: number; observation_metrics: unknown[] };

const BAND_FILL: Record<Tone, string> = { good: 'rgb(35 103 75 / 9%)', warn: 'rgb(139 94 0 / 11%)', bad: 'rgb(164 61 53 / 10%)', info: 'rgb(47 93 134 / 9%)' };
const POINT: Record<Tone | 'none', string> = { good: '#23674b', warn: '#b07800', bad: '#a43d35', info: '#2f5d86', none: '#65736e' };

function bandsOf(metric: StatMetric): Band[] {
  return metric.sex && metric.sex_bands[metric.sex] ? metric.sex_bands[metric.sex] : metric.bands;
}

function chartBands(bands: Band[]): HorizontalBand[] {
  return bands.map((band, index) => ({
    from: band.lower === null ? -1e9 : Number(band.lower),
    to: index + 1 < bands.length ? Number(bands[index + 1].lower) : 1e9,
    color: BAND_FILL[band.tone], label: band.label }));
}

function sourceLabel(source: Source): string {
  if (source.kind === 'intake_document') return source.filename ?? 'intake document';
  return source.path?.replace(/^.*\//, '') ?? 'imported report';
}

function SourceLinks({ sources }: { sources: Source[] }) {
  return <>{sources.map((source, index) => <span key={index}>{index > 0 && ' · '}
    {source.document_id ? <Link to={`/clinical/documents/${source.document_id}`}>{sourceLabel(source)}</Link> : sourceLabel(source)}</span>)}</>;
}

function valueText(point: Point, unit: string): string {
  return `${point.qualifier === '=' ? '' : `${point.qualifier} `}${point.value} ${unit}`;
}

export default function ClinicalStats() {
  const session = useSession();
  const panel = useApi<Panel>('/api/clinical/stats');
  const mapping = useApi<MappingSummary>('/api/clinical/mappings');
  const decide = mapping.data?.needs_decision ?? 0;
  const other = mapping.data ? mapping.data.unmapped.filter(g => g.status === 'other').length + mapping.data.observation_metrics.length : 0;
  const assignLink = <Link to="/clinical/stats/mapping">{session.canWrite ? 'Assign lab names' : 'See the lab names'}</Link>;
  return <div className="page">
    <PageHeader eyebrow="Clinical" title="Clinical stats" subtitle="Metabolic health lab values from all your reports, with the classification thresholds of current guidelines."/>
    <Notice tone="warning">Classification thresholds from the cited sources; <strong>not a diagnosis</strong>. A single value does not establish a
      condition: guidelines require confirmation, and results need a clinician's interpretation.</Notice>
    {decide > 0 && <Notice tone="warning"><strong>{decide} lab {decide === 1 ? 'value needs' : 'values need'} a manual assignment.</strong>{' '}
      {decide === 1 ? 'It' : 'They'} could not be assigned to a metric automatically (an ambiguous name such as plain “Glukose” or “CRP”,
      or a unit the metric does not accept), so {decide === 1 ? 'it is' : 'they are'} not shown yet. {assignLink}.</Notice>}
    {other > 0 && <p className="hint">{other} other lab {other === 1 ? 'name has' : 'names have'} no graph here (tests outside this panel).
      {' '}If one of them is a panel test under another name: {assignLink}.</p>}
    <Async state={panel} loadingLabel="Loading lab values…">{data => {
      const shown = data.metrics.filter(m => m.points.length);
      const empty = data.metrics.filter(m => !m.points.length);
      return <>
        {!data.sex && data.metrics.some(m => Object.keys(m.sex_bands).length && m.points.length) &&
          <p className="hint">Biological sex is not set in the Profile: sex-specific thresholds (HDL) use the general values.</p>}
        {!shown.length && <Notice>No lab values for these metrics yet. Assign lab names from your documents to metrics to see them here.</Notice>}
        <MetsCard mets={data.metabolic_syndrome} sex={data.sex}/>
        <div className="stat-grid">{shown.map(metric => <MetricCard key={metric.key} metric={metric}/>)}</div>
        {empty.length > 0 && <p className="muted">No values yet: {empty.map(m => m.label).join(', ')}.</p>}
        <p className="hint"><Link to="/clinical/stats/mapping">Lab name assignments</Link> · Values per test as recorded: <Link to="/clinical/labs">Lab results</Link>.</p>
      </>;
    }}</Async>
  </div>;
}

function MetricCard({ metric }: { metric: StatMetric }) {
  const [showGoals, setShowGoals] = useState(false);
  const [table, setTable] = useState(false);
  const latest = metric.latest;
  const bands = bandsOf(metric);
  const points: LabPoint[] = metric.points.map((p, i) => ({ time: Date.parse(`${p.date}T00:00:00Z`), value: Number(p.value),
    qualifier: p.qualifier, color: POINT[p.tone ?? 'none'], key: `${p.date}-${i}` }));
  const byKey = new Map(points.map((p, i) => [p.key, metric.points[i]]));
  return <section className="card stat-card" aria-labelledby={`stat-${metric.key}`}>
    <div className="stat-head">
      <h2 id={`stat-${metric.key}`}>{metric.label}</h2>
      {latest && <div className="stat-latest">
        <span className="stat-value">{latest.value}<small> {metric.display_unit}</small></span>
        {latest.category_label && <Badge tone={latest.tone === 'bad' ? 'bad' : latest.tone === 'warn' ? 'warn' : latest.tone === 'info' ? 'info' : 'good'}>{latest.category_label}</Badge>}
        <div className="muted">{formatDay(latest.date)} · <SourceLinks sources={latest.sources}/>
          {latest.converted && <> · converted from {latest.original.value} {latest.original.unit}</>}</div>
      </div>}
    </div>
    <LabChart label={`${metric.label} over time`} unit={metric.display_unit} points={points} bands={chartBands(bands)}
      goals={showGoals ? metric.goals.map(g => ({ value: Number(g.value), label: g.label })) : []}
      readout={p => { const v = byKey.get(p.key)!; return <>{formatDay(v.date)} · <strong>{valueText(v, metric.display_unit)}</strong>
        {v.category_label && <> · {v.category_label}</>}{v.converted && <> · from {v.original.value} {v.original.unit}</>} · <SourceLinks sources={v.sources}/></>; }}/>
    <div className="stat-legend">{bands.map(band => <span key={band.category} className="legend-item">
      <i style={{ background: POINT[band.tone] }}/>{band.label}{band.lower !== null && <> ≥ {band.lower}</>}</span>)}
      <span className="legend-item"><i className="hollow"/>limit (&lt;, &gt;)</span></div>
    {metric.goals.length > 0 && <label className="check"><input type="checkbox" checked={showGoals} onChange={e => setShowGoals(e.target.checked)}/>
      Show personal goal lines by cardiovascular risk (ESC/EAS); your clinician determines your risk category.</label>}
    <p className="hint">Thresholds: <a href={metric.source.url} target="_blank" rel="noreferrer">{metric.source.name}</a> ({metric.source.detail}).
      {metric.note && <> {metric.note}</>}</p>
    {metric.excluded.length > 0 && <p className="hint">Not shown: {metric.excluded.map(e => `${e.count} × ${e.reason}`).join('; ')}.</p>}
    <button type="button" className="link-button" onClick={() => setTable(v => !v)}>{table ? 'Hide' : 'Show'} all {metric.points.length} values</button>
    {table && <div className="table-scroll"><table className="data-table compact">
      <thead><tr><th>Date</th><th>Value</th><th>As reported</th><th>Category</th><th>Source</th></tr></thead>
      <tbody>{[...metric.points].reverse().map((p, i) => <tr key={i}><td>{formatDay(p.date)}</td><td className="value">{valueText(p, metric.display_unit)}</td>
        <td>{p.original.value} {p.original.unit}{p.converted && <Badge tone="info">converted</Badge>}</td>
        <td>{p.category_label ?? '—'}</td><td><SourceLinks sources={p.sources}/></td></tr>)}</tbody>
    </table></div>}
  </section>;
}

function MetsCard({ mets, sex }: { mets: Mets; sex: string | null }) {
  const reached = mets.met >= mets.threshold;
  return <section className="card stat-card" aria-labelledby="mets-title">
    <div className="stat-head"><h2 id="mets-title">Metabolic syndrome criteria</h2>
      <div className="stat-latest"><span className="stat-value">{mets.met}<small> of 5 met</small></span>
        {' '}<Badge tone={reached ? 'warn' : 'neutral'}>{reached ? `${mets.threshold} or more criteria` : `fewer than ${mets.threshold}`}</Badge>
        <div className="muted">{mets.known} of 5 could be assessed</div></div></div>
    <table className="data-table compact"><thead><tr><th>Criterion</th><th>Latest value</th><th>Date</th><th>Met</th></tr></thead>
      <tbody>{mets.criteria.map(c => <tr key={c.key}><td>{c.label}<br/><small className="muted">{c.rule}</small></td>
        <td className="value">{c.value ? `${c.value} ${c.unit}` : '—'}</td><td>{c.date ? formatDay(c.date) : '—'}</td>
        <td>{c.met === true ? <Badge tone="warn">met</Badge> : c.met === false ? <Badge tone="good">not met</Badge>
          : c.value ? <Badge tone="neutral">{sex ? 'unknown' : 'set sex in Profile'}</Badge> : <span className="muted">no value</span>}</td></tr>)}</tbody></table>
    <p className="hint">{mets.note} Criteria: <a href={mets.source.url} target="_blank" rel="noreferrer">{mets.source.name}</a> ({mets.source.detail}).
      Waist is a body measurement (Wellbeing › Body › composition).</p>
  </section>;
}
