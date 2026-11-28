// Hypnogram and sleep timing (adapted from the legacy SleepGraphs.tsx to minute offsets and
// compact segments).

import { useState } from 'react';
import { duration, offsetLabel } from '../../../lib/format.ts';
import { Axes, chartMargin, linearTimeTicks, slotTimeTicks, useWidth } from '../../../components/Chart.tsx';
import { clockLabel, hypnogramPosition, localHour, SLEEP_STAGES, timingRange, type NightView, type SleepStage, type TimingSession } from '../../../lib/sleep-plot.ts';
import { clockTicks } from '../../../lib/ticks.ts';
import { chartSlot, formatDay, shiftDay } from '../../../lib/time.ts';

export const STAGE_LABELS: Record<SleepStage, string> = { awake: 'Awake', dream: 'Dream', light: 'Light', deep: 'Deep', nap: 'Nap label', unknown: 'Unknown' };
export const STAGE_COLORS: Record<SleepStage, string> = { awake: '#e3b073', dream: '#a48bc2', light: '#7aa4ce', deep: '#3d5c9b', nap: '#7eb4a3', unknown: '#b6beb9' };

export function SleepLegend() {
  return <div className="chart-legend">{SLEEP_STAGES.map(stage => <span key={stage}><i style={{ background: STAGE_COLORS[stage] }}/>{STAGE_LABELS[stage]}</span>)}
    <span>Blank = not recorded</span></div>;
}

const HYPNOGRAM_HEIGHT = 216;

/** The night's stages over time: stage rows (labelled y ticks with a grid line each) and hour
 * ticks on the night's offset (x), from the shared axes (docs/reference/web-app.md §8.1). */
export function Hypnogram({ view, day }: { view: NightView; day: string }) {
  const [active, setActive] = useState<number | null>(null);
  const [box, width] = useWidth<HTMLDivElement>();
  const time = (instant: number, offset: number) => clockLabel(localHour(instant, offset, day));
  const item = active === null ? null : view.intervals[active];
  const margin = chartMargin(SLEEP_STAGES.map(stage => STAGE_LABELS[stage]));
  margin.top = 10;
  const plotWidth = width - margin.left - margin.right;
  const row = (HYPNOGRAM_HEIGHT - margin.top - margin.bottom) / SLEEP_STAGES.length;
  const rowY = (stage: SleepStage) => margin.top + row * (SLEEP_STAGES.indexOf(stage) + 0.5);
  const xTicks = linearTimeTicks(view.range.start, view.range.end, view.range.offset, margin, plotWidth);
  const yTicks = SLEEP_STAGES.map(stage => ({ y: rowY(stage), label: STAGE_LABELS[stage] }));
  const barHeight = Math.min(14, row * 0.45);
  return <figure className="hypnogram" aria-label="Sleep stage hypnogram" data-chart>
    <div className="chart-readout" aria-live="polite">{item
      ? `${STAGE_LABELS[item.stage]} · ${time(item.start, item.offset)}–${time(item.end, item.offset)} · ${duration(item.end - item.start)}`
      : <span className="muted">Hover a stage, or focus the chart and use the arrow keys.</span>}</div>
    <div ref={box} className="chart-box" tabIndex={0} role="application" aria-label={`Hypnogram with ${view.intervals.length} stage intervals; use the arrow keys.`}
      onBlur={() => setActive(null)} onMouseLeave={() => setActive(null)}
      onKeyDown={event => {
        if (event.key === 'ArrowRight') setActive(value => Math.min(view.intervals.length - 1, (value ?? -1) + 1));
        else if (event.key === 'ArrowLeft') setActive(value => Math.max(0, (value ?? view.intervals.length) - 1));
        else return;
        event.preventDefault();
      }}>
      <svg width={width} height={HYPNOGRAM_HEIGHT} aria-hidden>
        <Axes width={width} height={HYPNOGRAM_HEIGHT} margin={margin} xTicks={xTicks} yTicks={yTicks}/>
        {view.intervals.map((interval, index) => {
          const position = hypnogramPosition(view.range, interval);
          const left = margin.left + position.left / 1000 * plotWidth;
          const y = rowY(interval.stage);
          const previous = view.intervals[index - 1];
          return <g key={`${interval.ordinal}-${index}`}>
            {previous && previous.end === interval.start && <line x1={left} x2={left} y1={rowY(previous.stage)} y2={y}
              stroke={STAGE_COLORS[interval.stage]} strokeWidth="1.5"/>}
            <rect x={left} y={y - barHeight / 2} width={Math.max(position.width / 1000 * plotWidth, 0.75)} height={barHeight} fill={STAGE_COLORS[interval.stage]}
              opacity={active === null || active === index ? 1 : 0.55} onMouseEnter={() => setActive(index)}/>
          </g>;
        })}
      </svg>
    </div>
    <p className="hint">Times on the night's clock, UTC{offsetLabel(view.range.offset)}.</p>
    <SleepLegend/>
  </figure>;
}

const TIMING_HEIGHT = 300;
const TIMING_COLORS: Record<TimingSession['segments'][number]['stage'], string> = { asleep: '#3d5c9b', awake: '#e3b073', nap: '#7eb4a3', unknown: '#b6beb9' };

/** Recorded sessions per wake day: dates on x (one column per day), the local clock on y (hour
 * ticks across midnight, a grid line each). Each session is a button that opens its day. */
export function SleepTiming({ items, start, end, onDay }: { items: TimingSession[]; start: string; end: string; onDay: (day: string) => void }) {
  const [box, width] = useWidth<HTMLDivElement>();
  const range = timingRange(items);
  const days: string[] = [];
  for (let day = start; day < end && days.length < 7; day = shiftDay(day, 1)) days.push(day);
  if (!range) return <p className="muted">No sessions recorded in these days.</p>;
  const axis = clockTicks(range.min, range.max, TIMING_HEIGHT - 22 - 36);
  const margin = chartMargin(axis.ticks.map(tick => tick.label));
  const plotWidth = width - margin.left - margin.right;
  const plotHeight = TIMING_HEIGHT - margin.top - margin.bottom;
  const slots = days.map(day => chartSlot({ key: day, start: day, end: shiftDay(day, 1) }));
  const band = plotWidth / Math.max(1, days.length);
  const y = (hour: number) => margin.top + (hour - axis.domain[0]) / (axis.domain[1] - axis.domain[0]) * plotHeight;
  const xTicks = slotTimeTicks(slots, 0, margin, plotWidth);
  const yTicks = axis.ticks.map(tick => ({ y: y(tick.value), label: tick.label }));
  const barWidth = Math.max(8, Math.min(28, band * 0.55));
  return <figure className="timing" aria-label="Sleep timing: recorded sessions by wake day" data-chart>
    <div ref={box} className="chart-box">
      <svg width={width} height={TIMING_HEIGHT} role="group" aria-label="Sessions by wake day">
        {days.map((day, index) => <rect key={day} x={margin.left + band * index + 2} y={margin.top} width={Math.max(0, band - 4)} height={plotHeight}
          className="timing-column" aria-hidden/>)}
        <g aria-hidden><Axes width={width} height={TIMING_HEIGHT} margin={margin} xTicks={xTicks} yTicks={yTicks} unit="local time"/></g>
        {days.map((day, index) => items.filter(item => item.day === day).map(item => {
          const begin = localHour(item.start_at, item.utc_offset_minutes, day);
          const finish = localHour(item.end_at, item.utc_offset_minutes, day);
          const length = Date.parse(item.end_at) - Date.parse(item.start_at);
          const top = y(begin), height = Math.max(3, y(finish) - y(begin));
          const left = margin.left + band * index + band / 2 - barWidth / 2;
          const open = () => onDay(day);
          return <g key={`${day}-${item.ordinal}`} className="timing-session" role="button" tabIndex={0}
            aria-label={`${formatDay(day)}: session ${clockLabel(begin)} to ${clockLabel(finish)}, UTC${offsetLabel(item.utc_offset_minutes)}. Open the day.`}
            onClick={open} onKeyDown={event => { if (event.key === 'Enter' || event.key === ' ') { event.preventDefault(); open(); } }}>
            <title>{`${clockLabel(begin)}–${clockLabel(finish)}`}</title>
            <rect x={left} y={top} width={barWidth} height={height} rx={3} className="timing-frame"/>
            {length > 0 && item.segments.map((segment, segmentIndex) => {
              const from = (Date.parse(segment.start_at) - Date.parse(item.start_at)) / length;
              const to = (Date.parse(segment.end_at) - Date.parse(item.start_at)) / length;
              return Number.isFinite(from) && Number.isFinite(to) && to > from
                ? <rect key={segmentIndex} x={left + 1} y={top + from * height} width={Math.max(0, barWidth - 2)} height={(to - from) * height} fill={TIMING_COLORS[segment.stage] ?? TIMING_COLORS.unknown}/> : null;
            })}
          </g>;
        }))}
      </svg>
    </div>
    <figcaption className="chart-legend"><span><i className="timing-asleep"/>Asleep (deep, light, dream)</span><span><i className="timing-awake"/>Awake</span>
      <span><i className="timing-nap"/>Nap label</span><span><i className="timing-unknown"/>Unknown</span></figcaption>
  </figure>;
}
