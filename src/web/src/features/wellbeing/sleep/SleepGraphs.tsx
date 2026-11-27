// Hypnogram and sleep timing (adapted from the legacy SleepGraphs.tsx to minute offsets and
// compact segments).

import { useState } from 'react';
import { duration, offsetLabel } from '../../../lib/format.ts';
import { clockLabel, hypnogramPosition, localHour, SLEEP_STAGES, timingScale, type NightView, type SleepStage, type TimingSession } from '../../../lib/sleep-plot.ts';
import { formatDay, shiftDay } from '../../../lib/time.ts';

export const STAGE_LABELS: Record<SleepStage, string> = { awake: 'Awake', dream: 'Dream', light: 'Light', deep: 'Deep', nap: 'Nap label', unknown: 'Unknown' };
export const STAGE_COLORS: Record<SleepStage, string> = { awake: '#e3b073', dream: '#a48bc2', light: '#7aa4ce', deep: '#3d5c9b', nap: '#7eb4a3', unknown: '#b6beb9' };

export function SleepLegend() {
  return <div className="chart-legend">{SLEEP_STAGES.map(stage => <span key={stage}><i style={{ background: STAGE_COLORS[stage] }}/>{STAGE_LABELS[stage]}</span>)}
    <span>Blank = not recorded</span></div>;
}

export function Hypnogram({ view, day }: { view: NightView; day: string }) {
  const [active, setActive] = useState<number | null>(null);
  const time = (instant: number, offset: number) => clockLabel(localHour(instant, offset, day));
  const item = active === null ? null : view.intervals[active];
  return <figure className="hypnogram" aria-label="Sleep stage hypnogram">
    <div className="chart-readout" aria-live="polite">{item
      ? `${STAGE_LABELS[item.stage]} · ${time(item.start, item.offset)}–${time(item.end, item.offset)} · ${duration(item.end - item.start)}`
      : <span className="muted">Hover a stage, or focus the chart and use the arrow keys.</span>}</div>
    <div className="hypnogram-layout">
      <div className="hypnogram-labels" aria-hidden>{SLEEP_STAGES.map(stage => <span key={stage}>{STAGE_LABELS[stage]}</span>)}</div>
      <div className="chart-box" tabIndex={0} role="application" aria-label={`Hypnogram with ${view.intervals.length} stage intervals; use the arrow keys.`}
        onBlur={() => setActive(null)} onMouseLeave={() => setActive(null)}
        onKeyDown={event => {
          if (event.key === 'ArrowRight') setActive(value => Math.min(view.intervals.length - 1, (value ?? -1) + 1));
          else if (event.key === 'ArrowLeft') setActive(value => Math.max(0, (value ?? view.intervals.length) - 1));
          else return;
          event.preventDefault();
        }}>
        <svg viewBox="0 0 1000 180" preserveAspectRatio="none" aria-hidden>
          {SLEEP_STAGES.map((stage, index) => <line key={stage} x1="0" x2="1000" y1={15 + index * 30} y2={15 + index * 30} className="grid"/>)}
          {view.intervals.map((interval, index) => {
            const position = hypnogramPosition(view.range, interval);
            const y = 15 + SLEEP_STAGES.indexOf(interval.stage) * 30;
            const previous = view.intervals[index - 1];
            return <g key={`${interval.ordinal}-${index}`}>
              {previous && previous.end === interval.start && <line x1={position.left} x2={position.left}
                y1={15 + SLEEP_STAGES.indexOf(previous.stage) * 30} y2={y} stroke={STAGE_COLORS[interval.stage]} strokeWidth="2" vectorEffect="non-scaling-stroke"/>}
              <rect x={position.left} y={y - 6} width={Math.max(position.width, 0.5)} height="12" fill={STAGE_COLORS[interval.stage]}
                opacity={active === null || active === index ? 1 : 0.55} onMouseEnter={() => setActive(index)}/>
            </g>;
          })}
        </svg>
      </div>
    </div>
    <div className="axis-row"><span>{time(view.range.start, view.range.offset)}</span><span>{time(view.range.end, view.range.offset)} · UTC{offsetLabel(view.range.offset)}</span></div>
    <SleepLegend/>
  </figure>;
}

export function SleepTiming({ items, start, end, onDay }: { items: TimingSession[]; start: string; end: string; onDay: (day: string) => void }) {
  const scale = timingScale(items);
  const days: string[] = [];
  for (let day = start; day < end && days.length < 7; day = shiftDay(day, 1)) days.push(day);
  if (!scale) return <p className="muted">No sessions recorded in these days.</p>;
  const y = (hour: number) => (hour - scale.min) / (scale.max - scale.min) * 100;
  const columns = `64px repeat(${days.length}, minmax(34px, 1fr))`;
  return <figure className="timing" aria-label="Sleep timing: recorded sessions by wake day">
    <div className="timing-layout" style={{ gridTemplateColumns: columns }}>
      <div className="timing-axis" aria-hidden>{scale.ticks.map(hour => <span key={hour} style={{ top: `${y(hour)}%` }}>{clockLabel(hour)}</span>)}</div>
      {days.map(day => <div className="timing-column" key={day}>
        {scale.ticks.map(hour => <span className="timing-grid" key={hour} style={{ top: `${y(hour)}%` }}/>)}
        {items.filter(item => item.day === day).map(item => {
          const begin = localHour(item.start_at, item.utc_offset_minutes, day);
          const finish = localHour(item.end_at, item.utc_offset_minutes, day);
          const length = Date.parse(item.end_at) - Date.parse(item.start_at);
          return <button type="button" key={item.ordinal} className="timing-session" style={{ top: `${y(begin)}%`, height: `${y(finish) - y(begin)}%` }}
            aria-label={`${formatDay(day)}: session ${clockLabel(begin)} to ${clockLabel(finish)}, UTC${offsetLabel(item.utc_offset_minutes)}. Open the day.`}
            title={`${clockLabel(begin)}–${clockLabel(finish)}`} onClick={() => onDay(day)}>
            {item.segments.map((segment, index) => <span key={index} className={`timing-segment timing-${segment.stage}`}
              style={{ top: `${(Date.parse(segment.start_at) - Date.parse(item.start_at)) / length * 100}%`,
                       height: `${(Date.parse(segment.end_at) - Date.parse(segment.start_at)) / length * 100}%` }}/>)}
          </button>;
        })}
      </div>)}
    </div>
    <div className="timing-dates" style={{ gridTemplateColumns: columns }} aria-hidden><span/>{days.map(day => <span key={day}>{formatDay(day, 'short')}</span>)}</div>
    <figcaption className="chart-legend"><span><i className="timing-asleep"/>Asleep (deep, light, dream)</span><span><i className="timing-awake"/>Awake</span>
      <span><i className="timing-nap"/>Nap label</span><span><i className="timing-unknown"/>Unknown</span></figcaption>
  </figure>;
}
