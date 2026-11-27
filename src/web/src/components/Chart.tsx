// SVG charts. `SlotChart` draws bucketed series (bars, point lines, min–max ranges, dots,
// blood-pressure bars) over calendar slots; `SampleChart` draws time-stamped samples. Both are
// keyboard accessible: the chart is one focusable element, arrow keys move between
// slots/samples, Enter selects, and the active value is read out in a live region above the
// plot. Each chart sits in its own error boundary, so one failing chart shows an inline error
// instead of blanking the app. Drawing rules: docs/spec/web-app.md §9.

import { useEffect, useRef, useState, type ComponentProps, type KeyboardEvent, type ReactNode } from 'react';
import { bpBar, niceTicks, pointLinks, safeTimeLabel, scale } from '../lib/plot.ts';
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

function useWidth<T extends HTMLElement>(fallback = 640) {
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

const MARGIN = { left: 46, right: 12, top: 10, bottom: 26 };

function domainOf(series: SlotSeries[], extra: number[], zero: boolean): [number, number] {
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
  values.length = 0;
  values.push(...finite);
  if (!values.length) return [0, 1];
  let min = Math.min(...values), max = Math.max(...values);
  if (zero) min = Math.min(0, min);
  if (min === max) { min -= Math.abs(min) * 0.05 || 1; max += Math.abs(max) * 0.05 || 1; }
  else if (!zero) { const pad = (max - min) * 0.08; min -= pad; max += pad; }
  return [min, max];
}

type SlotChartProps = ComponentProps<typeof SlotChartView>;

export function SlotChart(props: SlotChartProps) {
  return <ErrorBoundary label={props.label} resetKey={props.series}><SlotChartView {...props}/></ErrorBoundary>;
}

function SlotChartView({ slots, series, label, readout, onSelect, selected, height = 220, zero = true, bands = [],
                            goal, yFormat = value => String(value), domain, legend = true }: {
  slots: { key: string; label: string }[];
  series: SlotSeries[];
  label: string;
  readout: (index: number) => ReactNode;
  onSelect?: (index: number) => void;
  selected?: number | null;
  height?: number;
  zero?: boolean;
  bands?: HorizontalBand[];
  goal?: { value: number; label: string } | null;
  yFormat?: (value: number) => string;
  domain?: [number, number];
  legend?: boolean;
}) {
  const [box, width] = useWidth<HTMLDivElement>();
  const [active, setActive] = useState<number | null>(null);
  const count = Math.max(1, slots.length);
  const [y0, y1] = domain ?? domainOf(series, goal ? [goal.value] : [], zero);
  const ticks = niceTicks(y0, y1, 4).filter(tick => tick >= y0 - 1e-9 && tick <= y1 + 1e-9);
  const plotWidth = width - MARGIN.left - MARGIN.right;
  const plotHeight = height - MARGIN.top - MARGIN.bottom;
  const band = plotWidth / count;
  const x = (index: number) => MARGIN.left + band * index + band / 2;
  const y = scale([y0, y1], [MARGIN.top + plotHeight, MARGIN.top]);
  const clampY = (value: number) => Math.max(MARGIN.top, Math.min(MARGIN.top + plotHeight, y(value)));
  const labelEvery = Math.max(1, Math.ceil(count / Math.max(2, Math.floor(plotWidth / 56))));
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

  return <figure className="chart" aria-label={label}>
    <div className="chart-readout" aria-live="polite">{shown !== null && shown < slots.length ? readout(shown)
      : <span className="muted">{onSelect ? 'Hover, or focus the chart and use the arrow keys; Enter or click opens a bucket.' : 'Hover, or focus the chart and use the arrow keys.'}</span>}</div>
    <div ref={box} className="chart-box" tabIndex={0} role="application" aria-label={`${label}. Use the left and right arrow keys to move between ${slots.length} periods.`}
      onKeyDown={keys} onBlur={() => setActive(null)} onMouseLeave={() => setActive(null)}>
      <svg width={width} height={height} role="img" aria-hidden>
        {bands.map(item => {
          const top = clampY(Math.min(item.to, y1)), bottom = clampY(Math.max(item.from, y0));
          return bottom > top ? <rect key={item.label + item.from} x={MARGIN.left} y={top} width={plotWidth} height={bottom - top} fill={item.color}/> : null;
        })}
        {ticks.map(tick => <g key={tick}>
          <line x1={MARGIN.left} x2={width - MARGIN.right} y1={y(tick)} y2={y(tick)} className="grid"/>
          <text x={MARGIN.left - 6} y={y(tick) + 4} className="axis-label" textAnchor="end">{yFormat(tick)}</text>
        </g>)}
        {goal && goal.value >= y0 && goal.value <= y1 && <g>
          <line x1={MARGIN.left} x2={width - MARGIN.right} y1={y(goal.value)} y2={y(goal.value)} className="goal-line"/>
          <text x={width - MARGIN.right - 2} y={y(goal.value) - 4} className="axis-label goal-label" textAnchor="end">{goal.label}</text>
        </g>}
        {shown !== null && <rect x={MARGIN.left + band * shown} y={MARGIN.top} width={band} height={plotHeight} className="slot-active"/>}
        {chosen !== null && chosen !== shown && <rect x={MARGIN.left + band * chosen} y={MARGIN.top} width={band} height={plotHeight} className="slot-selected"/>}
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
        {slots.map((slot, index) => index % labelEvery === 0
          ? <text key={slot.key} x={x(index)} y={height - 8} className="axis-label" textAnchor="middle">{slot.label}</text> : null)}
        <line x1={MARGIN.left} x2={width - MARGIN.right} y1={MARGIN.top + plotHeight} y2={MARGIN.top + plotHeight} className="axis"/>
        {slots.map((slot, index) => <rect key={slot.key} x={MARGIN.left + band * index} y={MARGIN.top} width={band} height={plotHeight}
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
  segments: Sample[][]; start: number; end: number; label: string; tickLabel: (time: number) => string;
  readout?: (sample: Sample) => ReactNode; height?: number; color?: string; unit: string;
};

/** Samples over a time span; lines break at gaps longer than `maxGap` ms. Samples with an
 * invalid time or value are not drawn, and tick labels are never asked for an invalid time. */
export function SampleChart(props: SampleChartProps) {
  return <ErrorBoundary label={props.label} resetKey={props.segments}><SampleChartView {...props}/></ErrorBoundary>;
}

function SampleChartView({ segments: rawSegments, start: rawStart, end: rawEnd, label, tickLabel: rawTickLabel, readout, height = 220, color = 'var(--pine-light)', unit }: SampleChartProps) {
  const [box, width] = useWidth<HTMLDivElement>();
  const segments = rawSegments.map(segment => segment.filter(item => Number.isFinite(item.time) && Number.isFinite(item.value)))
    .filter(segment => segment.length);
  const all = segments.flat();
  const tickLabel = (time: number) => safeTimeLabel(time, rawTickLabel);
  const times = all.map(item => item.time);
  const start = Number.isFinite(rawStart) ? rawStart : times.length ? Math.min(...times) : 0;
  let end = Number.isFinite(rawEnd) ? rawEnd : times.length ? Math.max(...times) : start + 1;
  if (end <= start) end = start + 60000;
  const [activeIndex, setActive] = useState<number | null>(null);
  const values = all.map(item => item.value);
  const [y0, y1] = values.length ? domainOf([{ id: 'v', label: '', kind: 'line', color, values }], [], false) : [0, 1];
  const ticks = niceTicks(y0, y1, 4).filter(tick => tick >= y0 && tick <= y1);
  const plotWidth = width - MARGIN.left - MARGIN.right;
  const plotHeight = height - MARGIN.top - MARGIN.bottom;
  const x = scale([start, end], [MARGIN.left, MARGIN.left + plotWidth]);
  const y = scale([y0, y1], [MARGIN.top + plotHeight, MARGIN.top]);
  const timeTicks = Array.from({ length: 5 }, (_, index) => start + (end - start) * index / 4);
  const active = activeIndex === null ? null : all[activeIndex] ?? null;
  const keys = (event: KeyboardEvent<HTMLDivElement>) => {
    if (!all.length) return;
    if (event.key === 'ArrowRight') setActive(value => Math.min(all.length - 1, (value ?? -1) + 1));
    else if (event.key === 'ArrowLeft') setActive(value => Math.max(0, (value ?? all.length) - 1));
    else return;
    event.preventDefault();
  };
  const nearest = (clientX: number, rect: DOMRect) => {
    const time = start + (clientX - rect.left - MARGIN.left) / plotWidth * (end - start);
    let best = 0;
    all.forEach((item, index) => { if (Math.abs(item.time - time) < Math.abs(all[best].time - time)) best = index; });
    setActive(best);
  };
  return <figure className="chart" aria-label={label}>
    <div className="chart-readout" aria-live="polite">{active ? (readout ? readout(active) : `${tickLabel(active.time)} · ${active.value} ${unit}`)
      : <span className="muted">Hover, or focus the chart and use the arrow keys.</span>}</div>
    <div ref={box} className="chart-box" tabIndex={0} role="application" aria-label={`${label}. ${all.length} samples; use the arrow keys.`}
      onKeyDown={keys} onBlur={() => setActive(null)} onMouseLeave={() => setActive(null)}
      onMouseMove={event => all.length && nearest(event.clientX, event.currentTarget.getBoundingClientRect())}>
      <svg width={width} height={height} aria-hidden>
        {ticks.map(tick => <g key={tick}>
          <line x1={MARGIN.left} x2={width - MARGIN.right} y1={y(tick)} y2={y(tick)} className="grid"/>
          <text x={MARGIN.left - 6} y={y(tick) + 4} className="axis-label" textAnchor="end">{tick}</text>
        </g>)}
        {segments.map((segment, index) => segment.length === 1
          ? <circle key={index} cx={x(segment[0].time)} cy={y(segment[0].value)} r={2.5} fill={color}/>
          : <path key={index} d={segment.map((point, i) => `${i ? 'L' : 'M'}${x(point.time).toFixed(1)},${y(point.value).toFixed(1)}`).join('')}
              fill="none" stroke={color} strokeWidth={1.8}/>)}
        {active && <circle cx={x(active.time)} cy={y(active.value)} r={4.5} fill={color} stroke="white" strokeWidth={1.5}/>}
        {timeTicks.map((time, index) => <text key={index} x={x(time)} y={height - 8} className="axis-label"
          textAnchor={index === 0 ? 'start' : index === 4 ? 'end' : 'middle'}>{tickLabel(time)}</text>)}
        <line x1={MARGIN.left} x2={width - MARGIN.right} y1={MARGIN.top + plotHeight} y2={MARGIN.top + plotHeight} className="axis"/>
      </svg>
    </div>
  </figure>;
}
