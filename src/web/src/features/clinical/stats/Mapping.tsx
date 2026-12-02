// Clinical › Clinical stats › Lab name assignments (docs/spec/clinical-stats.md §3). Lab lines of
// accepted intake documents join a metric through a mapping of their exact context (test name,
// unit, specimen, method, laboratory, reference text); imported reports through a link of their
// metric key. Assign once; later documents with the same lab name join on acceptance.

import { useMemo, useState, type FormEvent } from 'react';
import { ArrowLeft } from 'lucide-react';
import { api, useApi } from '../../../api/client.ts';
import { useSession } from '../../../app/context.ts';
import { Link } from '../../../app/router.tsx';
import { Dialog } from '../../../components/Dialog.tsx';
import { Async, Badge, ErrorBanner, PageHeader } from '../../../components/States.tsx';
import { dateTime } from '../../../lib/format.ts';
import { formatDay } from '../../../lib/time.ts';

type Context = { alias: string; unit: string | null; specimen: string | null; method: string | null; laboratory: string | null; reference_text: string | null };
type Group = { context: Context; count: number; first_date: string | null; last_date: string | null;
  examples: { result_text: string; date: string | null; filename: string; document_id: string }[];
  existing: { mapping_id: string; version: number; canonical_metric: string }[] };
type Overview = {
  unmapped: Group[];
  observation_metrics: { metric: string; units: string[]; count: number; first_date: string | null; last_date: string | null }[];
  mappings: { mapping_id: string; version: number; canonical_metric: string; context: Context; reviewer: string; decided_at: string; applied_count: number }[];
  links: { id: number; observation_metric: string; canonical_metric: string; created_by: string; created_at: string }[];
  panel: { key: string; label: string; display_unit: string; accepted_units: string[] }[];
};

const day = (value: string | null) => (value ? formatDay(value) : '—');

function contextDetail(context: Context): string {
  return [context.laboratory, context.specimen, context.method, context.reference_text && `ref. ${context.reference_text}`]
    .filter(Boolean).join(' · ');
}

function MetricPicker({ panel, value, onChange }: { panel: Overview['panel']; value: string; onChange: (value: string) => void }) {
  const known = panel.some(p => p.key === value);
  return <span className="inline-controls">
    <select value={known ? value : value ? 'other' : ''} onChange={e => onChange(e.target.value === 'other' ? 'lab.' : e.target.value)} aria-label="Metric">
      <option value="">choose a metric…</option>
      {panel.map(p => <option key={p.key} value={p.key}>{p.label} ({p.display_unit})</option>)}
      <option value="other">another metric (key)…</option>
    </select>
    {!known && value && <input aria-label="Metric key" value={value} pattern="[a-z][a-z0-9_.]*" onChange={e => onChange(e.target.value.trim())}/>}
  </span>;
}

export default function Mapping() {
  const session = useSession();
  const state = useApi<Overview>('/api/clinical/mappings');
  return <div className="page">
    <Link to="/clinical/stats" className="back-link"><ArrowLeft size={15} aria-hidden/> Clinical stats</Link>
    <PageHeader eyebrow="Clinical stats" title="Lab name assignments" subtitle="Tell Health Assist which lab tests are the same measurement, so values from all reports are combined."/>
    <Async state={state} loadingLabel="Loading lab names…">{data => <Body data={data} canWrite={session.canWrite} reload={state.reload}/>}</Async>
  </div>;
}

function Body({ data, canWrite, reload }: { data: Overview; canWrite: boolean; reload: () => void }) {
  const unitFit = (group: Group, key: string) => {
    const metric = data.panel.find(p => p.key === key);
    const unit = (group.context.unit ?? '').toLowerCase().replace(/\s/g, '').replace(',', '.').replace('²', '2');
    return !metric || metric.accepted_units.some(u => unit.startsWith(u));
  };
  return <>
    <section className="card" aria-labelledby="unmapped-title">
      <h2 id="unmapped-title">Lab names from your documents ({data.unmapped.length})</h2>
      <p className="hint">Each row is one exact way a lab reported a test: name, unit and, when printed, laboratory, specimen, method and
        reference range. Assign the rows that measure the same thing to one metric. Only the same unit family is combined; values are
        read exactly as written (&lt; and &gt; stay limits; text that is not a plain number is left out).</p>
      {data.unmapped.length ? <UnmappedTable data={data} canWrite={canWrite} reload={reload} unitFit={unitFit}/>
        : <p className="muted">Every lab name from your accepted documents is assigned.</p>}
    </section>
    <section className="card" aria-labelledby="imported-title">
      <h2 id="imported-title">Imported report metrics ({data.observation_metrics.length})</h2>
      <p className="hint">Metrics from imported reports whose name is not one of the panel metrics. Link one to a panel metric to combine it.</p>
      {data.observation_metrics.length ? <table className="data-table compact">
        <thead><tr><th>Metric</th><th>Units</th><th>Values</th><th>Dates</th>{canWrite && <th>Link to</th>}</tr></thead>
        <tbody>{data.observation_metrics.map(row => <ObservationRow key={row.metric} row={row} panel={data.panel} canWrite={canWrite} reload={reload}/>)}</tbody>
      </table> : <p className="muted">Nothing to link.</p>}
    </section>
    <section className="card" aria-labelledby="active-title">
      <h2 id="active-title">Assignments in use</h2>
      {data.mappings.length + data.links.length === 0 ? <p className="muted">None yet.</p> : <table className="data-table compact">
        <thead><tr><th>Metric</th><th>Lab name or imported metric</th><th>Lines</th><th>By</th>{canWrite && <th/>}</tr></thead>
        <tbody>
          {data.mappings.map(m => <tr key={m.mapping_id}><td>{data.panel.find(p => p.key === m.canonical_metric)?.label ?? m.canonical_metric}</td>
            <td><strong>{m.context.alias}</strong> {m.context.unit ?? '(no unit)'}<br/><small className="muted">{contextDetail(m.context)}</small></td>
            <td>{m.applied_count}</td><td>{m.reviewer}<br/><small className="muted">{dateTime(m.decided_at)}</small></td>
            {canWrite && <td><Revoke path={`/api/clinical/mappings/${m.mapping_id}/versions/${m.version}/revoke`} reload={reload}/></td>}</tr>)}
          {data.links.map(l => <tr key={`link-${l.id}`}><td>{data.panel.find(p => p.key === l.canonical_metric)?.label ?? l.canonical_metric}</td>
            <td><code>{l.observation_metric}</code> <Badge tone="neutral">imported</Badge></td><td>—</td>
            <td>{l.created_by}<br/><small className="muted">{dateTime(l.created_at)}</small></td>
            {canWrite && <td><Revoke path={`/api/clinical/metric-links/${l.id}/revoke`} reload={reload}/></td>}</tr>)}
        </tbody></table>}
    </section>
  </>;
}

function UnmappedTable({ data, canWrite, reload, unitFit }: { data: Overview; canWrite: boolean; reload: () => void;
  unitFit: (group: Group, key: string) => boolean }) {
  const [chosen, setChosen] = useState<Set<number>>(new Set());
  const [metric, setMetric] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const selected = useMemo(() => data.unmapped.filter((_, i) => chosen.has(i)), [data.unmapped, chosen]);
  const misfit = selected.filter(g => !unitFit(g, metric));
  const toggle = (index: number) => setChosen(current => { const next = new Set(current); if (next.has(index)) next.delete(index); else next.add(index); return next; });
  const selectSameName = (index: number) => {
    const name = data.unmapped[index].context.alias.toLowerCase();
    setChosen(new Set(data.unmapped.flatMap((g, i) => g.context.alias.toLowerCase() === name ? [i] : [])));
  };
  const submit = async (event: FormEvent) => {
    event.preventDefault();
    setBusy(true); setError(null);
    try {
      await api.post('/api/clinical/mappings', { contexts: selected.map(g => g.context), canonical_metric: metric });
      setChosen(new Set()); setMetric(''); reload();
    } catch (caught) { setError(caught); } finally { setBusy(false); }
  };
  return <>
    <div className="table-scroll"><table className="data-table compact">
      <thead><tr>{canWrite && <th/>}<th>Lab name</th><th>Unit</th><th>Lines</th><th>Dates</th><th>Examples</th></tr></thead>
      <tbody>{data.unmapped.map((group, index) => <tr key={index}>
        {canWrite && <td><input type="checkbox" aria-label={`Select ${group.context.alias}`} checked={chosen.has(index)} onChange={() => toggle(index)}/></td>}
        <td><strong>{group.context.alias}</strong>{canWrite && <> <button type="button" className="link-button small" onClick={() => selectSameName(index)}>all variants</button></>}
          {contextDetail(group.context) && <><br/><small className="muted">{contextDetail(group.context)}</small></>}
          {group.existing.length > 0 && <><br/><Badge tone="info">an assignment to {group.existing.map(e => e.canonical_metric).join(', ')} exists; assign to apply it here</Badge></>}</td>
        <td>{group.context.unit ?? <span className="muted">none</span>}</td><td>{group.count}</td>
        <td>{day(group.first_date)}{group.last_date !== group.first_date && <> – {day(group.last_date)}</>}</td>
        <td><small>{group.examples.map((e, i) => <span key={i}>{i > 0 && ' · '}<q>{e.result_text}</q> ({e.filename})</span>)}</small></td>
      </tr>)}</tbody>
    </table></div>
    {canWrite && <form className="inline-form mapping-form" onSubmit={submit}>
      <span>{selected.length} selected → </span>
      <MetricPicker panel={data.panel} value={metric} onChange={setMetric}/>
      <button type="submit" className="button primary" disabled={busy || !selected.length || !/^[a-z][a-z0-9_.]*$/.test(metric)}>{busy ? 'Assigning…' : 'Assign'}</button>
    </form>}
    {misfit.length > 0 && <p className="hint">Unit {misfit.map(g => `“${g.context.unit ?? 'none'}”`).join(', ')} is not one the metric converts; those values would be listed as “unit not accepted”, not drawn.</p>}
    {error !== null && <ErrorBanner error={error} title="Not assigned."/>}
  </>;
}

function ObservationRow({ row, panel, canWrite, reload }: { row: Overview['observation_metrics'][number]; panel: Overview['panel']; canWrite: boolean; reload: () => void }) {
  const [metric, setMetric] = useState('');
  const [error, setError] = useState<unknown>(null);
  const link = async () => {
    setError(null);
    try {
      await api.post('/api/clinical/metric-links', { observation_metric: row.metric, canonical_metric: metric,
        reason: `Imported metric ${row.metric} measures ${metric}` });
      reload();
    } catch (caught) { setError(caught); }
  };
  return <tr><td><code>{row.metric}</code></td><td>{row.units.filter(Boolean).join(', ') || '—'}</td><td>{row.count}</td>
    <td>{day(row.first_date)} – {day(row.last_date)}</td>
    {canWrite && <td><MetricPicker panel={panel} value={metric} onChange={setMetric}/>{' '}
      <button type="button" className="button small" disabled={!/^[a-z][a-z0-9_.]*$/.test(metric) || metric === row.metric} onClick={() => void link()}>Link</button>
      {error !== null && <ErrorBanner error={error}/>}</td>}</tr>;
}

function Revoke({ path, reload }: { path: string; reload: () => void }) {
  const [open, setOpen] = useState(false);
  const [reason, setReason] = useState('');
  const [error, setError] = useState<unknown>(null);
  const submit = async (event: FormEvent) => {
    event.preventDefault();
    try { await api.post(path, { reason: reason.trim() }); setOpen(false); reload(); } catch (caught) { setError(caught); }
  };
  return <>
    <button type="button" className="button small" onClick={() => setOpen(true)}>Revoke…</button>
    <Dialog title="Revoke this assignment" open={open} onClose={() => setOpen(false)}>
      <form className="dialog-form" onSubmit={submit}>
        <p>Its values leave Clinical stats. Nothing is deleted; you can assign the lab name again.</p>
        <label>Reason<textarea rows={2} minLength={5} maxLength={2000} required value={reason} onChange={e => setReason(e.target.value)}/></label>
        {error !== null && <ErrorBanner error={error} title="Not revoked."/>}
        <div className="form-actions"><button type="submit" className="button primary" disabled={reason.trim().length < 5}>Revoke</button></div>
      </form>
    </Dialog>
  </>;
}
