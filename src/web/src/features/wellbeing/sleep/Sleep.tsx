// Wellbeing › Sleep: one `/api/wellbeing/sleep/view` request per period. Day: the night's
// hypnogram, stage totals and sessions plus the 7 nights before; Week: nightly bars and
// timing; Month/Year: bars and the previous period; 3Y/10Y: weekly/monthly means.

import { useState } from 'react';
import type { SleepBucket, SleepView } from '../../../api/types.ts';
import { Async, Empty, PageHeader } from '../../../components/States.tsx';
import { SlotChart } from '../../../components/Chart.tsx';
import { duration, num, offsetLabel, plural } from '../../../lib/format.ts';
import { graphIntervals, nightView, observedMean, clockLabel, localHour } from '../../../lib/sleep-plot.ts';
import { formatDay, slotLabel, slotRange, slots as makeSlots, WINDOWS, type Window } from '../../../lib/time.ts';
import { BucketSource, FlagChips, FlagHints, PeriodControls, SourcePicker, Stat, WellbeingNote, usePeriod, useView } from '../shared.tsx';
import { Hypnogram, SleepTiming, STAGE_LABELS } from './SleepGraphs.tsx';

const HOURS = 3600000;

export default function Sleep() {
  const state = usePeriod('week', WINDOWS);
  const view = useView<SleepView>('sleep', state.period, state.source);
  return <div className="page">
    <PageHeader eyebrow="Wellbeing" title="Sleep" subtitle="Nightly sessions, stages and timing from your devices."/>
    <WellbeingNote>Recorded deep, light and dream stages are counted as asleep. “Dream” is the device label, not a verified REM stage; naps and unknown stages are never counted as asleep.</WellbeingNote>
    <div className="toolbar">
      <PeriodControls period={state.period} allowed={WINDOWS} onWindow={state.setWindow} onAnchor={state.setAnchor}/>
      <SourcePicker series={view.data?.series} value={state.source} onChange={state.setSource}/>
    </div>
    <Async state={view} loadingLabel="Loading sleep…">{data => <SleepBody data={data} show={state.show}/>}</Async>
  </div>;
}

function SleepBody({ data, show }: { data: SleepView; show: (window: Window, anchor: string) => void }) {
  const series = data.series;
  if (!series || (!series.buckets.length && !data.day?.summary)) {
    return <Empty title="No sleep data for this period.">{series?.sources.length ? 'Try another period or source.' : 'Sleep appears here after a device import and a stats refresh.'}</Empty>;
  }
  const resolution = (series.resolution as 'day' | 'week' | 'month');
  const slotList = makeSlots(series.start, series.end, resolution);
  const byKey = new Map(series.buckets.map(bucket => [bucket.bucket_start, bucket]));
  const values = slotList.map(slot => { const bucket = byKey.get(slot.key); return bucket?.mean_sleep_ms == null ? null : bucket.mean_sleep_ms / HOURS; });
  const mean = observedMean(series.buckets);
  const open = (index: number) => {
    const slot = slotList[index];
    if (resolution === 'day') show('day', slot.start);
    else show(resolution === 'week' ? 'week' : 'month', slot.start);
  };
  const readout = (index: number) => {
    const slot = slotList[index];
    const bucket = byKey.get(slot.key);
    if (!bucket) return <><strong>{slotRange(slot)}</strong> · no sleep recorded</>;
    return <><strong>{slotRange(slot)}</strong> · {resolution === 'day' ? '' : 'mean '}{duration(bucket.mean_sleep_ms)} asleep
      {resolution !== 'day' && ` · ${plural(bucket.observed_days, 'night')}`}{bucket.flags?.length ? ` · ${bucket.flags.join(', ').replace(/_/g, ' ')}` : ''}
      {' '}<BucketSource bucket={bucket} sources={series.sources} selected={series.selected_source}/></>;
  };
  const selectedIndex = data.window === 'day' ? slotList.findIndex(slot => slot.start === data.anchor) : null;
  return <>
    <dl className="stats-row">
      <Stat label={data.window === 'day' ? 'Mean, last 7 nights' : 'Mean asleep per night'} value={duration(mean.value)} sub={`${plural(mean.days, 'night')} recorded`}/>
      <Stat label="Mean time in bed" value={duration(observedMeanOf(series.buckets, 'mean_session_ms'))}/>
      <Stat label="Interruptions per night" value={num(meanAwakenings(series.buckets), 1)} sub="asleep → awake → asleep"/>
    </dl>
    {data.window === 'day' && <NightDetail data={data}/>}
    <section className="card">
      <h2>{data.window === 'day' ? 'The 7 nights up to this day' : resolution === 'day' ? 'Asleep per night' : `Mean asleep per night, by ${resolution}`}</h2>
      <SlotChart label="Asleep per night" slots={slotList.map(slot => ({ key: slot.key, label: slotLabel(slot, resolution) }))}
        series={[{ id: 'sleep', label: 'Asleep', kind: 'bar', color: '#3d5c9b', values,
                   muted: slotList.map(slot => !!byKey.get(slot.key)?.partial) }]}
        yFormat={value => `${value}h`} readout={readout} onSelect={open} selected={selectedIndex !== null && selectedIndex >= 0 ? selectedIndex : null}/>
      <p className="hint">Faded bars are flagged partial (inputs discarded or more than 15 minutes of the main night not covered). Select a bar to open it.</p>
      <FlagHints buckets={series.buckets}/>
    </section>
    {data.comparison && <Comparison current={series.buckets} previous={data.comparison.buckets} start={data.comparison.start} end={data.comparison.end}/>}
    {data.timing && <section className="card">
      <h2>Sleep timing</h2>
      <p className="hint">Each column is a wake day; bars are recorded sessions on the source's local clock.</p>
      {data.timing.truncated && <p className="hint">Not every session fits the timing view; open a day for the full night.</p>}
      <SleepTiming items={data.timing.items} start={data.timing.start} end={data.timing.end} onDay={day => show('day', day)}/>
    </section>}
    <details className="card table-details"><summary>Table</summary>
      <div className="table-scroll"><table className="data-table">
        <thead><tr><th>Period</th><th>Asleep</th><th>In bed</th><th>Nights</th><th>Sessions</th><th>Interruptions</th><th>Flags</th><th>Source</th></tr></thead>
        <tbody>{series.buckets.map(bucket => <tr key={bucket.bucket_start}>
          <td>{slotRange({ key: bucket.bucket_start, start: bucket.start, end: bucket.end })}</td><td>{duration(bucket.mean_sleep_ms)}</td><td>{duration(bucket.mean_session_ms)}</td>
          <td>{bucket.observed_days}</td><td>{bucket.session_count}</td><td>{num(bucket.mean_awakening_count, 1)}</td>
          <td><FlagChips flags={bucket.flags}/></td><td><BucketSource bucket={bucket} sources={series.sources} selected={series.selected_source}/></td>
        </tr>)}</tbody>
      </table></div>
    </details>
  </>;
}

function observedMeanOf(buckets: SleepBucket[], key: 'mean_session_ms') {
  return observedMean(buckets.map(bucket => ({ mean_sleep_ms: bucket[key], observed_days: bucket.recorded_days }))).value;
}

function meanAwakenings(buckets: (SleepBucket & { flags?: string[] })[]) {
  let total = 0, days = 0;
  for (const bucket of buckets) {
    if (bucket.mean_awakening_count === null || !bucket.awakening_days) continue;
    total += Number(bucket.mean_awakening_count) * bucket.awakening_days;
    days += bucket.awakening_days;
  }
  return days ? total / days : null;
}

function NightDetail({ data }: { data: SleepView }) {
  const graph = data.day;
  const [selected, setSelected] = useState<number | null>(null);
  const [others, setOthers] = useState(false);
  if (!graph?.summary) return <Empty title={`No night recorded for ${formatDay(data.anchor)}.`}>Nights belong to the day you woke up.</Empty>;
  const summary = graph.summary;
  const view = nightView(graph.sessions, graphIntervals(graph.sessions, graph.segments), selected ?? graph.main_session, others);
  return <section className="card">
    <h2>Night ending {formatDay(graph.day)}</h2>
    <dl className="stats-row">
      <Stat label="Asleep" value={duration(summary.sleep_ms)} sub="deep + light + dream"/>
      <Stat label="Recorded sessions" value={duration(summary.session_ms)} sub={plural(summary.session_count, 'session')}/>
      <Stat label="Awake" value={duration(summary.awake_ms)}/>
      <Stat label="Nap label" value={duration(summary.nap_ms)}/>
      <Stat label="Unknown" value={duration(summary.unknown_ms)}/>
      <Stat label="Interruptions" value={summary.awakening_count ?? '—'}/>
    </dl>
    <p className="chips"><FlagChips flags={summary.flags}/>{summary.conflict_count > 0 && <span className="hint">{plural(summary.conflict_count, 'overlap')} resolved.</span>}
      <span className="hint">Method {summary.method_version} · {summary.device_code} · {summary.source_code}</span></p>
    {graph.truncated && <p className="hint">The night has more stages than can be drawn; totals above are complete.</p>}
    {graph.sessions.length > 1 && <div className="inline-controls">
      <label>Session <select value={view?.main.ordinal ?? ''} onChange={event => setSelected(Number(event.target.value))}>
        {graph.sessions.map(session => <option key={session.ordinal} value={session.ordinal}>
          {clockLabel(localHour(session.start_at, session.utc_offset_minutes, graph.day))} – {clockLabel(localHour(session.end_at, session.utc_offset_minutes, graph.day))}
          {session.ordinal === graph.main_session ? ' (main)' : ''}</option>)}
      </select></label>
      <label className="check"><input type="checkbox" checked={others} onChange={event => setOthers(event.target.checked)}/> Include naps and other sessions</label>
    </div>}
    {view ? <>
      <Hypnogram view={view} day={graph.day}/>
      <div className="table-scroll"><table className="data-table compact">
        <caption>Stages in the displayed span ({duration(view.span)}, UTC{offsetLabel(view.range.offset)})</caption>
        <thead><tr><th>Stage</th><th>Duration</th><th>Share</th></tr></thead>
        <tbody>{(['deep', 'light', 'dream', 'awake', 'nap', 'unknown', 'gap'] as const).map(stage => <tr key={stage}>
          <th scope="row">{stage === 'gap' ? 'Not recorded' : STAGE_LABELS[stage]}</th><td>{duration(view.totals[stage])}</td>
          <td>{(view.totals[stage] / view.span * 100).toFixed(1)}%</td></tr>)}</tbody>
      </table></div>
    </> : <p className="muted">This night has no stages to draw.</p>}
  </section>;
}

function Comparison({ current, previous, start, end }: { current: SleepBucket[]; previous: SleepBucket[]; start: string; end: string }) {
  const now = observedMean(current), before = observedMean(previous);
  const difference = now.value !== null && before.value !== null ? now.value - before.value : null;
  return <section className="card">
    <h2>Compared with the previous period</h2>
    <dl className="stats-row">
      <Stat label="This period" value={duration(now.value)} sub={plural(now.days, 'night')}/>
      <Stat label={`${formatDay(start)} – ${formatDay(end === start ? end : new Date(Date.parse(`${end}T00:00:00Z`) - 86400000).toISOString().slice(0, 10))}`}
        value={duration(before.value)} sub={plural(before.days, 'night')}/>
      <Stat label="Difference" value={difference === null ? '—' : `${difference >= 0 ? '+' : ''}${duration(difference)}`} sub="mean per recorded night"/>
    </dl>
    <p className="hint">Nights without a recording are not counted as zero.</p>
  </section>;
}
