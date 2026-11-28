// Calendar helpers for the wellbeing period controls. All dates are `YYYY-MM-DD` strings and
// all arithmetic is on UTC calendar days, as the backend computes window bounds
// (wellbeing/views.py window_bounds, legacy stats-time.ts).

export const WINDOWS = ['day', 'week', 'month', 'year', '3y', '10y'] as const;
export type Window = typeof WINDOWS[number];
export const WINDOW_LABELS: Record<Window, string> = {
  day: 'Day', week: 'Week', month: 'Month', year: 'Year', '3y': '3 Years', '10y': '10 Years',
};
export type Resolution = 'hour' | 'day' | 'week' | 'month';
export type Period = { window: Window; anchor: string };

const DAY_PATTERN = /^\d{4}-\d{2}-\d{2}$/;

export function isWindow(value: string | null): value is Window {
  return value !== null && (WINDOWS as readonly string[]).includes(value);
}

/** The browser's local calendar date. */
export function today(now: Date = new Date()): string {
  return `${now.getFullYear()}-${String(now.getMonth() + 1).padStart(2, '0')}-${String(now.getDate()).padStart(2, '0')}`;
}

/** A Date at UTC midnight, or null when the text is not a real calendar date in 1900..9990. */
export function parseDate(value: string | null | undefined): Date | null {
  if (!value || !DAY_PATTERN.test(value)) return null;
  const date = new Date(`${value}T00:00:00Z`);
  if (Number.isNaN(date.valueOf()) || date.toISOString().slice(0, 10) !== value) return null;
  const year = date.getUTCFullYear();
  return year < 1900 || year > 9990 ? null : date;
}

function iso(date: Date): string {
  return date.toISOString().slice(0, 10);
}

export function shiftDay(day: string, amount: number): string {
  const date = new Date(`${day}T00:00:00Z`);
  date.setUTCDate(date.getUTCDate() + amount);
  return iso(date);
}

/** `[start, end)` of the window containing the anchor (week starts on Monday). */
export function periodBounds({ window, anchor }: Period): { start: string; end: string } {
  const date = parseDate(anchor);
  if (!date) throw new Error('Invalid anchor date');
  const start = new Date(date);
  if (window === 'week') start.setUTCDate(start.getUTCDate() - ((start.getUTCDay() + 6) % 7));
  else if (window !== 'day') {
    start.setUTCDate(1);
    if (window !== 'month') {
      start.setUTCMonth(0);
      if (window === '3y') start.setUTCFullYear(start.getUTCFullYear() - 2);
      if (window === '10y') start.setUTCFullYear(start.getUTCFullYear() - 9);
    }
  }
  const end = new Date(start);
  if (window === 'day') end.setUTCDate(end.getUTCDate() + 1);
  else if (window === 'week') end.setUTCDate(end.getUTCDate() + 7);
  else if (window === 'month') end.setUTCMonth(end.getUTCMonth() + 1);
  else end.setUTCFullYear(end.getUTCFullYear() + (window === '3y' ? 3 : window === '10y' ? 10 : 1));
  return { start: iso(start), end: iso(end) };
}

/** The anchor one window earlier (-1) or later (1); the day of month is clamped. */
export function moveAnchor({ window, anchor }: Period, direction: -1 | 1): string | null {
  const date = parseDate(anchor);
  if (!date) return null;
  if (window === 'day') date.setUTCDate(date.getUTCDate() + direction);
  else if (window === 'week') date.setUTCDate(date.getUTCDate() + direction * 7);
  else {
    const day = date.getUTCDate();
    date.setUTCDate(1);
    if (window === 'month') date.setUTCMonth(date.getUTCMonth() + direction);
    else date.setUTCFullYear(date.getUTCFullYear() + direction * (window === '3y' ? 3 : window === '10y' ? 10 : 1));
    const lastDay = new Date(Date.UTC(date.getUTCFullYear(), date.getUTCMonth() + 1, 0)).getUTCDate();
    date.setUTCDate(Math.min(day, lastDay));
  }
  return parseDate(iso(date)) ? iso(date) : null;
}

export function formatDay(day: string, style: 'medium' | 'short' = 'medium'): string {
  const date = parseDate(day);
  if (!date) return day;
  const options: Intl.DateTimeFormatOptions = style === 'short'
    ? { day: 'numeric', month: 'short', timeZone: 'UTC' }
    : { dateStyle: 'medium', timeZone: 'UTC' };
  return new Intl.DateTimeFormat('en-GB', options).format(date);
}

export function periodLabel(period: Period): string {
  const { start, end } = periodBounds(period);
  const last = shiftDay(end, -1);
  return period.window === 'day' ? formatDay(start) : `${formatDay(start)} – ${formatDay(last)}`;
}

/** 42 cells (6 weeks, Monday first) of the month containing the anchor. */
export function calendarDays(anchor: string) {
  const date = parseDate(anchor);
  if (!date) throw new Error('Invalid calendar date');
  date.setUTCDate(1);
  const month = iso(date).slice(0, 7);
  date.setUTCDate(date.getUTCDate() - ((date.getUTCDay() + 6) % 7));
  return Array.from({ length: 42 }, () => {
    const value = iso(date);
    const cell = { value, day: date.getUTCDate(), inMonth: value.startsWith(month) };
    date.setUTCDate(date.getUTCDate() + 1);
    return cell;
  });
}

export type Slot = { key: string; start: string; end: string };

/** Bucket slots of `[start, end)` at a resolution (keys = bucket starts, as the API's
 * `bucket_start`); the first and last slot are clipped to the range. At most 400. */
export function slots(start: string, end: string, resolution: Exclude<Resolution, 'hour'>): Slot[] {
  const cursor = new Date(`${start}T00:00:00Z`);
  if (resolution === 'week') cursor.setUTCDate(cursor.getUTCDate() - ((cursor.getUTCDay() + 6) % 7));
  if (resolution === 'month') cursor.setUTCDate(1);
  const result: Slot[] = [];
  while (iso(cursor) < end && result.length < 400) {
    const key = iso(cursor);
    if (resolution === 'day') cursor.setUTCDate(cursor.getUTCDate() + 1);
    else if (resolution === 'week') cursor.setUTCDate(cursor.getUTCDate() + 7);
    else cursor.setUTCMonth(cursor.getUTCMonth() + 1);
    const next = iso(cursor);
    result.push({ key, start: key < start ? start : key, end: next > end ? end : next });
  }
  return result;
}

/** A slot as a chart bucket: `[start, end)` as epoch ms of the UTC midnights (calendar dates
 * are drawn with zone 0, so ticks fall on their midnights, Mondays and 1sts). */
export function chartSlot(slot: Slot): { key: string; start: number; end: number } {
  return { key: slot.key, start: Date.parse(`${slot.start}T00:00:00Z`), end: Date.parse(`${slot.end}T00:00:00Z`) };
}

/** Full label of a slot ("3 Mar 2025" or "3 Mar 2025 – 9 Mar 2025"). */
export function slotRange(slot: Slot): string {
  const last = shiftDay(slot.end, -1);
  return slot.start === last ? formatDay(slot.start) : `${formatDay(slot.start)} – ${formatDay(last)}`;
}
