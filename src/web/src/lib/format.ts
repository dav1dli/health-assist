// Display formatting. API decimals are exact strings (NUMERIC text); they are rounded as
// text here, never through floating point, so "0.1" + rounding never shows 0.10000000001.

const DECIMAL = /^(-?)(\d+)(?:\.(\d+))?$/;

/** Round a decimal string half away from zero to at most `places` fraction digits and drop
 * trailing zeros ("90.0000" → "90", "5.3400" → "5.34", "2.345" → "2.35"). Non-decimal text
 * is returned unchanged. */
export function roundDecimal(value: string, places: number): string {
  const match = DECIMAL.exec(value.trim());
  if (!match) return value;
  const [, sign, whole, fraction = ''] = match;
  let digits = (whole + fraction.padEnd(places, '0').slice(0, places)).split('').map(Number);
  if (fraction.length > places && Number(fraction[places]) >= 5) {
    let index = digits.length - 1;
    while (index >= 0) {
      if (digits[index] === 9) { digits[index] = 0; index -= 1; } else { digits[index] += 1; break; }
    }
    if (index < 0) digits = [1, ...digits];
  }
  const text = digits.join('');
  const intPart = text.slice(0, text.length - places).replace(/^0+(?=\d)/, '') || '0';
  const fracPart = places ? text.slice(text.length - places).replace(/0+$/, '') : '';
  const result = fracPart ? `${intPart}.${fracPart}` : intPart;
  return sign && /[1-9]/.test(result) ? `-${result}` : result;
}

/** Group the integer part with thin separators ("11132" → "11,132"). */
export function groupThousands(value: string): string {
  const match = DECIMAL.exec(value);
  if (!match) return value;
  const [, sign, whole, fraction] = match;
  return `${sign}${whole.replace(/\B(?=(\d{3})+(?!\d))/g, ',')}${fraction ? `.${fraction}` : ''}`;
}

/** A decimal string or integer for display; `null`/`undefined` → the placeholder. */
export function num(value: string | number | null | undefined, places = 2, placeholder = '—'): string {
  if (value === null || value === undefined || value === '') return placeholder;
  const text = typeof value === 'number' ? (Number.isInteger(value) ? String(value) : value.toFixed(places)) : value;
  return groupThousands(roundDecimal(text, places));
}

/** "7h 37m", "45m", "30s" from milliseconds. */
export function duration(ms: number | string | null | undefined, placeholder = '—'): string {
  if (ms === null || ms === undefined || ms === '') return placeholder;
  const value = Number(ms);
  if (!Number.isFinite(value)) return placeholder;
  const negative = value < 0;
  const seconds = Math.floor(Math.abs(value) / 1000);
  const hours = Math.floor(seconds / 3600);
  const minutes = Math.floor((seconds % 3600) / 60);
  const text = hours ? `${hours}h ${String(minutes).padStart(2, '0')}m` : minutes ? `${minutes}m` : `${seconds}s`;
  return negative ? `−${text}` : text;
}

/** "+01:00" from minutes east of UTC. */
export function offsetLabel(minutes: number): string {
  const abs = Math.abs(minutes);
  return `${minutes < 0 ? '-' : '+'}${String(Math.floor(abs / 60)).padStart(2, '0')}:${String(abs % 60).padStart(2, '0')}`;
}

/** Local wall-clock time of an instant under a fixed UTC offset ("23:15"). */
export function clockAt(instant: string, offsetMinutes: number, seconds = false): string {
  const time = Date.parse(instant);
  if (!Number.isFinite(time)) return instant;
  return new Date(time + offsetMinutes * 60000).toISOString().slice(11, seconds ? 19 : 16);
}

/** Date and time of an instant in an IANA time zone (default: the browser's). */
export function dateTime(instant: string | null | undefined, timeZone?: string): string {
  if (!instant) return '—';
  const time = Date.parse(instant);
  if (!Number.isFinite(time)) return instant;
  try {
    return new Intl.DateTimeFormat('en-GB', { dateStyle: 'medium', timeStyle: 'short', timeZone }).format(time);
  } catch {
    return new Intl.DateTimeFormat('en-GB', { dateStyle: 'medium', timeStyle: 'short' }).format(time);
  }
}

/** Time of day of an instant in an IANA time zone ("07:12"). */
export function timeIn(instant: string, timeZone?: string): string {
  const time = Date.parse(instant);
  if (!Number.isFinite(time)) return instant;
  try {
    return new Intl.DateTimeFormat('en-GB', { hour: '2-digit', minute: '2-digit', timeZone }).format(time);
  } catch {
    return new Intl.DateTimeFormat('en-GB', { hour: '2-digit', minute: '2-digit' }).format(time);
  }
}

/** Human label for a metric key: "lab.synthetic.glucose" → "Synthetic glucose". The key
 * itself is always shown next to it where it matters. */
export function metricLabel(metric: string): string {
  const parts = metric.split('.');
  const words = (parts[0] === 'lab' || parts[0] === 'clinical' ? parts.slice(1) : parts).join(' ').replace(/_/g, ' ');
  return words ? words.charAt(0).toUpperCase() + words.slice(1) : metric;
}

const FLAG_TEXT: Record<string, string> = {
  partial: 'partial — the source marked this period as incomplete',
  low_coverage: 'low coverage — stages cover less than 80 % of the main sleep session',
  inputs_discarded: 'inputs discarded — overlapping, invalid or out-of-session records of this night were dropped',
  overlap_resolved: 'overlap resolved — overlapping records were reduced to one',
  tie_averaged: 'tie averaged — values recorded at the same instant were averaged',
  tie_resolved: 'tie resolved — the later-recorded value was used',
  offset_assumed: 'time zone assumed — the source had no offset; the home time zone was used',
  split_at_midnight: 'split at midnight — an interval was divided between two days',
  paired_by_time: 'paired by time — the source recorded systolic and diastolic as separate samples with the same time',
  sessions_from_stages: 'sessions from stages — the source recorded stages only; stages less than an hour apart form one session',
};

export function flagText(flag: string): string {
  return FLAG_TEXT[flag] ?? flag.replace(/_/g, ' ');
}

export function plural(count: number, word: string, many = `${word}s`): string {
  return `${count} ${count === 1 ? word : many}`;
}

// Apple Health source apps by bundle id; the phone's own counts are `com.apple.health.<device>`.
const APPLE_HEALTH_APPS: Record<string, string> = {
  'com.aspiegel.health': 'Huawei Health',
  'com.huawei.iossporthealth': 'Huawei Health',
};

function appleSourceName(device: string, source: string | null | undefined): string {
  if (!source) return 'Unknown app';
  if (source.startsWith('com.apple.health.')) return device.split('/')[1] || 'iPhone';
  return APPLE_HEALTH_APPS[source] ?? source;
}

/** Short source label from a series source description. */
export function sourceLabel(source: { device_code?: string | null; source_code?: string | null; ingest_source?: string | null } | undefined, fallback = 'Unknown source'): string {
  if (!source) return fallback;
  if (source.ingest_source === 'manual_entry' || source.device_code === 'manual') return 'Manual entry';
  if (source.device_code?.startsWith('Apple Health')) return `${appleSourceName(source.device_code, source.source_code)} (Apple Health)`;
  const parts = [source.device_code, source.source_code].filter(Boolean);
  return parts.length ? parts.join(' · ') : fallback;
}

export function shortHash(value: string | null | undefined, length = 12): string {
  return value ? value.slice(0, length) : '—';
}
