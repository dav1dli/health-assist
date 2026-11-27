// Sleep plot helpers (adapted from the legacy reviewer UI sleep-plot.ts to the
// /api/wellbeing sleep shapes: offsets are minutes east of UTC, segments are compact arrays).

export type SleepStage = 'deep' | 'light' | 'dream' | 'awake' | 'nap' | 'unknown';
export const SLEEP_STAGES: SleepStage[] = ['awake', 'dream', 'light', 'deep', 'nap', 'unknown'];
export const ASLEEP: SleepStage[] = ['deep', 'light', 'dream'];

export type SleepSession = {
  ordinal: number; start_at: string; end_at: string; utc_offset_minutes: number; offset_assumed: boolean;
  interval_count?: number; asleep_ms?: number;
};
/** `[interval ordinal, session ordinal, stage, start epoch ms, end epoch ms]` */
export type SleepSegment = [number, number, SleepStage, number, number];
export type SleepInterval = {
  ordinal: number; session_ordinal: number; stage: SleepStage; start: number; end: number; offset: number;
};
export type TimingSegment = { stage: 'asleep' | 'awake' | 'nap' | 'unknown'; start_at: string; end_at: string };
export type TimingSession = {
  day: string; ordinal: number; start_at: string; end_at: string; utc_offset_minutes: number;
  offset_assumed: boolean; segments: TimingSegment[];
};

export function graphIntervals(sessions: SleepSession[], segments: SleepSegment[]): SleepInterval[] {
  return segments.map(([ordinal, sessionOrdinal, stage, start, end]) => {
    const session = sessions.find(item => item.ordinal === sessionOrdinal);
    if (!session) throw new Error('Sleep segment has no recorded session');
    return { ordinal, session_ordinal: sessionOrdinal, stage, start, end, offset: session.utc_offset_minutes };
  });
}

export type NightView = {
  main: SleepSession;
  range: { start: number; end: number; offset: number };
  intervals: SleepInterval[];
  totals: Record<SleepStage | 'gap', number>;
  span: number;
  hasAsleepBounds: boolean;
};

/** The night to draw: the main session (most asleep time, then longer, then lower ordinal;
 * or the selected one) from its first to its last asleep stage; with `includeOthers` the
 * span widens to every other session of the day. Totals include the unobserved gap. */
export function nightView(sessions: SleepSession[], intervals: SleepInterval[], selected: number | null,
                          includeOthers: boolean): NightView | null {
  const asleep = (item: SleepInterval) => ASLEEP.includes(item.stage);
  const length = (item: { start: number; end: number }) => item.end - item.start;
  const sleepTime = (session: SleepSession) => intervals
    .filter(item => item.session_ordinal === session.ordinal && asleep(item)).reduce((sum, item) => sum + length(item), 0);
  const sessionLength = (session: SleepSession) => Date.parse(session.end_at) - Date.parse(session.start_at);
  const main = selected === null
    ? [...sessions].sort((a, b) => sleepTime(b) - sleepTime(a) || sessionLength(b) - sessionLength(a) || a.ordinal - b.ordinal)[0]
    : sessions.find(item => item.ordinal === selected);
  if (!main) return null;
  const mainAsleep = intervals.filter(item => item.session_ordinal === main.ordinal && asleep(item));
  let start = mainAsleep.length ? Math.min(...mainAsleep.map(item => item.start)) : Date.parse(main.start_at);
  let end = mainAsleep.length ? Math.max(...mainAsleep.map(item => item.end)) : Date.parse(main.end_at);
  if (includeOthers) {
    for (const session of sessions.filter(item => item.ordinal !== main.ordinal)) {
      start = Math.min(start, Date.parse(session.start_at));
      end = Math.max(end, Date.parse(session.end_at));
    }
  }
  const shown = intervals
    .filter(item => (includeOthers || item.session_ordinal === main.ordinal) && item.start < end && item.end > start)
    .map(item => ({ ...item, start: Math.max(start, item.start), end: Math.min(end, item.end) }));
  const totals: Record<SleepStage | 'gap', number> = { deep: 0, light: 0, dream: 0, awake: 0, nap: 0, unknown: 0, gap: 0 };
  for (const item of shown) totals[item.stage] += length(item);
  const span = end - start;
  totals.gap = Math.max(0, span - Object.values(totals).reduce((sum, value) => sum + value, 0));
  if (span <= 0) return null;
  return { main, range: { start, end, offset: main.utc_offset_minutes }, intervals: shown, totals, span,
           hasAsleepBounds: mainAsleep.length > 0 };
}

/** Hours since local midnight of `day` (may be negative or above 24) of an instant under a
 * fixed offset in minutes. */
export function localHour(instant: string | number, offsetMinutes: number, day: string): number {
  const time = typeof instant === 'number' ? instant : Date.parse(instant);
  const midnight = Date.parse(`${day}T00:00:00Z`);
  if (!Number.isFinite(time) || !Number.isFinite(midnight)) throw new Error('Invalid sleep time');
  return (time + offsetMinutes * 60000 - midnight) / 3600000;
}

/** "23:15", "07:05 (+1d)" from local hours. */
export function clockLabel(hour: number): string {
  const minutes = Math.round(hour * 60);
  const day = Math.floor(minutes / 1440);
  const within = ((minutes % 1440) + 1440) % 1440;
  const text = `${String(Math.floor(within / 60)).padStart(2, '0')}:${String(within % 60).padStart(2, '0')}`;
  return day ? `${text} (${day > 0 ? '+' : ''}${day}d)` : text;
}

/** Vertical scale (local hours relative to each wake day) that fits every session. */
export function timingScale(sessions: TimingSession[]) {
  if (!sessions.length) return null;
  const starts = sessions.map(item => localHour(item.start_at, item.utc_offset_minutes, item.day));
  const ends = sessions.map(item => localHour(item.end_at, item.utc_offset_minutes, item.day));
  const min = Math.floor(Math.min(...starts)) - 1;
  const max = Math.ceil(Math.max(...ends)) + 1;
  const step = max - min > 16 ? 4 : 2;
  const ticks: number[] = [];
  for (let hour = Math.ceil(min / step) * step; hour <= max; hour += step) ticks.push(hour);
  return { min, max, ticks };
}

/** Horizontal position (0..1000) of an interval inside the displayed range. */
export function hypnogramPosition(range: { start: number; end: number }, interval: { start: number; end: number }) {
  if (range.end <= range.start || interval.end <= interval.start || interval.start < range.start || interval.end > range.end) {
    throw new Error('Sleep interval is outside its range');
  }
  const span = range.end - range.start;
  return { left: (interval.start - range.start) / span * 1000, width: (interval.end - interval.start) / span * 1000 };
}

/** Observed-day weighted mean of bucket means (missing days are not zeroes). */
export function observedMean(buckets: { mean_sleep_ms: number | null; observed_days: number }[]) {
  let days = 0, total = 0;
  for (const bucket of buckets) {
    if (bucket.mean_sleep_ms === null || !bucket.observed_days) continue;
    days += bucket.observed_days;
    total += bucket.mean_sleep_ms * bucket.observed_days;
  }
  return { days, value: days ? total / days : null };
}
