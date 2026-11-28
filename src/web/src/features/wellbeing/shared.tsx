// Shared pieces of the wellbeing screens: period state in the URL (`window`, `anchor`,
// `source`), the period controls, the source picker with the auto rule, per-bucket source
// hints and flag hints. Each chart is one `/api/wellbeing/{metric}/view` request.

import { ChevronLeft, ChevronRight } from 'lucide-react';
import type { ReactNode } from 'react';
import { useApi, type Params } from '../../api/client.ts';
import type { BucketBase, Series, Source } from '../../api/types.ts';
import { setQuery, useLocation } from '../../app/router.tsx';
import { DatePicker } from '../../components/DatePicker.tsx';
import { flagText, plural, sourceLabel } from '../../lib/format.ts';
import { WINDOW_LABELS, isWindow, moveAnchor, parseDate, periodBounds, periodLabel, today, type Period, type Window } from '../../lib/time.ts';

export const AUTO = 'auto';

export function usePeriod(defaultWindow: Window, allowed: readonly Window[]) {
  const { search } = useLocation();
  const requested = search.get('window');
  const window: Window = isWindow(requested) && allowed.includes(requested) ? requested : defaultWindow;
  const anchorParam = search.get('anchor');
  const anchor = parseDate(anchorParam) ? anchorParam! : today();
  const source = search.get('source');
  const period: Period = { window, anchor };
  return {
    period, source: source && /^([a-f0-9]{64}|auto)$/.test(source) ? source : null,
    invalid: (requested !== null && window !== requested) || (anchorParam !== null && anchor !== anchorParam),
    bounds: periodBounds(period),
    setWindow: (value: Window) => setQuery({ window: value }),
    setAnchor: (value: string) => setQuery({ anchor: value }),
    show: (value: Window, anchorDay: string) => setQuery({ window: value, anchor: anchorDay }),
    setSource: (value: string | null) => setQuery({ source: value }),
  };
}

export function useView<T>(metric: string, period: Period, source: string | null, extra: Params = {}) {
  return useApi<T>(`/api/wellbeing/${metric}/view`, { window: period.window, anchor: period.anchor, source, ...extra });
}

export function PeriodControls({ period, allowed, onWindow, onAnchor }: {
  period: Period; allowed: readonly Window[]; onWindow: (window: Window) => void; onAnchor: (anchor: string) => void;
}) {
  const previous = moveAnchor(period, -1);
  const next = moveAnchor(period, 1);
  return <div className="period-controls">
    <div className="segmented" role="radiogroup" aria-label="Period">
      {allowed.map(window => <button key={window} type="button" role="radio" aria-checked={period.window === window}
        className={period.window === window ? 'active' : ''} onClick={() => onWindow(window)}>{WINDOW_LABELS[window]}</button>)}
    </div>
    <div className="period-nav">
      <button type="button" className="icon-button bordered" aria-label="Previous period" disabled={!previous} onClick={() => previous && onAnchor(previous)}><ChevronLeft size={16} aria-hidden/></button>
      <DatePicker value={period.anchor} label={periodLabel(period)} onChange={onAnchor}/>
      <button type="button" className="icon-button bordered" aria-label="Next period" disabled={!next} onClick={() => next && onAnchor(next)}><ChevronRight size={16} aria-hidden/></button>
      <button type="button" className="button small" onClick={() => onAnchor(today())}>Today</button>
    </div>
  </div>;
}

export function sourceName(sources: Source[], key: string | null | undefined): string {
  if (!key) return 'no source';
  if (key === AUTO) return 'Automatic';
  return sourceLabel(sources.find(item => item.source_key === key), `source ${key.slice(0, 8)}`);
}

/** Source selector: automatic (best source per day) or one series. */
export function SourcePicker({ series, value, onChange, label = 'Source' }: {
  series: Pick<Series<unknown>, 'sources' | 'selected_source' | 'auto_rule' | 'sources_truncated'> | null | undefined;
  value: string | null; onChange: (value: string | null) => void; label?: string;
}) {
  if (!series || series.sources.length === 0) return null;
  const current = value ?? (series.sources.length > 1 ? AUTO : series.selected_source ?? '');
  return <div className="source-picker">
    <label>{label}
      <select value={current} onChange={event => onChange(event.target.value === AUTO && series.sources.length > 1 ? null : event.target.value)}>
        {series.sources.length > 1 && <option value={AUTO}>Automatic (best source per day)</option>}
        {series.sources.map(source => <option key={source.source_key} value={source.source_key}>
          {sourceLabel(source)} · {source.first_day} – {source.last_day}{source.rows ? ` · ${source.rows} in period` : ''}</option>)}
      </select>
    </label>
    {series.selected_source === AUTO && series.auto_rule && <details className="hint"><summary>How the automatic source works</summary><p>{series.auto_rule}</p></details>}
    {series.sources_truncated && <span className="hint">Only the first 100 sources are listed.</span>}
  </div>;
}

/** "from watch · app" (+ "mixed") for one bucket of an automatic series. */
export function BucketSource({ bucket, sources, selected }: { bucket: BucketBase; sources: Source[]; selected: string | null }) {
  if (!bucket.source_key) return null;
  return <span className="bucket-source">from {sourceName(sources, bucket.source_key)}
    {selected === AUTO && bucket.mixed_sources && <span className="badge badge-info" title="Days of this bucket come from more than one source">mixed sources</span>}</span>;
}

/** Small hint listing the informational flags present in the buckets (they never hide data). */
export function FlagHints({ buckets }: { buckets: { flags?: string[] }[] }) {
  const counts = new Map<string, number>();
  for (const bucket of buckets) for (const flag of bucket.flags ?? []) counts.set(flag, (counts.get(flag) ?? 0) + 1);
  if (!counts.size) return null;
  return <details className="hint flags">
    <summary>Flags: {[...counts].map(([flag, count]) => `${flag.replace(/_/g, ' ')} (${count})`).join(', ')}</summary>
    <ul>{[...counts].map(([flag, count]) => <li key={flag}><strong>{plural(count, 'period')}</strong>: {flagText(flag)}</li>)}</ul>
    <p>Flags are informational; the values are still shown.</p>
  </details>;
}

/** Flag badges; with `reasons` (the API's `flag_reasons`) each badge is focusable and names
 * its reason on hover and focus. */
export function FlagChips({ flags, reasons }: { flags: string[] | undefined; reasons?: Record<string, string> | null }) {
  if (!flags?.length) return null;
  return <>{flags.map(flag => {
    const reason = reasons?.[flag] ?? flagText(flag);
    return <span key={flag} className="badge badge-warn" title={reason} tabIndex={reasons ? 0 : undefined}
      aria-label={reasons ? `${flag.replace(/_/g, ' ')}: ${reason}` : undefined}>{flag.replace(/_/g, ' ')}</span>;
  })}</>;
}

export function WellbeingNote({ children }: { children: ReactNode }) {
  return <p className="domain-note"><span className="badge badge-wellbeing">wellbeing</span> {children}</p>;
}

export function Stat({ label, value, sub }: { label: string; value: ReactNode; sub?: ReactNode }) {
  return <div className="stat"><dt>{label}</dt><dd>{value}</dd>{sub && <dd className="stat-sub">{sub}</dd>}</div>;
}
