// Clinical › Clinical stats › Lab name assignments (docs/spec/clinical-stats.md §3). Lab lines of
// accepted intake documents join a metric through a mapping of their exact context (test name,
// unit, specimen, method, laboratory, reference text); imported reports through a link of their
// metric key. Known panel test names with a fitting unit, and names assigned before with the same
// unit, are assigned automatically when a document is accepted (§3.1); the rest is listed here
// with the reason, and what needs a decision is marked.

import { useMemo, useState, type FormEvent } from 'react';
import { ArrowLeft } from 'lucide-react';
import { api, useApi } from '../../../api/client.ts';
import { useSession } from '../../../app/context.ts';
import { Link } from '../../../app/router.tsx';
import { Dialog } from '../../../components/Dialog.tsx';
import { Async, Badge, ErrorBanner, Notice, PageHeader } from '../../../components/States.tsx';
import { dateTime, plural } from '../../../lib/format.ts';
import { formatDay } from '../../../lib/time.ts';

type Context = { alias: string; unit: string | null; specimen: string | null; method: string | null; laboratory: string | null; reference_text: string | null };
export type GroupStatus = 'assign' | 'needs_decision' | 'revoked' | 'other';
type Group = { context: Context; count: number; first_date: string | null; last_date: string | null;
  status: GroupStatus; suggested: string | null; hint: string;
  examples: { result_text: string; date: string | null; filename: string; document_id: string }[];
  existing: { mapping_id: string; version: number; canonical_metric: string }[] };
type Overview = {
  unmapped: Group[];
  needs_decision: number;
  observation_metrics: { metric: string; units: string[]; count: number; first_date: string | null; last_date: string | null }[];
  mappings: { mapping_id: string; version: number; canonical_metric: string; context: Context; reviewer: string; decided_at: string; applied_count: number;
    created_in: string | null; basis: string | null }[];
  links: { id: number; observation_metric: string; canonical_metric: string; created_by: string; created_at: string }[];
  panel: { key: string; label: string; display_unit: string; accepted_units: string[] }[];
};

const day = (value: string | null) => (value ? formatDay(value) : '—');

const STATUS: Record<GroupStatus, { label: string; tone: 'warn' | 'info' | 'neutral' }> = {
  needs_decision: { label: 'needs your decision', tone: 'warn' },
  assign: { label: 'can be assigned automatically', tone: 'info' },
  revoked: { label: 'assignment revoked', tone: 'neutral' },
  other: { label: 'no graph', tone: 'neutral' },
};
const ORDER: Record<GroupStatus, number> = { needs_decision: 0, assign: 1, revoked: 2, other: 3 };

/** The comparable form of a printed unit (same rules as the backend's normalize_unit). */
function normalUnit(unit: string | null | undefined): string {
  return (unit ?? '').toLowerCase().replace(/\s/g, '').replace(/,/g, '.').replace(/²/g, '2')
    .replace(/(krea|creat|kreatinin|creatinine)$/, '').replace(/^mg\/100ml$/, 'mg/dl');
}

/** Whether every one of the units can be converted by the panel metric (unknown metrics: yes). */
function unitsFit(panel: Overview['panel'], key: string, units: (string | null)[]): boolean {
  const metric = panel.find(p => p.key === key);
  return !metric || units.every(unit => metric.accepted_units.includes(normalUnit(unit)));
}

function contextDetail(context: Context): string {
  return [context.laboratory, context.specimen, context.method, context.reference_text && `ref. ${context.reference_text}`]
    .filter(Boolean).join(' · ');
}

function MetricPicker({ panel, value, onChange, units = [] }: { panel: Overview['panel']; value: string; onChange: (value: string) => void;
  units?: (string | null)[] }) {
  const known = panel.some(p => p.key === value);
  return <span className="inline-controls">
    <select value={known ? value : value ? 'other' : ''} onChange={e => onChange(e.target.value === 'other' ? 'lab.' : e.target.value)} aria-label="Metric">
      <option value="">choose a metric…</option>
      {panel.map(p => <option key={p.key} value={p.key}>{p.label} ({p.accepted_units.join(' or ')}){units.length && !unitsFit(panel, p.key, units) ? ' — unit does not match' : ''}</option>)}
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
  const unitFit = (group: Group, key: string) => unitsFit(data.panel, key, [group.context.unit]);
  const automatic = data.unmapped.filter(g => g.status === 'assign').reduce((sum, g) => sum + g.count, 0);
  return <>
    {data.needs_decision > 0 && <Notice tone="warning">{plural(data.needs_decision, 'lab value')} from your documents could not be assigned
      automatically and {data.needs_decision === 1 ? 'needs' : 'need'} your decision (marked below), e.g. a name that does not say which
      assay it is, or a unit the metric does not accept.</Notice>}
    {canWrite && automatic > 0 && <AutoAssign count={automatic} reload={reload}/>}
    <section className="card" aria-labelledby="unmapped-title">
      <h2 id="unmapped-title">Lab names from your documents ({data.unmapped.length})</h2>
      <p className="hint">Each row is one exact way a lab reported a test: name, unit and, when printed, laboratory, specimen, method and
        reference range. Known names of the Clinical stats metrics with a fitting unit, and names you assigned before with the same unit,
        are assigned automatically when a document is accepted. What is left is listed here with the reason. Assign the rows that
        measure the same thing to one metric; tests without a graph (e.g. ferritin) need nothing. Values are read exactly as written
        (&lt; and &gt; stay limits; text that is not a plain number is left out).</p>
      {data.unmapped.length ? <UnmappedTable data={data} canWrite={canWrite} reload={reload} unitFit={unitFit}/>
        : <p className="muted">Every lab name from your accepted documents is assigned.</p>}
    </section>
    <section className="card" aria-labelledby="imported-title">
      <h2 id="imported-title">Imported report metrics ({data.observation_metrics.length})</h2>
      <p className="hint">Tests from imported reports that are not panel metrics. Most are simply other tests (e.g. serum creatinine,
        which is not the urine albumin/creatinine ratio) and need no link. Link one only when it is the same measurement as a panel metric,
        under another name; the unit must match.</p>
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
            <td>{m.applied_count}</td><td>{m.reviewer}{m.created_in === 'auto' && <> <Badge tone="info" title={m.basis === 'earlier_assignment'
              ? 'The same name and unit were assigned to this metric before' : 'A known name of this metric, with a fitting unit'}>automatic</Badge></>}
              <br/><small className="muted">{dateTime(m.decided_at)}</small></td>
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
  const groups = useMemo(() => [...data.unmapped].sort((a, b) => ORDER[a.status] - ORDER[b.status]), [data.unmapped]);
  const [chosen, setChosen] = useState<Set<number>>(new Set());
  const [metric, setMetric] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const selected = useMemo(() => groups.filter((_, i) => chosen.has(i)), [groups, chosen]);
  const misfit = selected.filter(g => !unitFit(g, metric));
  const toggle = (index: number) => setChosen(current => { const next = new Set(current); if (next.has(index)) next.delete(index); else next.add(index); return next; });
  const selectSameName = (index: number) => {
    const name = groups[index].context.alias.toLowerCase();
    setChosen(new Set(groups.flatMap((g, i) => g.context.alias.toLowerCase() === name ? [i] : [])));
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
      <tbody>{groups.map((group, index) => <tr key={index}>
        {canWrite && <td><input type="checkbox" aria-label={`Select ${group.context.alias}`} checked={chosen.has(index)} onChange={() => toggle(index)}/></td>}
        <td><strong>{group.context.alias}</strong>{canWrite && <> <button type="button" className="link-button small" onClick={() => selectSameName(index)}>all variants</button></>}
          {contextDetail(group.context) && <><br/><small className="muted">{contextDetail(group.context)}</small></>}
          <br/><Badge tone={STATUS[group.status].tone} title={group.hint}>{STATUS[group.status].label}</Badge>
          {group.status !== 'other' && <> <small className="muted">{group.hint}</small></>}
          {group.existing.length > 0 && <><br/><Badge tone="info">an assignment to {group.existing.map(e => e.canonical_metric).join(', ')} exists; assign to apply it here</Badge></>}</td>
        <td>{group.context.unit ?? <span className="muted">none</span>}</td><td>{group.count}</td>
        <td>{day(group.first_date)}{group.last_date !== group.first_date && <> – {day(group.last_date)}</>}</td>
        <td><small>{group.examples.map((e, i) => <span key={i}>{i > 0 && ' · '}<q>{e.result_text}</q> ({e.filename})</span>)}</small></td>
      </tr>)}</tbody>
    </table></div>
    {canWrite && <form className="inline-form mapping-form" onSubmit={submit}>
      <span>{selected.length} selected → </span>
      <MetricPicker panel={data.panel} value={metric} onChange={setMetric} units={selected.map(g => g.context.unit)}/>
      <button type="submit" className="button primary" disabled={busy || !selected.length || !/^[a-z][a-z0-9_.]*$/.test(metric)}>{busy ? 'Assigning…' : 'Assign'}</button>
    </form>}
    {misfit.length > 0 && <p className="banner banner-warning">Unit {misfit.map(g => `“${g.context.unit ?? 'none'}”`).join(', ')} does not match this metric
      ({data.panel.find(p => p.key === metric)?.accepted_units.join(' or ')}). A different unit usually means a different test (e.g. creatinine in
      mg/dL is not the albumin/creatinine ratio in mg/g); those values would be left out as “unit not accepted”.</p>}
    {error !== null && <ErrorBanner error={error} title="Not assigned."/>}
  </>;
}

function AutoAssign({ count, reload }: { count: number; reload: () => void }) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const run = async () => {
    setBusy(true); setError(null);
    try { await api.post('/api/clinical/mappings/auto', {}); reload(); } catch (caught) { setError(caught); } finally { setBusy(false); }
  };
  return <Notice>{plural(count, 'lab value')} from documents accepted earlier can be assigned automatically (a known name with a fitting
    unit, or a name you assigned before).{' '}
    <button type="button" className="button small primary" disabled={busy} onClick={() => void run()}>{busy ? 'Assigning…' : 'Assign automatically'}</button>
    {error !== null && <ErrorBanner error={error} title="Not assigned."/>}</Notice>;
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
  const units = row.units.filter(Boolean);
  const misfit = !!metric && !unitsFit(panel, metric, units.length ? units : [null]);
  return <tr><td><code>{row.metric}</code></td><td>{units.join(', ') || '—'}</td><td>{row.count}</td>
    <td>{day(row.first_date)} – {day(row.last_date)}</td>
    {canWrite && <td><MetricPicker panel={panel} value={metric} onChange={setMetric} units={units.length ? units : [null]}/>{' '}
      <button type="button" className="button small" disabled={!/^[a-z][a-z0-9_.]*$/.test(metric) || metric === row.metric || misfit}
        onClick={() => void link()}>Link</button>
      {misfit && <p className="hint">Unit {units.join(', ') || 'none'} does not match this metric
        ({panel.find(p => p.key === metric)?.accepted_units.join(' or ')}): probably a different test. Not linked.</p>}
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
