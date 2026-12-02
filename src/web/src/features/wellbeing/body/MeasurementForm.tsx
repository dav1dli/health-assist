// Manual body measurement (user and admin): POST /api/wellbeing/body/measurements. A newer
// entry for the same day wins; a weight entry queues a refresh of that day.

import { useState, type FormEvent } from 'react';
import { api } from '../../../api/client.ts';
import type { MeasurementSaved } from '../../../api/types.ts';
import { useSession } from '../../../app/context.ts';
import { ErrorBanner, Notice } from '../../../components/States.tsx';
import { today } from '../../../lib/time.ts';

export const MEASUREMENTS = {
  body_weight: { label: 'Body weight', unit: 'kg', max: 1000 },
  'body_composition.fat_percentage': { label: 'Body fat', unit: '%', max: 100 },
  'body_composition.muscle_mass': { label: 'Muscle mass', unit: 'kg', max: 1000 },
  'body_composition.total_body_water_percentage': { label: 'Body water', unit: '%', max: 100 },
  'body_composition.waist_circumference': { label: 'Waist circumference', unit: 'cm', max: 300 },
} as const;
export type Measurement = keyof typeof MEASUREMENTS;

export function MeasurementForm({ initial, onSaved }: { initial: Measurement; onSaved: () => void }) {
  const session = useSession();
  const [measurement, setMeasurement] = useState<Measurement>(initial);
  const [day, setDay] = useState(today());
  const [value, setValue] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const [saved, setSaved] = useState<MeasurementSaved | null>(null);
  if (!session.canWrite) return null;
  const spec = MEASUREMENTS[measurement];
  const submit = async (event: FormEvent) => {
    event.preventDefault();
    setBusy(true); setError(null); setSaved(null);
    try {
      const result = await api.post<MeasurementSaved>('/api/wellbeing/body/measurements', { measurement, day, value: value.trim() });
      setSaved(result);
      setValue('');
      onSaved();
    } catch (caught) {
      setError(caught);
    } finally {
      setBusy(false);
    }
  };
  return <details className="card form-card">
    <summary>Add a measurement</summary>
    <form className="form-grid" onSubmit={submit}>
      <label>Measurement<select value={measurement} onChange={event => setMeasurement(event.target.value as Measurement)}>
        {(Object.keys(MEASUREMENTS) as Measurement[]).map(key => <option key={key} value={key}>{MEASUREMENTS[key].label} ({MEASUREMENTS[key].unit})</option>)}
      </select></label>
      <label>Day<input type="date" required value={day} max={today()} onChange={event => setDay(event.target.value)}/></label>
      <label>Value ({spec.unit})<input required inputMode="decimal" pattern="\d{1,4}([.,]\d{1,2})?" value={value}
        onChange={event => setValue(event.target.value.replace(',', '.'))} aria-describedby="measurement-help"/></label>
      <div className="form-actions"><button type="submit" className="button primary" disabled={busy}>{busy ? 'Saving…' : 'Save'}</button></div>
      <p id="measurement-help" className="hint">At most two decimals; {spec.unit === '%' ? 'percent between 0 and 100' : spec.unit === 'cm' ? 'centimetres up to 300, measured at the navel level after breathing out' : 'kilograms up to 1000'}. A later entry for the same day replaces the earlier one in charts; nothing is edited in place.</p>
    </form>
    {error !== null && <ErrorBanner error={error} title="Not saved."/>}
    {saved && <Notice tone="success">Saved {saved.value} {saved.unit} for {saved.day}.
      {saved.refresh && (saved.refresh.queued ? ' A refresh of that day was queued; the weight chart updates after it runs.' : ' The refresh queue is full; ask an administrator to run a refresh.')}</Notice>}
  </details>;
}
