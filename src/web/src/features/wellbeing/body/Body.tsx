// Wellbeing › Body: Weight (with BMI), Body composition, Blood pressure (all readings of a
// day), Heart rate and SpO₂ — `/wellbeing/body/:tab`, one view request per chart.

import { useState } from 'react';
import { useApi } from '../../../api/client.ts';
import type { BodyView, BpDay, BpReading, BpView, SampleView, WeightView } from '../../../api/types.ts';
import { useSession } from '../../../app/context.ts';
import { Link, setQuery, useLocation } from '../../../app/router.tsx';
import { SampleChart, SlotChart, type BpPoint, type SlotSeries } from '../../../components/Chart.tsx';
import { Async, Badge, Empty, ErrorBanner, Loading, PageHeader } from '../../../components/States.tsx';
import { dateTime, num, offsetLabel, clockAt, plural, sourceLabel, timeIn } from '../../../lib/format.ts';
import { bpScale, isoTime, pointMaxStep, sampleSegments, toNumber } from '../../../lib/plot.ts';
import { formatDay, slotLabel, slotRange, slots as makeSlots, WINDOWS, type Window } from '../../../lib/time.ts';
import { BucketSource, FlagChips, FlagHints, PeriodControls, SourcePicker, Stat, WellbeingNote, usePeriod, useView } from '../shared.tsx';
import { MEASUREMENTS, MeasurementForm, type Measurement } from './MeasurementForm.tsx';

const TABS = [
  { id: 'weight', label: 'Weight' }, { id: 'composition', label: 'Body composition' },
  { id: 'blood-pressure', label: 'Blood pressure' }, { id: 'heart-rate', label: 'Heart rate' }, { id: 'spo2', label: 'SpO₂' },
] as const;
type Tab = typeof TABS[number]['id'];

export default function Body({ params }: { params: Record<string, string> }) {
  const tab = (TABS.some(item => item.id === params.tab) ? params.tab : 'weight') as Tab;
  return <div className="page">
    <PageHeader eyebrow="Wellbeing" title="Body" subtitle="Weight and body composition, blood pressure, heart rate and oxygen saturation."/>
    <nav className="tabs" aria-label="Body measurements">
      {TABS.map(item => <Link key={item.id} to={`/wellbeing/body/${item.id}`} className={`tab${tab === item.id ? ' active' : ''}`}
        aria-current={tab === item.id ? 'page' : undefined}>{item.label}</Link>)}
    </nav>
    {tab === 'weight' && <Weight/>}
    {tab === 'composition' && <Composition/>}
    {tab === 'blood-pressure' && <BloodPressure/>}
    {tab === 'heart-rate' && <Samples metric="heart-rate"/>}
    {tab === 'spo2' && <Samples metric="spo2"/>}
  </div>;
}

type Show = (window: Window, anchor: string) => void;

function numberSlots<B extends { bucket_start: string }>(start: string, end: string, resolution: string, buckets: B[]) {
  const res = (resolution === 'week' || resolution === 'month' ? resolution : 'day') as 'day' | 'week' | 'month';
  const list = makeSlots(start, end, res);
  const byKey = new Map(buckets.map(bucket => [bucket.bucket_start, bucket]));
  return { res, list, byKey, labels: list.map(slot => ({ key: slot.key, label: slotLabel(slot, res) })) };
}

// ---- Weight -----------------------------------------------------------------------------------

function Weight() {
  const state = usePeriod('month', WINDOWS);
  const view = useView<WeightView>('weight', state.period, state.source);
  return <>
    <WellbeingNote>Weight is always in kilograms; values from a source without a confirmed unit are marked “unit assumed”. BMI is computed from the profile height in effect that day.</WellbeingNote>
    <div className="toolbar">
      <PeriodControls period={state.period} allowed={WINDOWS} onWindow={state.setWindow} onAnchor={state.setAnchor}/>
      <SourcePicker series={view.data?.series} value={state.source} onChange={state.setSource}/>
    </div>
    <Async state={view} loadingLabel="Loading weight…">{data => <WeightBody data={data} show={state.show}/>}</Async>
    <MeasurementForm initial="body_weight" onSaved={view.reload}/>
  </>;
}

function WeightBody({ data, show }: { data: WeightView; show: Show }) {
  const series = data.series;
  if (!series.buckets.length && !data.day?.summary) return <Empty title="No weight data for this period.">Add a measurement below or import device data.</Empty>;
  const { res, list, byKey, labels } = numberSlots(series.start, series.end, series.resolution, series.buckets);
  const latest = series.buckets[series.buckets.length - 1];
  const chart: SlotSeries[] = [
    { id: 'range', label: 'Min–max', kind: 'range', color: '#7aa4ce', values: list.map(slot => { const b = byKey.get(slot.key); return b ? [Number(b.minimum), Number(b.maximum)] : null; }) },
    { id: 'weight', label: 'Weight (latest of the period)', kind: 'line', color: '#28594e', maxStep: pointMaxStep(res), values: list.map(slot => toNumber(byKey.get(slot.key)?.value_num)) },
  ];
  return <>
    {data.window === 'day' ? <WeightDayCard data={data}/> : latest && <dl className="stats-row">
      <Stat label="Latest in period" value={`${num(latest.value_num, 1)} kg`} sub={formatDay(latest.latest_day)}/>
      <Stat label="Lowest" value={`${num(data.extent?.minimum ?? null, 1)} kg`}/>
      <Stat label="Highest" value={`${num(data.extent?.maximum ?? null, 1)} kg`}/>
      <div className="stat"><dt>BMI</dt><dd><button type="button" className="link-button" onClick={() => show('day', latest.latest_day)}>Open {formatDay(latest.latest_day)}</button></dd><dd className="stat-sub">computed per day</dd></div>
    </dl>}
    <section className="card">
      <h2>{data.window === 'day' ? 'Ten years up to this day, by month' : 'Weight'}</h2>
      <SlotChart label="Weight" slots={labels} series={chart} zero={false} yFormat={value => num(value, 1)}
        readout={index => {
          const bucket = byKey.get(list[index].key);
          if (!bucket) return <><strong>{slotRange(list[index])}</strong> · no measurement</>;
          return <><strong>{slotRange(list[index])}</strong> · {num(bucket.value_num, 1)} kg on {formatDay(bucket.latest_day)}
            {bucket.sample_count > 1 && ` · range ${num(bucket.minimum, 1)}–${num(bucket.maximum, 1)}`}{bucket.unit_defaulted && ' · unit assumed'}
            {' '}<BucketSource bucket={bucket} sources={series.sources} selected={series.selected_source}/></>;
        }}
        onSelect={index => { const bucket = byKey.get(list[index].key); if (bucket) show(res === 'day' ? 'day' : res === 'week' ? 'week' : 'month', res === 'day' ? bucket.latest_day : list[index].start); }}/>
      <PointHint/>
      <FlagHints buckets={series.buckets}/>
    </section>
  </>;
}

/** The §9 point-series reading aid under weight, composition, heart-rate and SpO₂ charts. */
function PointHint() {
  return <p className="hint">Every measured value has a marker; a dashed line crosses a period longer than a week without measurements. Empty periods are not zero.</p>;
}

function WeightDayCard({ data }: { data: WeightView }) {
  const day = data.day;
  if (!day?.summary) return <Empty title={`No weight recorded on ${formatDay(data.anchor)}.`}>The chart below shows the ten years before; select a month to zoom in.</Empty>;
  const summary = day.summary;
  const reasons: Record<string, string> = { height_required: 'add a height in the profile', category_needs_birth_date: 'the category needs a birth date', category_needs_age_20: 'adult categories apply from age 20' };
  return <section className="card">
    <h2>{formatDay(day.day)}</h2>
    <dl className="stats-row">
      <Stat label="Weight" value={`${num(summary.value_num, 2)} ${summary.unit}`} sub={`${plural(summary.sample_count, 'sample')}${summary.unit_basis === 'default' ? ' · unit assumed' : ''}`}/>
      <Stat label="BMI" value={day.bmi ? num(day.bmi, 1) : '—'} sub={day.bmi_category ?? (day.bmi_unavailable ? reasons[day.bmi_unavailable] ?? day.bmi_unavailable : undefined)}/>
      <Stat label="Height used" value={day.height ? `${num(day.height.height_cm, 1)} cm` : '—'} sub={day.height ? `since ${formatDay(day.height.effective_date)}` : 'no height in the profile'}/>
      <Stat label="Change" value={day.change ? `${day.change.difference.startsWith('-') ? '' : '+'}${num(day.change.difference, 2)} kg` : '—'}
        sub={day.change ? `since ${formatDay(day.change.previous_day)}` : 'no earlier day'}/>
    </dl>
    <p className="chips"><FlagChips flags={summary.flags}/><span className="hint">{summary.device_code} · {summary.source_code}</span></p>
    {day.bmi_reference && <p className="hint">{day.bmi_reference}</p>}
    {day.samples.length > 0 && <div className="table-scroll"><table className="data-table compact"><caption>Samples of the day</caption>
      <thead><tr><th>Measured</th><th>Value</th><th>Source unit</th><th>Origin</th></tr></thead>
      <tbody>{day.samples.map(sample => <tr key={sample.observation_id}><td>{dateTime(sample.measured_at)}</td><td>{num(sample.value_num, 2)} kg</td>
        <td>{sample.source_unit ?? 'none'} ({sample.source_unit_status})</td><td>{sample.origin}</td></tr>)}</tbody></table></div>}
  </section>;
}

// ---- Body composition -----------------------------------------------------------------------

const COMPOSITION: Measurement[] = ['body_composition.fat_percentage', 'body_composition.muscle_mass', 'body_composition.total_body_water_percentage'];

function Composition() {
  const { search } = useLocation();
  const measurement = (COMPOSITION.includes(search.get('measurement') as Measurement) ? search.get('measurement') : COMPOSITION[0]) as Measurement;
  const state = usePeriod('year', WINDOWS);
  const view = useView<BodyView>('body', state.period, state.source, { measurement });
  const spec = MEASUREMENTS[measurement];
  return <>
    <WellbeingNote>Body composition is measured over time (scale imports or manual entries); the latest entry of a day wins.</WellbeingNote>
    <div className="toolbar">
      <div className="segmented" role="radiogroup" aria-label="Measurement">{COMPOSITION.map(key => <button key={key} type="button" role="radio"
        aria-checked={measurement === key} className={measurement === key ? 'active' : ''} onClick={() => setQuery({ measurement: key, source: null })}>{MEASUREMENTS[key].label}</button>)}</div>
      <PeriodControls period={state.period} allowed={WINDOWS} onWindow={state.setWindow} onAnchor={state.setAnchor}/>
      <SourcePicker series={view.data?.series} value={state.source} onChange={state.setSource}/>
    </div>
    <Async state={view} loadingLabel="Loading body composition…">{data => {
      const series = data.series;
      const { res, list, byKey, labels } = numberSlots(series.start, series.end, series.resolution, series.buckets);
      return <>
        <dl className="stats-row">
          <Stat label={`Latest ${spec.label.toLowerCase()}`} value={data.latest ? `${num(data.latest.value, 2)} ${data.latest.unit}` : '—'}
            sub={data.latest ? `${formatDay(data.latest.date)} · ${data.latest.origin}` : 'no entries yet'}/>
        </dl>
        {series.buckets.length ? <section className="card"><h2>{spec.label}</h2>
          <SlotChart label={spec.label} slots={labels} zero={false} yFormat={value => num(value, 1)}
            series={[{ id: 'value', label: spec.label, kind: 'line', color: '#a46b3d', maxStep: pointMaxStep(res), values: list.map(slot => toNumber(byKey.get(slot.key)?.value_num)) }]}
            readout={index => { const bucket = byKey.get(list[index].key); return bucket
              ? <><strong>{slotRange(list[index])}</strong> · {num(bucket.value_num, 2)} {spec.unit} on {formatDay(bucket.latest_day)} · {bucket.origins.join(', ')}</>
              : <><strong>{slotRange(list[index])}</strong> · no entry</>; }}
            onSelect={index => { const bucket = byKey.get(list[index].key); if (bucket) state.show(res === 'day' ? 'day' : res, res === 'day' ? bucket.latest_day : list[index].start); }}/>
          <PointHint/>
        </section> : <Empty title={`No ${spec.label.toLowerCase()} entries in this period.`}/>}
        {data.day && <section className="card"><h2>Entries on {formatDay(data.anchor)}</h2>
          {data.day.entries.length ? <table className="data-table compact"><thead><tr><th>Value</th><th>Entered</th><th>By</th></tr></thead>
            <tbody>{data.day.entries.map(entry => <tr key={entry.observation_id}><td>{num(entry.value_num, 2)} {entry.unit}</td><td>{dateTime(entry.entered_at)}</td><td>{entry.entered_by}</td></tr>)}</tbody></table>
            : <p className="muted">No entries on this day.</p>}</section>}
      </>;
    }}</Async>
    <MeasurementForm initial={measurement} onSaved={view.reload}/>
  </>;
}

// ---- Blood pressure -------------------------------------------------------------------------

const BP_WINDOWS = ['week', 'month', 'year', '3y', '10y'] as const;
const BAND_COLORS: Record<string, string> = { Low: 'rgb(122 164 206 / 14%)', Normal: 'rgb(63 143 93 / 10%)', Elevated: 'rgb(224 170 54 / 12%)',
  'Stage 1': 'rgb(224 140 54 / 13%)', 'Stage 2': 'rgb(194 85 63 / 13%)', Severe: 'rgb(164 61 53 / 20%)' };
/** Bar colours per reading category (stronger versions of the band colours). */
const CATEGORY_COLORS: Record<string, string> = { Low: '#4f7fae', Normal: '#3f8f5d', Elevated: '#b98a1f', 'Stage 1': '#d0742a',
  'Stage 2': '#b8483a', Severe: '#8a2a24' };
const NO_CATEGORY_COLOR = '#6f7c76';
const CATEGORY_TONE: Record<string, 'good' | 'warn' | 'bad' | 'info'> = { Normal: 'good', Elevated: 'warn', 'Stage 1': 'warn', 'Stage 2': 'bad', Severe: 'bad' };

function Category({ reading }: { reading: { category: string | null; low: boolean | null; unavailable: string | null } }) {
  return <>{reading.category ? <Badge tone={CATEGORY_TONE[reading.category] ?? 'neutral'}>{reading.category}</Badge>
    : <Badge title={reading.unavailable ?? undefined}>{reading.unavailable === 'birth_date_required' ? 'needs birth date' : reading.unavailable === 'below_adult_age' ? 'under 18' : 'no category'}</Badge>}
    {reading.low && <Badge tone="info">low</Badge>}</>;
}

function BloodPressure() {
  const state = usePeriod('month', BP_WINDOWS);
  const view = useView<BpView>('bp', state.period, state.source);
  const [day, setDay] = useState<string | null>(null);
  return <>
    <WellbeingNote>Adult reading categories are for orientation only, not a diagnosis. Units without confirmation are assumed to be mmHg.</WellbeingNote>
    <div className="toolbar">
      <PeriodControls period={state.period} allowed={BP_WINDOWS} onWindow={value => { setDay(null); state.setWindow(value); }} onAnchor={value => { setDay(null); state.setAnchor(value); }}/>
      <SourcePicker series={view.data?.series} value={state.source} onChange={state.setSource}/>
    </div>
    <Async state={view} loadingLabel="Loading blood pressure…">{data => <BpBody data={data} day={day} onDay={setDay} show={state.show} source={state.source}/>}</Async>
  </>;
}

function BpBody({ data, day, onDay, show, source }: { data: BpView; day: string | null; onDay: (day: string) => void; show: Show; source: string | null }) {
  const series = data.series;
  if (!series.buckets.length) return <Empty title="No blood pressure readings for this period."/>;
  const { res, list, byKey, labels } = numberSlots(series.start, series.end, series.resolution, series.buckets);
  const extent = data.extent ?? { minimum: '60', maximum: '140' };
  const scaleRange = bpScale(Math.min(Number(extent.minimum), 60), Math.max(Number(extent.maximum), 130));
  const bands = data.reference.bands.systolic.map(band => ({ from: band.lower, to: band.upper ?? 300, color: BAND_COLORS[band.category] ?? 'transparent', label: band.category }));
  const latest = series.buckets[series.buckets.length - 1];
  const selectedDay = day ?? latest.latest_day;
  const pick = (key: string) => { const bucket = byKey.get(key); return bucket; };
  const bars: (BpPoint | null)[] = list.map(slot => {
    const b = pick(slot.key);
    const systolic = toNumber(b?.systolic), diastolic = toNumber(b?.diastolic);
    if (!b || systolic === null || diastolic === null) return null;
    return { systolic, diastolic, systolicMax: toNumber(b.systolic_max), diastolicMin: toNumber(b.diastolic_min), count: b.sample_count,
      color: b.category ? CATEGORY_COLORS[b.category] ?? NO_CATEGORY_COLOR : NO_CATEGORY_COLOR };
  });
  const shownCategories = data.reference.bands.systolic.map(band => band.category).filter(category => series.buckets.some(b => b.category === category));
  return <>
    <section className="card">
      <h2>Blood pressure{res === 'day' ? '' : `, latest reading per ${res}`}</h2>
      <SlotChart label="Blood pressure" slots={labels} domain={[scaleRange.min, scaleRange.max]} zero={false} bands={bands} legend={false}
        series={[{ id: 'bp', label: 'Blood pressure', kind: 'bp', color: NO_CATEGORY_COLOR, values: bars }]}
        readout={index => { const b = pick(list[index].key); return b
          ? <><strong>{slotRange(list[index])}</strong> · {b.sample_count > 1 ? 'latest ' : ''}{num(b.systolic)}/{num(b.diastolic)} mmHg on {formatDay(b.latest_day)} · {plural(b.sample_count, 'reading')}
            {b.sample_count > 1 && ` · range ${num(b.diastolic_min)}–${num(b.systolic_max)}`} <Category reading={b}/></>
          : <><strong>{slotRange(list[index])}</strong> · no reading</>; }}
        onSelect={index => { const b = pick(list[index].key); if (!b) return; if (res === 'day') onDay(b.latest_day); else show(res === 'week' ? 'week' : 'month', list[index].start); }}
        selected={res === 'day' ? list.findIndex(slot => slot.start === selectedDay) : null}/>
      <div className="chart-legend bp-legend">
        <span><i className="legend-bp"/>Bar: {res === 'day' ? 'the latest reading of the day' : `the latest reading of the ${res}`}, top = systolic, bottom = diastolic</span>
        <span><i className="legend-whisker"/>Thin line: lowest diastolic to highest systolic when there are several readings</span>
        {shownCategories.map(category => <span key={category}><i style={{ background: CATEGORY_COLORS[category] ?? NO_CATEGORY_COLOR }}/>{category}</span>)}
        {series.buckets.some(b => !b.category) && <span><i style={{ background: NO_CATEGORY_COLOR }}/>No category</span>}
      </div>
      <p className="hint">Bar colour: the reading's category. Background bands: systolic categories ({data.reference.bands.systolic.map(band => band.category).join(', ')}). {data.reference.note}
        {' '}Policy <code>{data.reference.policy}</code>.</p>
      <FlagHints buckets={series.buckets}/>
    </section>
    {res === 'day' ? <BpDayCard day={selectedDay} source={source}/> : <p className="hint">Select a week or month to see the readings of each day.</p>}
  </>;
}

function BpDayCard({ day, source }: { day: string; source: string | null }) {
  const detail = useApi<BpDay>('/api/wellbeing/bp/day', { day, source });
  return <section className="card"><h2>Readings on {formatDay(day)}</h2>
    {detail.error ? <ErrorBanner error={detail.error} onRetry={detail.reload}/> : !detail.data ? <Loading/> : !detail.data.measurements.length
      ? <p className="muted">No readings on this day.</p> : <>
        <div className="table-scroll"><table className="data-table">
          <thead><tr><th>Time</th><th>Systolic / diastolic</th><th>Pulse</th><th>Category</th><th>Device</th><th>Flags</th></tr></thead>
          <tbody>{detail.data.measurements.map(reading => <ReadingRow key={reading.pair_key} reading={reading}/>)}</tbody>
        </table></div>
        {detail.data.extrema.length > 0 && <><h3>All-time extremes of this source</h3><div className="table-scroll"><table className="data-table compact">
          <thead><tr><th>Extreme</th><th>Day</th><th>Reading</th><th>Difference from this day</th></tr></thead>
          <tbody>{detail.data.extrema.map(item => <tr key={`${item.extreme}-${item.pair_key}`}><td>{item.extreme}</td><td>{formatDay(item.day)}</td>
            <td>{num(item.systolic)}/{num(item.diastolic)} mmHg</td><td>{item.difference_from_current ? `${item.difference_from_current.startsWith('-') ? '' : '+'}${num(item.difference_from_current)}` : '—'}</td></tr>)}</tbody>
        </table></div></>}
      </>}
  </section>;
}

function ReadingRow({ reading }: { reading: BpReading }) {
  const assumed = reading.systolic_basis === 'default' || reading.diastolic_basis === 'default';
  return <tr>
    <td>{clockAt(reading.measured_at, reading.utc_offset_minutes)} <span className="muted">UTC{offsetLabel(reading.utc_offset_minutes)}</span></td>
    <td><strong>{num(reading.systolic)}/{num(reading.diastolic)}</strong> {reading.unit}{assumed && <Badge tone="warn" title="The source did not confirm the unit">unit assumed</Badge>}</td>
    <td>{reading.pulse_value ? `${num(reading.pulse_value)} ${reading.pulse_unit ?? ''}` : '—'}</td>
    <td><Category reading={reading}/></td><td>{reading.device_code}</td><td><FlagChips flags={reading.flags}/></td>
  </tr>;
}

// ---- Heart rate and SpO2 --------------------------------------------------------------------

function Samples({ metric }: { metric: 'heart-rate' | 'spo2' }) {
  const state = usePeriod(metric === 'heart-rate' ? 'day' : 'week', WINDOWS);
  const view = useView<SampleView>(metric, state.period, state.source);
  const name = metric === 'heart-rate' ? 'Heart rate' : 'Oxygen saturation (SpO₂)';
  return <>
    <WellbeingNote>{metric === 'heart-rate' ? 'Device heart-rate samples; the mean is a plain sample mean, not time-weighted. Resting heart rate is shown as reported.'
      : 'Device SpO₂ samples in percent; the mean is a plain sample mean.'}</WellbeingNote>
    <div className="toolbar">
      <PeriodControls period={state.period} allowed={WINDOWS} onWindow={state.setWindow} onAnchor={state.setAnchor}/>
      <SourcePicker series={view.data?.series} value={state.source} onChange={state.setSource}/>
    </div>
    <Async state={view} loadingLabel={`Loading ${name.toLowerCase()}…`}>{data => data.window === 'day'
      ? <SampleDayCard data={data} name={name}/> : <SampleSeries data={data} name={name} show={state.show}/>}</Async>
  </>;
}

function SampleDayCard({ data, name }: { data: SampleView; name: string }) {
  const session = useSession();
  const day = data.day;
  if (!day?.summary) return <Empty title={`No ${name.toLowerCase()} samples on ${formatDay(data.anchor)}.`}/>;
  const unit = data.unit ?? '';
  const points = day.samples.map(sample => ({ time: Date.parse(sample.measured_at), value: Number(sample.value_num) }))
    .filter(point => Number.isFinite(point.time) && Number.isFinite(point.value));
  const start = points.length ? Math.min(...points.map(point => point.time)) : 0;
  const end = points.length ? Math.max(...points.map(point => point.time)) : 1;
  return <>
    <dl className="stats-row">
      <Stat label="Lowest" value={`${num(day.summary.minimum)} ${unit}`}/>
      <Stat label="Highest" value={`${num(day.summary.maximum)} ${unit}`}/>
      <Stat label="Sample mean" value={`${num(day.summary.sample_mean, 1)} ${unit}`} sub={plural(day.summary.sample_count, 'sample')}/>
      {day.resting !== undefined && <Stat label="Resting" value={day.resting ? `${num(day.resting.value_num)} ${day.resting.unit}` : '—'}/>}
    </dl>
    <section className="card"><h2>{name} on {formatDay(day.day)}</h2>
      <p className="chips"><FlagChips flags={day.summary.flags}/><span className="hint">{sourceLabel(day.summary)} · times in {session.timeZone ?? 'your browser time zone'}</span></p>
      {points.length > 1 ? <SampleChart label={name} unit={unit} segments={sampleSegments(points, 2 * 3600000)} start={start} end={end === start ? start + 60000 : end}
        tickLabel={time => { const iso = isoTime(time); return iso ? timeIn(iso, session.timeZone) : ''; }}
        readout={sample => `${timeIn(isoTime(sample.time) ?? '', session.timeZone)} · ${sample.value} ${unit}`}/> : <p className="muted">Only one sample on this day.</p>}
      {day.truncated && <p className="hint">The day has more samples than are drawn.</p>}
    </section>
  </>;
}

function SampleSeries({ data, name, show }: { data: SampleView; name: string; show: Show }) {
  const series = data.series;
  if (!series || !series.buckets.length) return <Empty title={`No ${name.toLowerCase()} data for this period.`}/>;
  const unit = data.unit ?? '';
  const { res, list, byKey, labels } = numberSlots(series.start, series.end, series.resolution, series.buckets);
  const resting = series.resting ? new Map(series.resting.buckets.map(bucket => [bucket.bucket_start, bucket])) : null;
  const chart: SlotSeries[] = [
    { id: 'range', label: 'Min–max', kind: 'range', color: '#c2553f', values: list.map(slot => { const b = byKey.get(slot.key); return b ? [Number(b.minimum), Number(b.maximum)] : null; }) },
    { id: 'mean', label: 'Sample mean', kind: 'line', color: '#8b3a2b', maxStep: pointMaxStep(res), values: list.map(slot => toNumber(byKey.get(slot.key)?.sample_mean)) },
  ];
  if (resting) chart.push({ id: 'resting', label: 'Resting', kind: 'line', color: '#3d5c9b', maxStep: pointMaxStep(res), values: list.map(slot => toNumber(resting.get(slot.key)?.mean)) });
  return <section className="card"><h2>{name}</h2>
    <SlotChart label={name} slots={labels} series={chart} zero={false} yFormat={value => num(value, 0)}
      readout={index => { const b = byKey.get(list[index].key); const r = resting?.get(list[index].key);
        return b ? <><strong>{slotRange(list[index])}</strong> · {num(b.minimum)}–{num(b.maximum)} {unit}, mean {num(b.sample_mean, 1)} · {plural(b.sample_count, 'sample')}
          {r && ` · resting ${num(r.mean, 1)}`} <BucketSource bucket={b} sources={series.sources} selected={series.selected_source}/></>
          : <><strong>{slotRange(list[index])}</strong> · no samples</>; }}
      onSelect={index => show(res === 'day' ? 'day' : res === 'week' ? 'week' : 'month', list[index].start)}/>
    <PointHint/>
    <FlagHints buckets={series.buckets}/>
  </section>;
}
