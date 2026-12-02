// SVG charts. `SlotChart` draws bucketed series (bars, point lines, min–max ranges, dots,
// blood-pressure bars) over calendar slots; `SampleChart` draws time-stamped samples. Both are
// keyboard accessible: the chart is one focusable element, arrow keys move between
// slots/samples, Enter selects, and the active value is read out in a live region above the
// plot. Each chart sits in its own error boundary, so one failing chart shows an inline error
// instead of blanking the app. Drawing rules: docs/reference/web-app.md §8; axes, ticks and grid
// (§8.1) come from lib/ticks.ts through `Axes`, which every chart (also the sleep graphs) uses.

import { useEffect, useRef, useState, type ComponentProps, type KeyboardEvent, type ReactNode } from 'react';
import { bpBar, pointLinks, scale } from '../lib/plot.ts';
import { clampLabel, clockIn, formatValueTick, slotTickPositions, timeLabels, timeTicks, valueTicks, type TickZone } from '../lib/ticks.ts';
import { ErrorBoundary } from './ErrorBoundary.tsx';

/** One blood-pressure slot: the representative reading (bar from diastolic to systolic) and
 * the bucket's full range (whisker) with the reading's category colour. */
export type BpPoint = { systolic: number; diastolic: number; systolicMax: number | null; diastolicMin: number | null; count: number; color: string };

export type SlotSeries =
  | { id: string; label: string; kind: 'bar' | 'dot'; color: string; values: (number | null)[]; muted?: boolean[] }
  /** A point series: every value has a marker; values up to `maxStep` slots apart are joined
   * by a solid line, further apart by a dashed one (default 1: any empty slot dashes). */
  | { id: string; label: string; kind: 'line'; color: string; values: (number | null)[]; maxStep?: number }
  | { id: string; label: string; kind: 'range'; color: string; values: ([number, number] | null)[] }
  | { id: string; label: string; kind: 'bp'; color: string; values: (BpPoint | null)[] };

export type HorizontalBand = { from: number; to: number; color: string; label: string };

export function useWidth<T extends HTMLElement>(fallback = 640) {
  const ref = useRef<T>(null);
  const [width, setWidth] = useState(fallback);
  useEffect(() => {
    const node = ref.current;
    if (!node) return;
    const update = () => setWidth(Math.max(260, Math.floor(node.clientWidth)));
    update();
    const observer = new ResizeObserver(update);
    observer.observe(node);
    return () => observer.disconnect();
  }, []);
  return [ref, width] as const;
}

// ---- Axes (docs/reference/web-app.md §8.1) ----------------------------------------------------------

export type Margin = { left: number; right: number; top: number; bottom: number };
export type XTick = { x: number; main: string; sub: string | null };
export type YTick = { y: number; label: string };

/** Top margin leaves room for the unit; the bottom one for two label lines (value, larger unit). */
const TOP = 22, BOTTOM = 36, RIGHT = 14;
const CHAR = 5.8;

/** Plot margins for y labels of the given texts (left margin fits the longest one). */
export function chartMargin(yLabels: string[], minLeft = 34): Margin {
  const longest = Math.max(0, ...yLabels.map(label => label.length));
  return { left: Math.max(minLeft, Math.ceil(longest * CHAR) + 12), right: RIGHT, top: TOP, bottom: BOTTOM };
}

/** Ticks of a time axis over [start, end] on a linear x scale. */
export function linearTimeTicks(start: number, end: number, zone: TickZone | undefined, margin: Margin, plotWidth: number): XTick[] {
  const ticks = timeTicks(start, end, plotWidth, zone, { includeEnd: true });
  const x = scale([start, end], [margin.left, margin.left + plotWidth]);
  const labels = timeLabels(ticks, zone);
  return ticks.times.map((time, index) => ({ x: x(time), ...labels[index] }));
}

/** Ticks of a time axis over equal-width slots (buckets); never finer than the slots unless
 * that leaves fewer than two ticks. */
export function slotTimeTicks(slots: { start: number; end: number }[], zone: TickZone | undefined, margin: Margin, plotWidth: number): XTick[] {
  const valid = slots.filter(slot => Number.isFinite(slot.start) && Number.isFinite(slot.end) && slot.end > slot.start);
  if (!valid.length || valid.length !== slots.length) return [];
  const minStep = Math.max(...slots.map(slot => slot.end - slot.start));
  const start = slots[0].start, end = slots[slots.length - 1].end;
  let ticks = timeTicks(start, end, plotWidth, zone, { minStep });
  if (ticks.times.length < 2) ticks = timeTicks(start, end, plotWidth, zone);  // one or two slots: finer, interpolated ticks
  const positions = slotTickPositions(ticks.times, slots, margin.left, plotWidth / slots.length);
  const labels = timeLabels(ticks, zone);
  return ticks.times.flatMap((_, index) => positions[index] === null ? [] : [{ x: positions[index]!, ...labels[index] }]);
}

/** Grid lines at every tick (horizontal and vertical), tick labels on both axes, the value
 * axis unit (once, above the labels) and the baseline. Draw it after category bands and
 * before the data, so bands stay behind the grid. */
export function Axes({ width, height, margin, xTicks, yTicks, unit }: {
  width: number; height: number; margin: Margin; xTicks: XTick[]; yTicks: YTick[]; unit?: string;
}) {
  const bottom = height - margin.bottom;
  return <g className="axes">
    {yTicks.map(tick => <line key={`gy${tick.y}`} x1={margin.left} x2={width - margin.right} y1={tick.y} y2={tick.y} className="grid"/>)}
    {xTicks.map(tick => <line key={`gx${tick.x}`} x1={tick.x} x2={tick.x} y1={margin.top} y2={bottom} className="grid"/>)}
    {yTicks.map(tick => <text key={`ly${tick.y}`} x={margin.left - 6} y={tick.y + 3.5} className="axis-label" textAnchor="end" data-tick="y">{tick.label}</text>)}
    {xTicks.map(tick => <g key={`lx${tick.x}`}>
      <line x1={tick.x} x2={tick.x} y1={bottom} y2={bottom + 4} className="axis"/>
      <text x={clampLabel(tick.x, tick.main.length, width, CHAR)} y={bottom + 15} className="axis-label" textAnchor="middle" data-tick="x">{tick.main}</text>
      {tick.sub && <text x={clampLabel(tick.x, tick.sub.length, width, CHAR)} y={bottom + 27} className="axis-label axis-sub" textAnchor="middle">{tick.sub}</text>}
    </g>)}
    {unit && <text x={0} y={margin.top - 9} className="axis-label axis-unit" textAnchor="start" data-axis-unit>{unit}</text>}
    <line x1={margin.left} x2={width - margin.right} y1={bottom} y2={bottom} className="axis"/>
  </g>;
}

/** Raw extent of the slot series' values (and extra values such as a goal). */
function extentOf(series: SlotSeries[], extra: number[]): [number, number] | null {
  const values: number[] = [...extra];
  for (const item of series) {
    for (const value of item.values) {
      if (value === null) continue;
      if (Array.isArray(value)) values.push(value[0], value[1]);
      else if (typeof value === 'object') values.push(value.systolic, value.diastolic, ...(value.systolicMax !== null ? [value.systolicMax] : []), ...(value.diastolicMin !== null ? [value.diastolicMin] : []));
      else values.push(value);
    }
  }
  const finite = values.filter(Number.isFinite);
  return finite.length ? [Math.min(...finite), Math.max(...finite)] : null;
}

/** The value axis: nice ticks, the padded domain and the plot margins they need. */
function valueAxis(extent: [number, number] | null, height: number, zero: boolean) {
  const plotHeight = height - TOP - BOTTOM;
  const axis = valueTicks(extent?.[0] ?? 0, extent?.[1] ?? (zero ? 0 : 1), plotHeight, { zero });
  const labels = axis.ticks.map(tick => formatValueTick(tick, axis.step));
  return { ...axis, labels, margin: chartMargin(labels), plotHeight };
}

type SlotChartProps = ComponentProps<typeof SlotChartView>;

export function SlotChart(props: SlotChartProps) {
  return <ErrorBoundary label={props.label} resetKey={props.series}><SlotChartView {...props}/></ErrorBoundary>;
}

/** Slots are calendar buckets `[start, end)` in epoch ms (dates as UTC midnight with `zone` 0,
 * hours as instants with the source's offset); the x ticks come from these times. */
function SlotChartView({ slots, series, label, readout, onSelect, selected, height = 220, zero = true, bands = [],
                            goal, include = [], unit, zone = 0, legend = true }: {
  slots: { key: string; start: number; end: number }[];
  series: SlotSeries[];
  label: string;
  readout: (index: number) => ReactNode;
  onSelect?: (index: number) => void;
  selected?: number | null;
  height?: number;
  zero?: boolean;
  bands?: HorizontalBand[];
  goal?: { value: number; label: string } | null;
  /** Values the value axis must cover besides the data (e.g. a reference range). */
  include?: number[];
  /** The unit of the value axis, shown once above its labels. */
  unit: string;
  zone?: TickZone;
  legend?: boolean;
}) {
  const [box, width] = useWidth<HTMLDivElement>();
  const [active, setActive] = useState<number | null>(null);
  const count = Math.max(1, slots.length);
  const axis = valueAxis(extentOf(series, [...include, ...(goal ? [goal.value] : [])]), height, zero);
  const margin = axis.margin;
  const [y0, y1] = axis.domain;
  const plotWidth = width - margin.left - margin.right;
  const plotHeight = axis.plotHeight;
  const band = plotWidth / count;
  const x = (index: number) => margin.left + band * index + band / 2;
  const y = scale([y0, y1], [margin.top + plotHeight, margin.top]);
  const clampY = (value: number) => Math.max(margin.top, Math.min(margin.top + plotHeight, y(value)));
  const xTicks = slotTimeTicks(slots, zone, margin, plotWidth);
  const yTicks = axis.ticks.map((tick, index) => ({ y: y(tick), label: axis.labels[index] }));
  const barWidth = Math.max(1.5, Math.min(36, band * 0.7));
  const chosen = selected !== undefined && selected !== null && selected >= 0 && selected < count ? selected : null;
  const shown = active ?? chosen;

  const keys = (event: KeyboardEvent<HTMLDivElement>) => {
    const current = shown ?? -1;
    let next: number | null = null;
    if (event.key === 'ArrowRight') next = Math.min(count - 1, current + 1);
    else if (event.key === 'ArrowLeft') next = Math.max(0, current < 0 ? count - 1 : current - 1);
    else if (event.key === 'Home') next = 0;
    else if (event.key === 'End') next = count - 1;
    else if ((event.key === 'Enter' || event.key === ' ') && shown !== null && onSelect) {
      event.preventDefault();
      onSelect(shown);
      return;
    } else return;
    event.preventDefault();
    setActive(next);
  };

  return <figure className="chart" aria-label={label} data-chart>
    <div className="chart-readout" aria-live="polite">{shown !== null && shown < slots.length ? readout(shown)
      : <span className="muted">{onSelect ? 'Hover, or focus the chart and use the arrow keys; Enter or click opens a bucket.' : 'Hover, or focus the chart and use the arrow keys.'}</span>}</div>
    <div ref={box} className="chart-box" tabIndex={0} role="application" aria-label={`${label}. Use the left and right arrow keys to move between ${slots.length} periods.`}
      onKeyDown={keys} onBlur={() => setActive(null)} onMouseLeave={() => setActive(null)}>
      <svg width={width} height={height} role="img" aria-hidden>
        {bands.map(item => {
          const top = clampY(Math.min(item.to, y1)), bottom = clampY(Math.max(item.from, y0));
          return bottom > top ? <rect key={item.label + item.from} x={margin.left} y={top} width={plotWidth} height={bottom - top} fill={item.color}/> : null;
        })}
        {shown !== null && <rect x={margin.left + band * shown} y={margin.top} width={band} height={plotHeight} className="slot-active"/>}
        {chosen !== null && chosen !== shown && <rect x={margin.left + band * chosen} y={margin.top} width={band} height={plotHeight} className="slot-selected"/>}
        <Axes width={width} height={height} margin={margin} xTicks={xTicks} yTicks={yTicks} unit={unit}/>
        {goal && goal.value >= y0 && goal.value <= y1 && <g>
          <line x1={margin.left} x2={width - margin.right} y1={y(goal.value)} y2={y(goal.value)} className="goal-line"/>
          <text x={width - margin.right - 2} y={y(goal.value) - 4} className="axis-label goal-label" textAnchor="end">{goal.label}</text>
        </g>}
        {series.map(item => {
          if (item.kind === 'bar') {
            const base = clampY(Math.max(y0, Math.min(0, y1)));
            return <g key={item.id}>{item.values.map((value, index) => value === null ? null
              : <rect key={index} x={x(index) - barWidth / 2} y={Math.min(base, clampY(value))} width={barWidth}
                  height={Math.max(1, Math.abs(base - clampY(value)))} fill={item.color} opacity={item.muted?.[index] ? 0.45 : 1} rx={Math.min(3, barWidth / 4)}/>)}</g>;
          }
          if (item.kind === 'range') {
            return <g key={item.id}>{item.values.map((value, index) => value === null ? null
              : <g key={index}><line x1={x(index)} x2={x(index)} y1={clampY(value[0])} y2={clampY(value[1])} stroke={item.color} strokeWidth={Math.max(2, Math.min(8, band * 0.35))} strokeLinecap="round" opacity={0.45}/></g>)}</g>;
          }
          if (item.kind === 'bp') {
            return <g key={item.id} className="bp-bars">{item.values.map((value, index) => {
              const bar = value && bpBar(value, clampY, band);
              if (!value || !bar) return null;
              const cx = x(index), focus = index === shown;
              return <g key={index} className={focus ? 'bp-bar active' : 'bp-bar'}>
                {bar.whisker && <g stroke={value.color} strokeWidth={1.2} opacity={0.75}>
                  <line x1={cx} x2={cx} y1={bar.whisker.top} y2={bar.whisker.bottom}/>
                  <line x1={cx - bar.barWidth / 2} x2={cx + bar.barWidth / 2} y1={bar.whisker.top} y2={bar.whisker.top}/>
                  <line x1={cx - bar.barWidth / 2} x2={cx + bar.barWidth / 2} y1={bar.whisker.bottom} y2={bar.whisker.bottom}/>
                </g>}
                <rect x={cx - bar.barWidth / 2} y={bar.top} width={bar.barWidth} height={Math.max(1, bar.bottom - bar.top)} rx={bar.barWidth / 2}
                  fill={value.color} opacity={0.85} stroke={focus ? '#17302a' : 'none'} strokeWidth={focus ? 1.5 : 0}/>
                <circle cx={cx} cy={bar.top} r={focus ? bar.markerRadius + 1 : bar.markerRadius} fill={value.color} stroke="white" strokeWidth={1.2}/>
                <circle cx={cx} cy={bar.bottom} r={focus ? bar.markerRadius + 1 : bar.markerRadius} fill="white" stroke={value.color} strokeWidth={1.8}/>
              </g>;
            })}</g>;
          }
          const point = (index: number) => `${x(index).toFixed(1)},${clampY(item.values[index]!).toFixed(1)}`;
          const links = item.kind === 'line' ? pointLinks(item.values, item.maxStep ?? 1) : null;
          const markers = links ? links.markers : item.values.flatMap((value, index) => value === null || !Number.isFinite(value) ? [] : [index]);
          const radius = item.kind === 'dot' ? 3.5 : count > 120 ? 1.8 : count > 62 ? 2.2 : 3;
          return <g key={item.id}>
            {links?.solid.map(run => <path key={`s${run[0]}`} d={run.map((index, i) => `${i ? 'L' : 'M'}${point(index)}`).join('')}
              fill="none" stroke={item.color} strokeWidth={2} strokeLinejoin="round"/>)}
            {links?.dashed.map(([from, to]) => <path key={`d${from}`} d={`M${point(from)}L${point(to)}`} className="gap-link"
              fill="none" stroke={item.color} strokeWidth={1.5} strokeDasharray="4 4" opacity={0.7}/>)}
            {markers.map(index => <circle key={index} cx={x(index)} cy={clampY(item.values[index]!)} r={index === shown ? 4.5 : radius}
              fill={item.color} stroke="white" strokeWidth={item.kind === 'line' ? 1 : 0}/>)}
          </g>;
        })}
        {slots.map((slot, index) => <rect key={slot.key} x={margin.left + band * index} y={margin.top} width={band} height={plotHeight}
          fill="transparent" className={onSelect ? 'hit clickable' : 'hit'} onMouseEnter={() => setActive(index)}
          onClick={() => onSelect?.(index)}/>)}
      </svg>
    </div>
    {legend && series.length > 1 && <figcaption className="chart-legend">{series.filter(item => item.kind !== 'bp').map(item => <span key={item.id}><i style={{ background: item.color }}/>{item.label}</span>)}
      {goal && <span><i className="legend-goal"/>{goal.label}</span>}</figcaption>}
  </figure>;
}

export type Sample = { time: number; value: number };

type SampleChartProps = {
  segments: Sample[][]; start: number; end: number; label: string;
  /** The displayed time zone of the time axis: a fixed offset in minutes or an IANA name. */
  zone?: TickZone;
  readout?: (sample: Sample) => ReactNode; height?: number; color?: string; unit: string;
};

/** Samples over a time span; lines break where the caller split the segments. Samples with an
 * invalid time or value are not drawn, and tick labels are never asked for an invalid time. */
export function SampleChart(props: SampleChartProps) {
  return <ErrorBoundary label={props.label} resetKey={props.segments}><SampleChartView {...props}/></ErrorBoundary>;
}

function SampleChartView({ segments: rawSegments, start: rawStart, end: rawEnd, label, zone, readout, height = 220, color = 'var(--pine-light)', unit }: SampleChartProps) {
  const [box, width] = useWidth<HTMLDivElement>();
  const segments = rawSegments.map(segment => segment.filter(item => Number.isFinite(item.time) && Number.isFinite(item.value)))
    .filter(segment => segment.length);
  const all = segments.flat();
  const times = all.map(item => item.time);
  const start = Number.isFinite(rawStart) ? rawStart : times.length ? Math.min(...times) : 0;
  let end = Number.isFinite(rawEnd) ? rawEnd : times.length ? Math.max(...times) : start + 1;
  if (end <= start) end = start + 60000;
  const [activeIndex, setActive] = useState<number | null>(null);
  const values = all.map(item => item.value);
  const axis = valueAxis(values.length ? [Math.min(...values), Math.max(...values)] : null, height, false);
  const margin = axis.margin;
  const plotWidth = width - margin.left - margin.right;
  const plotHeight = axis.plotHeight;
  const x = scale([start, end], [margin.left, margin.left + plotWidth]);
  const y = scale(axis.domain, [margin.top + plotHeight, margin.top]);
  const xTicks = linearTimeTicks(start, end, zone, margin, plotWidth);
  const yTicks = axis.ticks.map((tick, index) => ({ y: y(tick), label: axis.labels[index] }));
  const active = activeIndex === null ? null : all[activeIndex] ?? null;
  const keys = (event: KeyboardEvent<HTMLDivElement>) => {
    if (!all.length) return;
    if (event.key === 'ArrowRight') setActive(value => Math.min(all.length - 1, (value ?? -1) + 1));
    else if (event.key === 'ArrowLeft') setActive(value => Math.max(0, (value ?? all.length) - 1));
    else return;
    event.preventDefault();
  };
  const nearest = (clientX: number, rect: DOMRect) => {
    const time = start + (clientX - rect.left - margin.left) / plotWidth * (end - start);
    let best = 0;
    all.forEach((item, index) => { if (Math.abs(item.time - time) < Math.abs(all[best].time - time)) best = index; });
    setActive(best);
  };
  return <figure className="chart" aria-label={label} data-chart>
    <div className="chart-readout" aria-live="polite">{active ? (readout ? readout(active) : `${clockIn(active.time, zone)} · ${active.value} ${unit}`)
      : <span className="muted">Hover, or focus the chart and use the arrow keys.</span>}</div>
    <div ref={box} className="chart-box" tabIndex={0} role="application" aria-label={`${label}. ${all.length} samples; use the arrow keys.`}
      onKeyDown={keys} onBlur={() => setActive(null)} onMouseLeave={() => setActive(null)}
      onMouseMove={event => all.length && nearest(event.clientX, event.currentTarget.getBoundingClientRect())}>
      <svg width={width} height={height} aria-hidden>
        <Axes width={width} height={height} margin={margin} xTicks={xTicks} yTicks={yTicks} unit={unit}/>
        {segments.map((segment, index) => segment.length === 1
          ? <circle key={index} cx={x(segment[0].time)} cy={y(segment[0].value)} r={2.5} fill={color}/>
          : <path key={index} d={segment.map((point, i) => `${i ? 'L' : 'M'}${x(point.time).toFixed(1)},${y(point.value).toFixed(1)}`).join('')}
              fill="none" stroke={color} strokeWidth={1.8}/>)}
        {active && <circle cx={x(active.time)} cy={y(active.value)} r={4.5} fill={color} stroke="white" strokeWidth={1.5}/>}
      </svg>
    </div>
  </figure>;
}

/** One lab value: day (UTC midnight ms), value in the display unit, qualifier, colour. */
export type LabPoint = { time: number; value: number; qualifier: string; color: string; key: string };
export type GoalLine = { value: number; label: string };

/** Clinical values over years with classification bands behind them (docs/reference/web-app.md
 * §8): exact values are filled markers joined by a line, "<"/">" limits hollow markers at the
 * bound (not joined), goal lines dashed. The value axis covers the data and the thresholds
 * near it, so the band a value falls in is always visible. */
export function LabChart(props: { points: LabPoint[]; bands: HorizontalBand[]; goals?: GoalLine[]; unit: string; label: string;
  readout: (point: LabPoint) => ReactNode; height?: number }) {
  return <ErrorBoundary label={props.label} resetKey={props.points}><LabChartView {...props}/></ErrorBoundary>;
}

function LabChartView({ points: raw, bands, goals = [], unit, label, readout, height = 240 }: {
  points: LabPoint[]; bands: HorizontalBand[]; goals?: GoalLine[]; unit: string; label: string;
  readout: (point: LabPoint) => ReactNode; height?: number;
}) {
  const [box, width] = useWidth<HTMLDivElement>();
  const [activeIndex, setActive] = useState<number | null>(null);
  const points = raw.filter(p => Number.isFinite(p.time) && Number.isFinite(p.value)).sort((a, b) => a.time - b.time);
  const values = points.map(p => p.value);
  const lo = values.length ? Math.min(...values) : 0, hi = values.length ? Math.max(...values) : 1;
  // The axis spans the data and the band boundaries just below and above it (so the band a
  // value lies in, and the distance to the next one, are visible), plus any goal lines shown.
  const edges = [...new Set(bands.flatMap(b => [b.from, b.to]))].filter(v => Math.abs(v) < 1e8).sort((a, b) => a - b);
  const below = edges.filter(v => v <= lo).at(-1);
  const above = edges.find(v => v >= hi);
  const extent: [number, number] = [Math.min(lo, below ?? lo, ...goals.map(g => g.value)), Math.max(hi, above ?? hi, ...goals.map(g => g.value))];
  const pad = (extent[1] - extent[0] || Math.abs(hi) || 1) * 0.08;
  const axis = valueAxis([extent[0] - pad, extent[1] + pad], height, false);
  const margin = axis.margin;
  const plotWidth = width - margin.left - margin.right;
  const plotHeight = axis.plotHeight;
  const day = 86400000;
  const start = points.length ? points[0].time - 20 * day : 0;
  const end = points.length ? points[points.length - 1].time + 20 * day : day;
  const x = scale([start, end], [margin.left, margin.left + plotWidth]);
  const y = scale(axis.domain, [margin.top + plotHeight, margin.top]);
  const [y0, y1] = axis.domain;
  const clampY = (v: number) => Math.max(margin.top, Math.min(margin.top + plotHeight, y(v)));
  const xTicks = linearTimeTicks(start, end, 'UTC', margin, plotWidth);
  const yTicks = axis.ticks.map((tick, index) => ({ y: y(tick), label: axis.labels[index] }));
  const exact = points.filter(p => p.qualifier === '=');
  const active = activeIndex === null ? null : points[activeIndex] ?? null;
  const keys = (event: KeyboardEvent<HTMLDivElement>) => {
    if (!points.length) return;
    if (event.key === 'ArrowRight') setActive(v => Math.min(points.length - 1, (v ?? -1) + 1));
    else if (event.key === 'ArrowLeft') setActive(v => Math.max(0, (v ?? points.length) - 1));
    else return;
    event.preventDefault();
  };
  const nearest = (clientX: number, rect: DOMRect) => {
    const time = start + (clientX - rect.left - margin.left) / plotWidth * (end - start);
    let best = 0;
    points.forEach((p, i) => { if (Math.abs(p.time - time) < Math.abs(points[best].time - time)) best = i; });
    setActive(best);
  };
  return <figure className="chart" aria-label={label} data-chart>
    <div className="chart-readout" aria-live="polite">{active ? readout(active)
      : <span className="muted">Hover, or focus the chart and use the arrow keys.</span>}</div>
    <div ref={box} className="chart-box" tabIndex={0} role="application" aria-label={`${label}. ${points.length} values; use the arrow keys.`}
      onKeyDown={keys} onBlur={() => setActive(null)} onMouseLeave={() => setActive(null)}
      onMouseMove={event => points.length && nearest(event.clientX, event.currentTarget.getBoundingClientRect())}>
      <svg width={width} height={height} aria-hidden>
        {bands.map(item => {
          const top = clampY(Math.min(item.to, y1)), bottom = clampY(Math.max(item.from, y0));
          return bottom > top ? <rect key={item.label + item.from} x={margin.left} y={top} width={plotWidth} height={bottom - top} fill={item.color}/> : null;
        })}
        <Axes width={width} height={height} margin={margin} xTicks={xTicks} yTicks={yTicks} unit={unit}/>
        {goals.filter(g => g.value >= y0 && g.value <= y1).map(goal => <g key={goal.label}>
          <line x1={margin.left} x2={width - margin.right} y1={y(goal.value)} y2={y(goal.value)} className="goal-line"/>
          <text x={width - margin.right - 4} y={y(goal.value) - 3} textAnchor="end" className="goal-label">{goal.label}</text></g>)}
        {exact.length > 1 && <path d={exact.map((p, i) => `${i ? 'L' : 'M'}${x(p.time).toFixed(1)},${y(p.value).toFixed(1)}`).join('')}
          fill="none" stroke="var(--muted)" strokeWidth={1.2} strokeDasharray="3 3"/>}
        {points.map((p, i) => p.qualifier === '='
          ? <circle key={p.key} cx={x(p.time)} cy={y(p.value)} r={activeIndex === i ? 6 : 4.5} fill={p.color} stroke="white" strokeWidth={1.5}/>
          : <circle key={p.key} cx={x(p.time)} cy={y(p.value)} r={activeIndex === i ? 6 : 4.5} fill="white" stroke={p.color} strokeWidth={2}/>)}
      </svg>
    </div>
  </figure>;
}
