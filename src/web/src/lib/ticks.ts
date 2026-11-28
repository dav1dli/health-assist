// Axis ticks for every chart (docs/reference/web-app.md §8.1): one implementation, pure and
// tested in tests/ticks.test.mjs. Value axes use "nice" steps (1, 2, 2.5, 5 × 10ⁿ); time axes
// use a fixed ladder (15 min … 5 years) aligned to calendar boundaries in the displayed zone;
// clock-time value axes (sleep timing) use hour steps across midnight. Density: about one
// x label per 80 px and one y label per 40 px, never fewer than two labelled ticks.

export const X_SPACING = 80;
export const Y_SPACING = 40;

/** Most ticks that fit `pixels` with labels at least `spacing` apart (never fewer than 2). */
export function maxTicks(pixels: number, spacing: number): number {
  return Math.max(2, Math.floor((Number.isFinite(pixels) ? Math.max(0, pixels) : 0) / spacing) + 1);
}

// ---- Value axes -------------------------------------------------------------------------------

export type ValueTicks = { ticks: number[]; domain: [number, number]; step: number };
const NICE = [1, 2, 2.5, 5];

/** Decimals needed to print every multiple of `step` exactly. */
export function stepDecimals(step: number): number {
  for (let decimals = 0; decimals < 10; decimals++) {
    if (Math.abs(Math.round(step * 10 ** decimals) - step * 10 ** decimals) < 1e-6) return decimals;
  }
  return 10;
}

/** Ticks of a value axis over [min, max] drawn on `pixels` (the plot height). The domain is
 * padded out to the next multiple of the step; with `zero` (bars) it always includes 0. */
export function valueTicks(min: number, max: number, pixels: number, opts: { zero?: boolean } = {}): ValueTicks {
  let low = Number.isFinite(min) ? min : 0, high = Number.isFinite(max) ? max : low;
  if (low > high) [low, high] = [high, low];
  if (opts.zero) { low = Math.min(0, low); high = Math.max(0, high); }
  if (low === high) {
    const pad = Math.abs(low) * 0.05 || 1;
    if (opts.zero && low === 0) high = 1;
    else if (opts.zero && low > 0) high += pad;
    else if (opts.zero) low -= pad;
    else { low -= pad; high += pad; }
  }
  const limit = maxTicks(pixels, Y_SPACING);
  const span = high - low;
  let exponent = Math.floor(Math.log10(span / limit)) - 1;
  for (let guard = 0; guard < 40; guard++, exponent++) {
    for (const factor of NICE) {
      const step = factor * 10 ** exponent;
      const first = Math.floor(low / step + 1e-9), last = Math.ceil(high / step - 1e-9);
      if (last - first + 1 > limit) continue;
      const decimals = stepDecimals(step);
      const ticks: number[] = [];
      for (let index = first; index <= last; index++) ticks.push(Number((index * step).toFixed(decimals)));
      if (ticks.length < 2) ticks.push(Number(((last + 1) * step).toFixed(decimals)));
      return { ticks, domain: [ticks[0], ticks[ticks.length - 1]], step };
    }
  }
  return { ticks: [low, high], domain: [low, high], step: span };
}

/** A value tick printed with at most the decimals of its step, trailing zeros dropped
 * ("115", "7.5", "5", "10,000"). */
export function formatValueTick(value: number, step: number): string {
  const decimals = stepDecimals(step);
  return new Intl.NumberFormat('en-GB', { maximumFractionDigits: decimals }).format(value === 0 ? 0 : value);
}

// ---- Time zones ---------------------------------------------------------------------------------

/** The displayed zone: minutes east of UTC (a fixed offset, no DST) or an IANA zone name. */
export type TickZone = number | string;

const formatters = new Map<string, Intl.DateTimeFormat>();

/** The browser's IANA time zone (UTC when it cannot be read). */
export function browserZone(): string {
  try { return Intl.DateTimeFormat().resolvedOptions().timeZone || 'UTC'; } catch { return 'UTC'; }
}

/** Minutes east of UTC of `zone` at the instant `time`. Unknown zones count as UTC. */
export function zoneOffset(zone: TickZone | undefined, time: number): number {
  if (typeof zone === 'number') return Number.isFinite(zone) ? zone : 0;
  if (!zone || zone === 'UTC') return 0;
  let format = formatters.get(zone);
  if (!format) {
    try {
      format = new Intl.DateTimeFormat('en-US', { timeZone: zone, hourCycle: 'h23', year: 'numeric', month: 'numeric', day: 'numeric',
        hour: 'numeric', minute: 'numeric', second: 'numeric' });
    } catch { return 0; }
    formatters.set(zone, format);
  }
  const parts: Record<string, number> = {};
  for (const part of format.formatToParts(time)) parts[part.type] = Number(part.value);
  const local = Date.UTC(parts.year, parts.month - 1, parts.day, parts.hour % 24, parts.minute, parts.second);
  return Math.round((local - Math.floor(time / 1000) * 1000) / 60000);
}

/** "Local epoch": the zone's wall-clock time encoded as if it were UTC. */
function toLocal(time: number, zone: TickZone | undefined) { return time + zoneOffset(zone, time) * 60000; }
function fromLocal(local: number, zone: TickZone | undefined) {
  const guess = local - zoneOffset(zone, local) * 60000;
  return local - zoneOffset(zone, guess) * 60000;
}

// ---- Time axes ----------------------------------------------------------------------------------

export type TimeUnit = 'minute' | 'hour' | 'day' | 'week' | 'month' | 'year';
export type TimeStep = { unit: TimeUnit; count: number; label: string; approx: number };

const MINUTE = 60000, HOUR = 3600000, DAY = 86400000;
const step = (unit: TimeUnit, count: number, label: string, approx: number): TimeStep => ({ unit, count, label, approx });

/** The fixed ladder (web-app.md §8.1), smallest first; 10, 20 and 50 years only for longer spans. */
export const TIME_STEPS: TimeStep[] = [
  step('minute', 15, '15 min', 15 * MINUTE), step('minute', 30, '30 min', 30 * MINUTE),
  step('hour', 1, '1 h', HOUR), step('hour', 2, '2 h', 2 * HOUR), step('hour', 3, '3 h', 3 * HOUR),
  step('hour', 6, '6 h', 6 * HOUR), step('hour', 12, '12 h', 12 * HOUR),
  step('day', 1, '1 day', DAY), step('day', 2, '2 days', 2 * DAY),
  step('week', 1, '1 week', 7 * DAY), step('week', 2, '2 weeks', 14 * DAY),
  step('month', 1, '1 month', 30 * DAY), step('month', 3, '3 months', 91 * DAY), step('month', 6, '6 months', 182 * DAY),
  step('year', 1, '1 year', 365 * DAY), step('year', 2, '2 years', 730 * DAY), step('year', 5, '5 years', 1826 * DAY),
  step('year', 10, '10 years', 3652 * DAY), step('year', 20, '20 years', 7305 * DAY), step('year', 50, '50 years', 18262 * DAY),
];

/** Local-epoch tick times of one ladder step inside [localStart, localEnd) (at most `limit` + 1). */
function localTicks(localStart: number, localEnd: number, item: TimeStep, limit: number): number[] {
  const result: number[] = [];
  const push = (value: number) => { if (value >= localStart && value < localEnd) result.push(value); return result.length <= limit; };
  if (item.unit === 'minute' || item.unit === 'hour') {
    const size = item.count * (item.unit === 'minute' ? MINUTE : HOUR);
    for (let value = Math.ceil(localStart / size) * size; value < localEnd; value += size) if (!push(value)) break;
  } else if (item.unit === 'day') {
    for (let value = Math.ceil(localStart / DAY) * DAY; value < localEnd; value += DAY) {
      const date = new Date(value).getUTCDate();
      if (item.count === 2 && (date % 2 === 0 || date === 31)) continue;  // 1, 3, …, 29 of each month
      if (!push(value)) break;
    }
  } else if (item.unit === 'week') {
    const monday = 4 * DAY;  // 1970-01-05 was a Monday
    for (let value = Math.ceil((localStart - monday) / (7 * DAY)) * 7 * DAY + monday; value < localEnd; value += 7 * DAY) {
      if (item.count === 2 && Math.round((value - monday) / (7 * DAY)) % 2 !== 0) continue;
      if (!push(value)) break;
    }
  } else {
    const first = new Date(localStart);
    let year = first.getUTCFullYear(), month = item.unit === 'month' ? first.getUTCMonth() : 0;
    for (let guard = 0; guard < 10000; guard++) {
      const value = Date.UTC(year, month, 1);
      if (value >= localEnd) break;
      const aligned = item.unit === 'month' ? month % item.count === 0 : year % item.count === 0;
      if (aligned && !push(value)) break;
      if (item.unit === 'month') { month++; if (month === 12) { month = 0; year++; } } else year++;
    }
  }
  return result;
}

export type TimeTicks = { step: TimeStep; times: number[] };

/** Ticks of a time axis over [start, end) (epoch ms, end excluded as for periods) drawn on `pixels`: the smallest ladder step
 * whose ticks fit the density, on calendar boundaries of `zone` (whole hours, midnight, Monday,
 * the 1st, 1 January). If that step leaves fewer than two ticks, the largest step with two.
 * `minStep` (ms) skips steps finer than the chart's buckets (a day-bar chart never gets 12 h);
 * `includeEnd` also allows a tick at `end` (sample charts, whose end is the last instant drawn). */
export function timeTicks(start: number, end: number, pixels: number, zone?: TickZone, opts: { minStep?: number; includeEnd?: boolean } = {}): TimeTicks {
  if (!Number.isFinite(start) || !Number.isFinite(end) || end <= start) return { step: TIME_STEPS[0], times: [] };
  const limit = maxTicks(pixels, X_SPACING);
  const localStart = toLocal(start, zone), localEnd = toLocal(end, zone) + (opts.includeEnd ? 1 : 0);
  const span = localEnd - localStart;
  let fallback: TimeTicks | null = null;
  for (const item of TIME_STEPS) {
    if (item.approx < (opts.minStep ?? 0) * 0.9) continue;  // finer than the slots of the chart
    if (span / item.approx > limit * 2 + 2) continue;  // clearly too dense; skip generating it
    const local = localTicks(localStart, localEnd, item, limit);
    const ticks = { step: item, times: local.map(value => fromLocal(value, zone)) };
    if (local.length >= 2) fallback = ticks;
    if (local.length <= limit) return local.length >= 2 || !fallback ? ticks : fallback;
  }
  return fallback ?? { step: TIME_STEPS[TIME_STEPS.length - 1], times: [] };
}

export type TimeLabel = { main: string; sub: string | null };
const MONTHS = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];

/** Label of a time tick for its step: `09:00` (minutes, hours), `14 Nov` (days, weeks), `Nov`
 * (months), `2026` (years). `sub` carries the larger unit (day, year) on the first tick
 * (`previous` null) and whenever it changes from the previous tick; it is drawn below. */
export function formatTimeTick(time: number, item: TimeStep, zone?: TickZone, previous: number | null = null): TimeLabel {
  const date = new Date(toLocal(time, zone));
  const before = previous === null ? null : new Date(toLocal(previous, zone));
  const dayLabel = (value: Date) => `${value.getUTCDate()} ${MONTHS[value.getUTCMonth()]}`;
  const year = String(date.getUTCFullYear());
  const yearChanged = !before || before.getUTCFullYear() !== date.getUTCFullYear();
  if (item.unit === 'minute' || item.unit === 'hour') {
    const main = `${String(date.getUTCHours()).padStart(2, '0')}:${String(date.getUTCMinutes()).padStart(2, '0')}`;
    const dayChanged = !before || before.toISOString().slice(0, 10) !== date.toISOString().slice(0, 10);
    return { main, sub: dayChanged ? dayLabel(date) : null };
  }
  if (item.unit === 'day' || item.unit === 'week') return { main: dayLabel(date), sub: yearChanged ? year : null };
  if (item.unit === 'month') return { main: MONTHS[date.getUTCMonth()], sub: yearChanged ? year : null };
  return { main: year, sub: null };
}

/** Labels of a tick list (each compared with the tick before it). */
export function timeLabels(ticks: TimeTicks, zone?: TickZone): TimeLabel[] {
  return ticks.times.map((time, index) => formatTimeTick(time, ticks.step, zone, index ? ticks.times[index - 1] : null));
}

/** "HH:MM" of an instant in the zone (readouts of sample charts). */
export function clockIn(time: number, zone?: TickZone): string {
  if (!Number.isFinite(time) || Number.isNaN(new Date(time).valueOf())) return '';
  return new Date(toLocal(time, zone)).toISOString().slice(11, 16);
}

// ---- Clock-time value axes ------------------------------------------------------------------------

export type ClockTicks = { ticks: { value: number; label: string }[]; domain: [number, number]; step: number };
const CLOCK_STEPS = [0.25, 0.5, 1, 2, 3, 6, 12];

/** "22:00" for local hours relative to a day's midnight (may be negative or ≥ 24). */
export function clockHour(hour: number): string {
  const minutes = ((Math.round(hour * 60) % 1440) + 1440) % 1440;
  return `${String(Math.floor(minutes / 60)).padStart(2, '0')}:${String(minutes % 60).padStart(2, '0')}`;
}

/** Hour ticks of a time-of-day value axis over [minHour, maxHour] (hours relative to one
 * midnight, so 22 → 30 crosses midnight); the domain is padded out to the step. */
export function clockTicks(minHour: number, maxHour: number, pixels: number): ClockTicks {
  let low = Math.min(minHour, maxHour), high = Math.max(minHour, maxHour);
  if (!Number.isFinite(low) || !Number.isFinite(high)) { low = 0; high = 24; }
  if (low === high) { low -= 1; high += 1; }
  const limit = maxTicks(pixels, Y_SPACING);
  for (const size of CLOCK_STEPS) {
    const first = Math.floor(low / size + 1e-9), last = Math.ceil(high / size - 1e-9);
    if (last - first + 1 > limit && size !== CLOCK_STEPS[CLOCK_STEPS.length - 1]) continue;
    const ticks = [];
    for (let index = first; index <= last; index++) ticks.push({ value: index * size, label: clockHour(index * size) });
    return { ticks, domain: [first * size, last * size], step: size };
  }
  throw new Error('unreachable');
}

// ---- Placing ticks on slot (bucket) axes ----------------------------------------------------------

/** x of each tick on an axis of equal-width slots `[start, end)`: when every tick is the start
 * of a slot, at that slot's centre (the label names the bar); otherwise interpolated inside the
 * slot that contains it. Ticks outside the slots are dropped (null). */
export function slotTickPositions(times: number[], slots: { start: number; end: number }[], left: number, band: number): (number | null)[] {
  const starts = new Map(slots.map((slot, index) => [slot.start, index]));
  const centred = times.length > 0 && times.every(time => starts.has(time));
  return times.map(time => {
    if (centred) return left + band * starts.get(time)! + band / 2;
    const index = slots.findIndex(slot => time >= slot.start && time < slot.end);
    if (index < 0) return null;
    const slot = slots[index];
    return left + band * (index + (time - slot.start) / Math.max(1, slot.end - slot.start));
  });
}

/** Keeps a centred label of about `chars` characters inside [0, width]. */
export function clampLabel(x: number, chars: number, width: number, charWidth = 5.8): number {
  const half = chars * charWidth / 2;
  return Math.max(half, Math.min(width - half, x));
}
