// Wellbeing › Activity: Move (kcal), Steps, Workouts — `?metric=`. Move and steps: hourly values
// and rings on Day, daily totals against the goal on Week/Month, monthly daily averages on Year
// and longer. Workouts: active time and count per day or month, split by type; the day's
// workouts with their heart-rate track on demand.

import { useState } from 'react';
import { useApi } from '../../../api/client.ts';
import type { ActivityView, Workout } from '../../../api/types.ts';
import { setQuery, useLocation } from '../../../app/router.tsx';
import { SampleChart, SlotChart } from '../../../components/Chart.tsx';
import { ErrorBoundary } from '../../../components/ErrorBoundary.tsx';
import { Async, Empty, ErrorBanner, Loading, PageHeader } from '../../../components/States.tsx';
import { clockAt, duration, num, offsetLabel, plural } from '../../../lib/format.ts';
import { sampleSegments, toNumber } from '../../../lib/plot.ts';
import { clockIn } from '../../../lib/ticks.ts';
import { chartSlot, formatDay, slotRange, slots as makeSlots, WINDOWS, type Window } from '../../../lib/time.ts';
import { BucketSource, FlagChips, FlagHints, PeriodControls, SourcePicker, Stat, WellbeingNote, usePeriod, useView } from '../shared.tsx';

const METRICS = { move: { label: 'Move', unit: 'kcal' }, steps: { label: 'Steps', unit: 'steps' }, workouts: { label: 'Workouts', unit: 'min' } } as const;
type Metric = keyof typeof METRICS;
const COLORS: Record<Metric, string> = { move: '#c2553f', steps: '#3d6f9b', workouts: '#3f8f5d' };

export default function Activity() {
  const { search } = useLocation();
  const metric = (Object.keys(METRICS).includes(search.get('metric') ?? '') ? search.get('metric') : 'move') as Metric;
  const state = usePeriod('week', WINDOWS);
  const view = useView<ActivityView>('activity', state.period, state.source, { activity_metric: metric });
  return <div className="page">
    <PageHeader eyebrow="Wellbeing" title="Activity" subtitle="Move, steps and workouts as reported by your devices."/>
    <WellbeingNote>Values are device estimates, read as stored. Goals come from the profile.</WellbeingNote>
    <div className="segmented metric-tabs" role="tablist" aria-label="Activity metric">
      {(Object.keys(METRICS) as Metric[]).map(key => <button key={key} type="button" role="tab" aria-selected={metric === key}
        className={metric === key ? 'active' : ''} onClick={() => setQuery({ metric: key })}>{METRICS[key].label}</button>)}
    </div>
    <div className="toolbar">
      <PeriodControls period={state.period} allowed={WINDOWS} onWindow={state.setWindow} onAnchor={state.setAnchor}/>
      <SourcePicker series={view.data?.series} value={state.source} onChange={state.setSource}/>
    </div>
    <Async state={view} loadingLabel="Loading activity…">{data => <ActivityBody data={data} metric={metric} show={state.show}/>}</Async>
  </div>;
}

function ActivityBody({ data, metric, show }: { data: ActivityView; metric: Metric; show: (window: Window, anchor: string) => void }) {
  const series = data.series;
  const unit = METRICS[metric].unit;
  const hourly = series.resolution === 'hour';
  if (!series.buckets.length && !data.day?.summaries.length) {
    return <Empty title="No activity data for this period.">{series.sources.length ? 'Try another period or source.' : 'Activity appears here after a device import.'}</Empty>;
  }
  if (metric === 'workouts') return <WorkoutsBody data={data} show={show}/>;
  const goal = data.goal;
  if (hourly) return <DayView data={data} metric={metric}/>;
  const resolution = series.resolution as 'day' | 'month';
  const slotList = makeSlots(series.start, series.end, resolution === 'month' ? 'month' : 'day');
  const byKey = new Map(series.buckets.map(bucket => [bucket.bucket_start, bucket]));
  const value = (key: string) => { const bucket = byKey.get(key); return toNumber(resolution === 'month' ? bucket?.average ?? null : bucket?.total ?? null); };
  return <>
    {series.summary && <dl className="stats-row">
      <Stat label="Total" value={`${num(series.summary.total, 0)} ${unit}`}/>
      <Stat label="Daily average" value={`${num(series.summary.average, 0)} ${unit}`} sub={plural(series.summary.observed_days, 'day') + ' with data'}/>
      {goal !== null && <Stat label="Goal" value={`${num(goal)} ${unit}`} sub={series.goal_is_default ? 'default goal' : 'from the profile'}/>}
    </dl>}
    <section className="card">
      <h2>{resolution === 'month' ? `Daily average per month · ${METRICS[metric].label}` : `${METRICS[metric].label} per day`}</h2>
      <SlotChart label={`${METRICS[metric].label} per ${resolution}`} slots={slotList.map(chartSlot)} unit={unit}
        series={[{ id: metric, label: METRICS[metric].label, kind: 'bar', color: COLORS[metric], values: slotList.map(slot => value(slot.key)) }]}
        goal={goal !== null ? { value: goal, label: `goal ${num(goal)}` } : null}
        readout={index => {
          const slot = slotList[index]; const bucket = byKey.get(slot.key);
          if (!bucket) return <><strong>{slotRange(slot)}</strong> · no data</>;
          return <><strong>{slotRange(slot)}</strong> · {resolution === 'month' ? `${num(bucket.average, 0)} ${unit}/day · ${plural(bucket.observed_days, 'day')}` : `${num(bucket.total, 0)} ${unit}`}
            {' '}<BucketSource bucket={bucket} sources={series.sources} selected={series.selected_source}/></>;
        }}
        onSelect={index => show(resolution === 'month' ? 'month' : 'day', slotList[index].start)}/>
      <FlagHints buckets={series.buckets}/>
    </section>
  </>;
}

/** Workouts of a period: active time per day or month (a period without a bar had none
 * recorded), totals and the split by type. Day: the workouts themselves. */
function WorkoutsBody({ data, show }: { data: ActivityView; show: (window: Window, anchor: string) => void }) {
  const series = data.series;
  if (data.window === 'day') return data.day ? <WorkoutList day={data.day}/> : <Empty title="No workouts reported for this day."/>;
  if (!series.buckets.length) return <Empty title="No workouts in this period.">{series.sources.length ? 'Try another period or source.' : 'Workouts appear here after a device import.'}</Empty>;
  const resolution = series.resolution === 'month' ? 'month' : 'day';
  const slotList = makeSlots(series.start, series.end, resolution);
  const byKey = new Map(series.buckets.map(bucket => [bucket.bucket_start, bucket]));
  return <>
    {series.summary && <dl className="stats-row">
      <Stat label="Workouts" value={num(series.summary.workouts ?? null)} sub={`on ${plural(series.summary.observed_days, 'day')}`}/>
      <Stat label="Active time" value={duration(series.summary.duration_ms)} sub="pauses excluded"/>
    </dl>}
    <section className="card">
      <h2>{`Active time per ${resolution} · Workouts`}</h2>
      <SlotChart label={`Workouts per ${resolution}`} slots={slotList.map(chartSlot)} unit="min"
        series={[{ id: 'workouts', label: 'Active time', kind: 'bar', color: COLORS.workouts, values: slotList.map(slot => toNumber(byKey.get(slot.key)?.total ?? null)) }]}
        readout={index => {
          const slot = slotList[index]; const bucket = byKey.get(slot.key);
          if (!bucket) return <><strong>{slotRange(slot)}</strong> · no workouts</>;
          return <><strong>{slotRange(slot)}</strong> · {num(bucket.total, 0)} min · {plural(bucket.workouts ?? 0, 'workout')}
            {' '}<BucketSource bucket={bucket} sources={series.sources} selected={series.selected_source}/></>;
        }}
        onSelect={index => show(resolution === 'month' ? 'month' : 'day', slotList[index].start)}/>
    </section>
    <section className="card"><h2>By type</h2>
      <div className="table-scroll"><table className="data-table compact"><thead><tr><th>Activity</th><th>Workouts</th><th>Active time</th><th>Share</th></tr></thead>
        <tbody>{series.breakdown.map(item => <tr key={item.activity}><td>{activityName(item.activity)}</td><td>{item.workouts}</td>
          <td>{duration(item.duration_ms)}</td><td>{item.percentage === null ? '—' : `${num(item.percentage, 1)}%`}</td></tr>)}</tbody></table></div></section>
  </>;
}

function WorkoutList({ day }: { day: NonNullable<ActivityView['day']> }) {
  return <section className="card"><h2>Workouts on {formatDay(day.day)}</h2>
    {day.workouts.length ? <ul className="workouts">{day.workouts.map(workout => <WorkoutItem key={workout.workout_key} workout={workout} source={day.source_key}/>)}</ul>
      : <Empty title="No workouts reported for this day."/>}
    {!!day.hidden_workouts && <p className="hint">{plural(day.hidden_workouts, 'very short workout')} not listed.</p>}
  </section>;
}

function activityName(value: string) {
  return value ? value.charAt(0).toUpperCase() + value.slice(1).replace(/_/g, ' ') : 'Unclassified';
}

function DayView({ data, metric }: { data: ActivityView; metric: Metric }) {
  const series = data.series;
  const unit = METRICS[metric].unit;
  const hours = series.buckets as unknown as Hour[];
  const day = data.day;
  const axis = hourAxis(series.start, hours);
  return <>
    {day && <section className="card"><h2>{formatDay(day.day)}</h2>
      <div className="rings">{(['move', 'steps'] as Metric[]).map(key => {
        const summary = day.summaries.find(item => item.metric === key);
        const value = toNumber(summary?.value_num ?? null);
        const target = summary?.goal ?? null;
        const share = value !== null && target ? Math.min(1, value / target) : null;
        return <div className="ring" key={key}>
          <svg viewBox="0 0 64 64" aria-hidden><circle cx="32" cy="32" r="26" className="ring-track"/>
            {share !== null && <circle cx="32" cy="32" r="26" className="ring-value" stroke={COLORS[key]} strokeDasharray={`${share * 163.4} 163.4`} transform="rotate(-90 32 32)"/>}</svg>
          <div><strong>{METRICS[key].label}</strong><span>{summary ? `${num(summary.value_num, 0)} ${METRICS[key].unit}` : 'no data'}</span>
            {target !== null && <small>goal {num(target)}{value !== null ? ` · ${Math.round(value / target * 100)}%` : ''}</small>}
            {summary?.unavailable_reason && <small>{summary.unavailable_reason.replace(/_/g, ' ')}</small>}<FlagChips flags={summary?.flags}/></div>
        </div>;
      })}</div>
    </section>}
    <section className="card"><h2>{METRICS[metric].label} by hour</h2>
      {hours.length ? <>
        <SlotChart label={`${METRICS[metric].label} by hour`} unit={unit} zone={axis.offset} slots={axis.slots}
          series={[{ id: 'hours', label: METRICS[metric].label, kind: 'bar', color: COLORS[metric], values: axis.hours.map(hour => toNumber(hour?.value_num)) }]}
          readout={index => { const hour = axis.hours[index]; return hour
            ? <><strong>{hour.local_time} (UTC{offsetLabel(hour.utc_offset_minutes)})</strong> · {num(hour.value_num, 0)} {unit}</>
            : <><strong>{clockIn(axis.slots[index].start, axis.offset)} (UTC{offsetLabel(axis.offset)})</strong> · no value</>; }}/>
        <p className="hint">Hourly total {num(series.hourly_total ?? null, 0)} {unit}; day total {num(series.day_total ?? null, 0)} {unit}.
          {series.hourly_complete ? ' The hours cover the whole day.' : ' The hours do not cover the whole day, so the two totals can differ.'}</p>
      </> : <Empty title="No hourly values for this day."/>}
    </section>
    {day && <WorkoutList day={day}/>}
  </>;
}

type Hour = { bucket_start: string; local_time: string; utc_offset_minutes: number; value_num: string | null; flags: string[] };

/** The day's 24 local hours (from midnight at the first hour's offset), so missing hours stay
 * empty slots and the hour ticks line up; with an offset change in the day (the hours do not
 * fit those 24 slots) the reported hours are used as they are. */
function hourAxis(day: string, hours: Hour[]) {
  const offset = hours[0]?.utc_offset_minutes ?? 0;
  const midnight = Date.parse(`${day}T00:00:00Z`) - offset * 60000;
  const slots = Array.from({ length: 24 }, (_, index) => ({ key: String(index), start: midnight + index * 3600000, end: midnight + (index + 1) * 3600000 }));
  const byStart = new Map(hours.map(hour => [Date.parse(hour.bucket_start), hour]));
  if (Number.isFinite(midnight) && hours.every(hour => slots.some(slot => slot.start === Date.parse(hour.bucket_start)))) {
    return { offset, slots, hours: slots.map(slot => byStart.get(slot.start) ?? null) };
  }
  return { offset, hours: hours as (Hour | null)[], slots: hours.map(hour => { const start = Date.parse(hour.bucket_start); return { key: hour.bucket_start, start, end: start + 3600000 }; }) };
}

/** Samples are `{t: seconds since start_at, bpm}` (the backend converts the stored pairs);
 * anything without a finite time or value is left out of the chart. */
function WorkoutTrack({ track, offset }: { track: { start_at: string; end_at: string; samples: { t: number; bpm: number }[]; truncated: boolean; excluded?: number; pulse_basis?: string | null }; offset: number }) {
  const start = Date.parse(track.start_at);
  const points = Number.isFinite(start) ? track.samples.map(sample => ({ time: start + Number(sample.t) * 1000, value: Number(sample.bpm) }))
    .filter(point => Number.isFinite(point.time) && Number.isFinite(point.value)).sort((a, b) => a.time - b.time) : [];
  const sampled = track.pulse_basis === 'heart_rate_samples';  // the watch's ordinary samples, minutes apart
  if (!points.length) return <p className="muted">No heart-rate samples for this workout.</p>;
  const first = Math.min(start, points[0].time);
  const end = Math.max(Date.parse(track.end_at) || first, points[points.length - 1].time);
  return <>
    <SampleChart label="Workout heart rate" unit="bpm" segments={sampleSegments(points, (sampled ? 15 : 5) * 60000)} start={first} end={end} height={180}
      zone={offset} color="#c2553f"/>
    {sampled && <p className="hint">Drawn from the regular heart-rate samples during the workout; the source sent no curve of its own.</p>}
    {(track.truncated || !!track.excluded) && <p className="hint">{track.truncated ? 'The track has more samples than are drawn. ' : ''}
      {track.excluded ? `${plural(track.excluded, 'stored sample')} could not be read and ${track.excluded === 1 ? 'is' : 'are'} not shown.` : ''}</p>}
  </>;
}

function WorkoutItem({ workout, source }: { workout: Workout; source: string | null }) {
  const [open, setOpen] = useState(false);
  const track = useApi<{ start_at: string; end_at: string; utc_offset_minutes: number; maximum_pulse: number | null; average_pulse: string | null; samples: { t: number; bpm: number }[]; truncated: boolean; excluded?: number; pulse_basis?: string | null }>(
    open && source ? '/api/wellbeing/activity/workout-heart-rate' : null, { source, workout: workout.workout_key });
  const offset = workout.utc_offset_minutes;
  return <li className="workout">
    <div className="workout-head">
      <strong>{activityName(workout.activity)}</strong>
      <span>{clockAt(workout.start_at, offset)}–{clockAt(workout.end_at, offset)} (UTC{offsetLabel(offset)})</span>
      <span>{duration(workout.duration_ms)}</span>
      {workout.calories_kcal && <span>{num(workout.calories_kcal, 0)} kcal</span>}
      {workout.steps !== null && <span>{num(workout.steps)} steps</span>}
      {workout.distance_m && <span>{num(workout.distance_m, 0)} m</span>}
      {workout.average_pulse && <span title={workout.pulse_basis === 'heart_rate_samples' ? 'Mean of the regular heart-rate samples during the workout' : 'As reported by the device'}>avg {num(workout.average_pulse, 0)} bpm</span>}
      <FlagChips flags={workout.flags}/>
      <button type="button" className="button small" aria-expanded={open} onClick={() => setOpen(value => !value)}>{open ? 'Hide heart rate' : 'Heart rate'}</button>
    </div>
    {open && <ErrorBoundary label="Workout heart rate" resetKey={track.data}>{track.error ? <ErrorBanner error={track.error} title="No heart-rate track." onRetry={track.reload}/>
      : !track.data ? <Loading label="Loading heart rate…"/> : <WorkoutTrack track={track.data} offset={offset}/>}</ErrorBoundary>}
  </li>;
}
