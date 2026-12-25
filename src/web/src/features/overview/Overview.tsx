// Overview: latest key values of both domains, each with its date and source, and recent
// documents. Clinical and wellbeing values are shown in separate sections and never mixed.

import type { ReactNode } from 'react';
import { useApi } from '../../api/client.ts';
import type { ActivityDay, Overview as OverviewData } from '../../api/types.ts';
import { useSession } from '../../app/context.ts';
import { Link } from '../../app/router.tsx';
import { Async, Badge, Empty, Notice, PageHeader } from '../../components/States.tsx';
import { dateTime, duration, metricLabel, num } from '../../lib/format.ts';
import { clockSpan } from '../../lib/sleep-plot.ts';
import { formatDay } from '../../lib/time.ts';

function Tile({ title, value, sub, date, to, children }: { title: string; value: string; sub?: string | null; date?: string | null; to: string; children?: ReactNode }) {
  return <Link to={to} className="tile">
    <span className="tile-title">{title}</span>
    <strong className="tile-value">{value}</strong>
    {sub && <span className="tile-sub">{sub}</span>}
    {children}
    <span className="tile-date">{date ? formatDay(date) : 'no data yet'}</span>
  </Link>;
}

function Rings({ label, day }: { label: string; day: ActivityDay }) {
  if (!day || !day.source_key) return <div className="ring-day"><strong>{label}</strong><span className="muted">no activity recorded</span></div>;
  return <div className="ring-day"><strong>{label} · {formatDay(day.date)}</strong>
    {(['move', 'steps'] as const).map(key => {
      const ring = day[key];
      const share = ring.value !== null && ring.goal ? Math.min(100, Math.round(Number(ring.value) / ring.goal * 100)) : null;
      return <div className="ring-line" key={key}><span>{key.charAt(0).toUpperCase() + key.slice(1)}</span>
        <span>{num(ring.value, 0)} {ring.unit === 'count' ? 'steps' : ring.unit}{ring.goal ? ` / ${num(ring.goal)}` : ''}</span>
        {share !== null && <span className="meter" role="meter" aria-valuenow={share} aria-valuemin={0} aria-valuemax={100} aria-label={`${key} goal`}><i style={{ width: `${share}%` }}/></span>}
      </div>;
    })}</div>;
}

/** "asleep 23:05–06:40" (fell asleep – woke up on the night's clock), or the recorded time
 * when the night has no asleep stage. */
function sleepSub(sleep: NonNullable<OverviewData['wellbeing']['sleep']>): string {
  const span = clockSpan(sleep.sleep_onset_local, sleep.final_wake_local);
  return span ? `asleep ${span}` : `asleep · ${duration(sleep.session_ms)} recorded`;
}

export default function Overview() {
  const session = useSession();
  const overview = useApi<OverviewData>('/api/overview');
  const subjectName = session.subjects.find(item => item.subject_key === session.subject)?.display_name;
  return <div className="page">
    <PageHeader eyebrow="Overview" title={subjectName ? `Hello — ${subjectName}` : 'Overview'} subtitle="Latest values and recent activity. Open a tile for the history."/>
    <Async state={overview} loadingLabel="Loading the overview…">{data => {
      const w = data.wellbeing;
      const nothing = !w.available && !data.clinical.latest_labs.length && !data.clinical.recent_documents.length;
      if (nothing) return <Empty title="No data yet.">Lab results, documents and device data appear here once they are loaded.</Empty>;
      return <>
        {data.quiet_phones.map(phone => <Notice key={phone.label} tone="warning">No data from <strong>{phone.label}</strong> {phone.last_upload_at ? `since ${dateTime(phone.last_upload_at)}` : 'since it was paired'}.
          Open PulsHealth on the phone and check that Tailscale is connected.</Notice>)}
        <section aria-labelledby="wellbeing-heading">
          <h2 id="wellbeing-heading" className="section-title"><Badge tone="wellbeing">wellbeing</Badge> Device data</h2>
          {!w.available ? <Empty title="No device data yet."/> : <div className="tiles">
            <Tile title="Weight" to="/wellbeing/body/weight" date={w.weight?.date} value={w.weight ? `${num(w.weight.value, 1)} ${w.weight.unit}` : '—'}
              sub={w.weight?.bmi ? `BMI ${num(w.weight.bmi, 1)}${w.weight.bmi_category ? ` · ${w.weight.bmi_category}` : ''}` : null}/>
            <Tile title="Blood pressure" to="/wellbeing/body/blood-pressure" date={w.blood_pressure?.date}
              value={w.blood_pressure ? `${num(w.blood_pressure.systolic)}/${num(w.blood_pressure.diastolic)} ${w.blood_pressure.unit}` : '—'}
              sub={w.blood_pressure ? [w.blood_pressure.category, w.blood_pressure.pulse ? `pulse ${num(w.blood_pressure.pulse)}` : null].filter(Boolean).join(' · ') : null}/>
            <Tile title="Last night" to="/wellbeing/sleep" date={w.sleep?.date} value={w.sleep ? duration(w.sleep.sleep_ms) : '—'}
              sub={w.sleep ? sleepSub(w.sleep) : null}/>
            <Tile title="Resting heart rate" to="/wellbeing/body/heart-rate" date={w.resting_heart_rate?.date}
              value={w.resting_heart_rate ? `${num(w.resting_heart_rate.value)} ${w.resting_heart_rate.unit}` : '—'}/>
            <Tile title="SpO₂" to="/wellbeing/body/spo2" date={w.spo2?.date} value={w.spo2 ? `${num(w.spo2.value)} ${w.spo2.unit}` : '—'}/>
            {w.body && Object.entries(w.body).filter(([, value]) => value).map(([key, value]) =>
              <Tile key={key} title={key === 'body_composition.fat_percentage' ? 'Body fat' : 'Waist circumference'}
                to={`/wellbeing/body/composition?measurement=${encodeURIComponent(key)}`} date={value!.date} value={`${num(value!.value, 1)} ${value!.unit}`}
                sub={value!.origin === 'manual' ? 'manual entry' : null}/>)}
          </div>}
          {w.available && <Link to="/wellbeing/activity" className="card activity-card">
            <h3>Activity</h3>
            <div className="ring-days"><Rings label="Today" day={w.activity.today}/><Rings label="Yesterday" day={w.activity.yesterday}/></div>
            {w.activity.goals?.is_default && <p className="hint">Default goals; set your own in the profile.</p>}
          </Link>}
        </section>
        <section aria-labelledby="clinical-heading">
          <h2 id="clinical-heading" className="section-title"><Badge tone="clinical">clinical</Badge> Lab results and documents</h2>
          <div className="two-columns">
            <div className="card">
              <h3>Latest lab results</h3>
              {data.clinical.latest_labs.length ? <table className="data-table compact">
                <thead><tr><th>Test</th><th>Value</th><th>Reference</th><th>Date</th></tr></thead>
                <tbody>{data.clinical.latest_labs.map(lab => <tr key={lab.id}>
                  <td><Link to={`/clinical/labs/${encodeURIComponent(lab.metric)}`}>{metricLabel(lab.metric)}</Link>
                    {lab.origin !== 'clinical' && <Badge tone="warn">{lab.origin}</Badge>}</td>
                  <td className="value">{lab.value_text ?? `${lab.qualifier !== '=' ? `${lab.qualifier} ` : ''}${lab.value_num ?? ''}`} {lab.unit}</td>
                  <td>{lab.reference_text ?? '—'}</td><td>{formatDay(lab.date)}</td></tr>)}</tbody>
              </table> : <p className="muted">No lab results yet.</p>}
            </div>
            <div className="card">
              <h3>Recent documents</h3>
              {data.clinical.recent_documents.length ? <ul className="link-list">{data.clinical.recent_documents.map(doc => <li key={doc.document_id}>
                <Link to={`/clinical/documents/${doc.document_id}`}>{doc.filename}</Link>
                <span className="muted">{doc.kind.replace(/_/g, ' ')} · {formatDay(doc.date)} · {doc.source === 'intake_upload' ? 'uploaded' : 'imported'}</span></li>)}</ul>
                : <p className="muted">No documents yet.</p>}
            </div>
          </div>
        </section>
      </>;
    }}</Async>
  </div>;
}
