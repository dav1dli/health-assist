// Numeric helpers for the SVG charts (pure; tested in tests/plot.test.mjs). Chart geometry
// is the only place where API decimals become floats. Axis ticks: lib/ticks.ts.

/** Linear map from a domain to a range. */
export function scale(domain: [number, number], range: [number, number]) {
  const [d0, d1] = domain, [r0, r1] = range;
  const span = d1 - d0 || 1;
  return (value: number) => r0 + (value - d0) / span * (r1 - r0);
}

/** Numbers from decimal strings (null stays null). */
export function toNumber(value: string | number | null | undefined): number | null {
  if (value === null || value === undefined || value === '') return null;
  const number = typeof value === 'number' ? value : Number(value);
  return Number.isFinite(number) ? number : null;
}

/** Split time-ordered samples into runs without gaps longer than `maxGap` ms. */
export function sampleSegments<T extends { time: number }>(points: T[], maxGap: number): T[][] {
  const segments: T[][] = [];
  for (const point of points) {
    const segment = segments[segments.length - 1];
    const previous = segment?.[segment.length - 1];
    if (!previous || point.time - previous.time <= 0 || point.time - previous.time > maxGap) segments.push([point]);
    else segment.push(point);
  }
  return segments;
}

export type Band = { category: string; lower: number; lower_inclusive: boolean; upper: number | null; upper_inclusive: boolean };

/** The band a value falls into (bounds as the backend's reference table states them). */
export function bandFor(value: number, bands: Band[]): Band | null {
  return bands.find(band => {
    const aboveLower = band.lower_inclusive ? value >= band.lower : value > band.lower;
    const belowUpper = band.upper === null || (band.upper_inclusive ? value <= band.upper : value < band.upper);
    return aboveLower && belowUpper;
  }) ?? null;
}

/** Running totals of slot values, or null when any slot is missing (a cumulative line
 * over a gap would be misleading). */
export function cumulative(values: (number | null)[]): number[] | null {
  if (!values.length || values.some(value => value === null)) return null;
  let total = 0;
  return values.map(value => (total += value!));
}

/** Weighted mean of a field over buckets, weighted by another field. */
export function weightedMean<T>(items: T[], value: (item: T) => number | null, weight: (item: T) => number) {
  let total = 0, weights = 0;
  for (const item of items) {
    const number = value(item);
    const w = weight(item);
    if (number === null || !w) continue;
    total += number * w;
    weights += w;
  }
  return weights ? total / weights : null;
}

// ---- Point series (docs/reference/web-app.md §8) ------------------------------------------------------

/** How the measured slots of a point series are joined: `solid` runs of slot indices drawn as
 * one line, `dashed` single connections across a gap longer than the expected interval, and a
 * `marker` for every measured slot (an isolated value has a marker and no line). Empty slots
 * are never drawn and never become zero. */
export type PointLinks = { solid: number[][]; dashed: [number, number][]; markers: number[] };

export function pointLinks(values: (number | null | undefined)[], maxStep = 1): PointLinks {
  const markers = values.flatMap((value, index) => typeof value === 'number' && Number.isFinite(value) ? [index] : []);
  const solid: number[][] = [], dashed: [number, number][] = [];
  let run: number[] = [];
  for (const index of markers) {
    const previous = run[run.length - 1];
    if (previous === undefined) { run = [index]; continue; }
    if (index - previous <= maxStep) { run.push(index); continue; }
    if (run.length > 1) solid.push(run);
    dashed.push([previous, index]);
    run = [index];
  }
  if (run.length > 1) solid.push(run);
  return { solid, dashed, markers };
}

/** Largest slot distance drawn as a solid connection: two measured slots further apart than
 * the expected interval (7 days for daily series) are joined by a dashed line. Week and month
 * slots are at least as long as the interval, so any empty slot between them dashes the line. */
export function pointMaxStep(resolution: string, expectedDays = 7): number {
  const slotDays = resolution === 'day' ? 1 : resolution === 'week' ? 7 : resolution === 'month' ? 28 : resolution === 'hour' ? 1 / 24 : 1;
  return Math.max(1, Math.floor(expectedDays / slotDays));
}

// ---- Blood pressure bars (docs/reference/web-app.md §8) -----------------------------------------------

export type BpBarInput = { systolic: number; diastolic: number; systolicMax?: number | null; diastolicMin?: number | null; count?: number };
export type BpBarGeometry = {
  /** Pixel y of the systolic (top) and diastolic (bottom) ends of the reading's bar. */
  top: number; bottom: number;
  /** The bucket's full range (lowest diastolic to highest systolic) as a thin whisker, or null
   * when the bucket holds one reading or the range adds nothing beyond the bar. */
  whisker: { top: number; bottom: number } | null;
  barWidth: number; markerRadius: number;
};

/** Geometry of one blood-pressure bar: one vertical bar from diastolic to systolic for the
 * bucket's representative reading, both ends marked, and a whisker for the bucket's range.
 * `y` maps mmHg to pixels (larger values upwards); `band` is the slot width in pixels. */
export function bpBar(input: BpBarInput, y: (value: number) => number, band: number): BpBarGeometry | null {
  const { systolic, diastolic } = input;
  if (!Number.isFinite(systolic) || !Number.isFinite(diastolic)) return null;
  const high = Math.max(systolic, diastolic), low = Math.min(systolic, diastolic);
  const top = y(high), bottom = y(low);
  const rangeHigh = Math.max(high, Number.isFinite(input.systolicMax) ? input.systolicMax! : high);
  const rangeLow = Math.min(low, Number.isFinite(input.diastolicMin) ? input.diastolicMin! : low);
  const whisker = (input.count ?? 1) > 1 && (rangeHigh > high || rangeLow < low) ? { top: y(rangeHigh), bottom: y(rangeLow) } : null;
  const barWidth = Math.max(2, Math.min(12, band * 0.45));
  return { top, bottom, whisker, barWidth, markerRadius: Math.max(2, Math.min(4.5, barWidth / 2 + 1)) };
}

/** ISO text of an epoch-ms instant, or null when it is not a valid time. */
export function isoTime(time: number): string | null {
  const date = new Date(time);
  return Number.isNaN(date.valueOf()) ? null : date.toISOString();
}
