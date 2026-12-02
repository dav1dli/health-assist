// Profile: birth date, height, activity goals and home time zone of the subject. Readers
// see it read-only; users and admins edit it. Writes carry the revision that was read; a
// 409 profile_conflict means someone else changed it — the screen offers a reload.

import { useEffect, useState, type FormEvent, type ReactNode } from 'react';
import { ApiError, api, useApi } from '../../api/client.ts';
import type { Profile as ProfileData, ProfileHistory } from '../../api/types.ts';
import { useSession } from '../../app/context.ts';
import { Async, ErrorBanner, Notice, PageHeader } from '../../components/States.tsx';
import { dateTime, num } from '../../lib/format.ts';
import { formatDay, today } from '../../lib/time.ts';

type Outcome = { kind: 'saved'; text: string } | { kind: 'conflict' } | { kind: 'error'; error: unknown } | null;

export default function Profile() {
  const session = useSession();
  const profile = useApi<ProfileData>('/api/profile');
  const [outcome, setOutcome] = useState<Outcome>(null);
  const [historyKey, setHistoryKey] = useState(0);
  const write = async (action: () => Promise<unknown>, text: string) => {
    setOutcome(null);
    try {
      await action();
      setOutcome({ kind: 'saved', text });
      profile.reload();
      setHistoryKey(value => value + 1);
      return true;
    } catch (caught) {
      setOutcome(caught instanceof ApiError && caught.code === 'profile_conflict' ? { kind: 'conflict' } : { kind: 'error', error: caught });
      return false;
    }
  };
  return <div className="page">
    <PageHeader eyebrow="Profile" title="Profile" subtitle={session.canWrite ? 'Facts about the person that charts and categories use.' : 'View only: your role cannot change the profile.'}/>
    {outcome?.kind === 'conflict' && <div className="banner banner-warning" role="alert"><div><strong>Someone else changed this profile.</strong> Reload to see the current values, then make your change again.</div>
      <button type="button" className="button small" onClick={() => { setOutcome(null); profile.reload(); setHistoryKey(value => value + 1); }}>Reload</button></div>}
    {outcome?.kind === 'error' && <ErrorBanner error={outcome.error} title="Not saved."/>}
    {outcome?.kind === 'saved' && <Notice tone="success">{outcome.text}</Notice>}
    <Async state={profile} loadingLabel="Loading the profile…">{data => data.subject === null
      ? <Notice tone="warning">There is no subject yet, so there is no profile to show.</Notice>
      : <ProfileBody data={data} write={write} canWrite={session.canWrite}/>}</Async>
    {profile.data?.subject && <History key={historyKey}/>}
  </div>;
}

type Write = (action: () => Promise<unknown>, text: string) => Promise<boolean>;

function Field({ label, value, sub, children }: { label: string; value: ReactNode; sub?: ReactNode; children?: ReactNode }) {
  return <section className="card profile-field">
    <div><h2>{label}</h2><p className="profile-value">{value}</p>{sub && <p className="hint">{sub}</p>}</div>
    {children}
  </section>;
}

function ProfileBody({ data, write, canWrite }: { data: ProfileData; write: Write; canWrite: boolean }) {
  const birth = data.birth_date;
  const height = data.height;
  const goals = data.activity_goals;
  return <div className="profile-grid">
    <Field label="Name and subject" value={data.display_name ?? '—'} sub={<>subject <code>{data.subject}</code>{data.is_default ? ' · default subject' : ''} · today is {data.today ? formatDay(data.today) : '—'} there</>}/>
    <Field label="Birth date" value={birth?.value ? `${formatDay(birth.value)}${birth.age_years !== null ? ` · ${birth.age_years} years` : ''}` : 'Not set'}
      sub={birth ? `recorded ${dateTime(birth.recorded_at)} by ${birth.recorded_by}` : 'Needed for adult blood-pressure and BMI categories.'}>
      {canWrite && <BirthForm data={data} write={write}/>}
    </Field>
    <Field label="Height" value={height?.height_cm !== null && height?.height_cm !== undefined ? `${num(height.height_cm, 1)} cm` : height ? 'Unknown' : 'Not set'}
      sub={height ? `in effect since ${formatDay(height.effective_date)} · recorded by ${height.recorded_by}` : 'Needed for BMI.'}>
      {canWrite && <HeightForm data={data} write={write}/>}
    </Field>
    <Field label="Biological sex" value={data.sex?.value ? (data.sex.value === 'female' ? 'Female' : 'Male') : 'Not set'}
      sub={data.sex ? `recorded ${dateTime(data.sex.recorded_at)} by ${data.sex.recorded_by}` : 'Used for sex-specific clinical thresholds (HDL cholesterol, waist circumference).'}>
      {canWrite && <SexForm data={data} write={write}/>}
    </Field>
    <Field label="Activity goals" value={`Move ${num(goals.move_kcal)} kcal · Steps ${num(goals.steps)}`} sub={goals.is_default ? 'Default goals' : `set ${dateTime(goals.recorded_at)} by ${goals.recorded_by}`}>
      {canWrite && <GoalsForm data={data} write={write}/>}
    </Field>
    <Field label="Home time zone" value={data.home_timezone ?? '—'} sub="Used when a device did not record an offset. After a change, run a wellbeing refresh.">
      {canWrite && <TimezoneForm data={data} write={write}/>}
    </Field>
  </div>;
}

function BirthForm({ data, write }: { data: ProfileData; write: Write }) {
  const [value, setValue] = useState(data.birth_date?.value ?? '');
  useEffect(() => setValue(data.birth_date?.value ?? ''), [data]);
  const save = (birth: string | null) => write(() => api.post('/api/profile/entries', { kind: 'birth_date', birth_date: birth, expected_revision: data.revision }),
    birth ? 'Birth date saved.' : 'Birth date cleared.');
  return <form className="inline-form" onSubmit={(event: FormEvent) => { event.preventDefault(); void save(value); }}>
    <label>New birth date<input type="date" required max={today()} value={value} onChange={event => setValue(event.target.value)}/></label>
    <button type="submit" className="button primary">Save</button>
    {data.birth_date?.value && <button type="button" className="button" onClick={() => void save(null)}>Clear</button>}
  </form>;
}

function HeightForm({ data, write }: { data: ProfileData; write: Write }) {
  const [value, setValue] = useState('');
  const [effective, setEffective] = useState(today());
  const save = (height: string | null) => write(() => api.post('/api/profile/entries', { kind: 'height', height_cm: height, effective_date: effective, expected_revision: data.revision }),
    height ? 'Height saved.' : 'Height marked unknown.');
  return <form className="inline-form" onSubmit={(event: FormEvent) => { event.preventDefault(); void save(value.trim()); }}>
    <label>Height (cm)<input required inputMode="decimal" pattern="\d{2,3}([.]\d{1,2})?" value={value} onChange={event => setValue(event.target.value.replace(',', '.'))}/></label>
    <label>Effective from<input type="date" required max={today()} value={effective} onChange={event => setEffective(event.target.value)}/></label>
    <button type="submit" className="button primary">Save</button>
    <button type="button" className="button" onClick={() => void save(null)}>Mark unknown</button>
  </form>;
}

function GoalsForm({ data, write }: { data: ProfileData; write: Write }) {
  const goals = data.activity_goals;
  const [move, setMove] = useState(String(goals.move_kcal));
  const [steps, setSteps] = useState(String(goals.steps));
  useEffect(() => { setMove(String(goals.move_kcal)); setSteps(String(goals.steps)); }, [goals.move_kcal, goals.steps]);
  return <form className="inline-form" onSubmit={(event: FormEvent) => { event.preventDefault();
    void write(() => api.post('/api/profile/activity-goals', { move_kcal: Number(move), steps: Number(steps), expected_revision: goals.revision }), 'Activity goals saved.'); }}>
    <label>Move (kcal)<input type="number" required min={1} max={10000} step={1} value={move} onChange={event => setMove(event.target.value)}/></label>
    <label>Steps<input type="number" required min={1} max={100000} step={1} value={steps} onChange={event => setSteps(event.target.value)}/></label>
    <button type="submit" className="button primary">Save goals</button>
  </form>;
}

function zones(): string[] {
  try {
    return (Intl as unknown as { supportedValuesOf?: (key: string) => string[] }).supportedValuesOf?.('timeZone') ?? [];
  } catch {
    return [];
  }
}

function SexForm({ data, write }: { data: ProfileData; write: Write }) {
  const [value, setValue] = useState<string>(data.sex?.value ?? '');
  useEffect(() => setValue(data.sex?.value ?? ''), [data]);
  return <form className="inline-form" onSubmit={(event: FormEvent) => { event.preventDefault();
    void write(() => api.put('/api/profile/sex', { sex: value || null }), 'Biological sex saved.'); }}>
    <label>Biological sex<select value={value} onChange={event => setValue(event.target.value)}>
      <option value="">not set</option><option value="female">female</option><option value="male">male</option></select></label>
    <button type="submit" className="button primary">Save</button>
  </form>;
}

function TimezoneForm({ data, write }: { data: ProfileData; write: Write }) {
  const [zone, setZone] = useState(data.home_timezone ?? 'UTC');
  return <form className="inline-form" onSubmit={(event: FormEvent) => { event.preventDefault();
    void write(() => api.put('/api/profile/timezone', { home_timezone: zone.trim() }), 'Home time zone saved. Ask an administrator to refresh the wellbeing stats.'); }}>
    <label>Time zone (IANA name)<input list="time-zones" required maxLength={64} value={zone} onChange={event => setZone(event.target.value)}/></label>
    <datalist id="time-zones">{zones().map(item => <option key={item} value={item}/>)}</datalist>
    <button type="submit" className="button primary">Save</button>
  </form>;
}

function History() {
  const [table, setTable] = useState<'entries' | 'activity_goals'>('entries');
  const [before, setBefore] = useState<number | null>(null);
  const history = useApi<ProfileHistory>('/api/profile/history', { table, before, limit: 20 });
  return <section className="card">
    <div className="detail-heading"><h2>History</h2>
      <div className="segmented" role="radiogroup" aria-label="History table">
        {(['entries', 'activity_goals'] as const).map(item => <button key={item} type="button" role="radio" aria-checked={table === item}
          className={table === item ? 'active' : ''} onClick={() => { setTable(item); setBefore(null); }}>{item === 'entries' ? 'Birth date and height' : 'Activity goals'}</button>)}
      </div></div>
    <Async state={history} empty={data => !data.items.length} emptyTitle="No changes recorded yet.">{data => <>
      <div className="table-scroll"><table className="data-table compact">
        <thead><tr><th>Revision</th><th>Change</th><th>Recorded</th><th>By</th></tr></thead>
        <tbody>{data.items.map(item => <tr key={item.revision}><td>{item.revision}</td>
          <td>{item.kind === 'birth_date' ? `Birth date ${item.birth_date ?? 'cleared'}` : item.kind === 'height'
            ? `Height ${item.height_cm !== null && item.height_cm !== undefined ? `${num(item.height_cm, 1)} cm` : 'unknown'} from ${item.effective_date}`
            : `Move ${item.move_kcal} kcal · Steps ${item.steps}`}</td>
          <td>{dateTime(item.recorded_at)}</td><td>{item.recorded_by}</td></tr>)}</tbody>
      </table></div>
      <div className="pagination"><span/>
        <div>{before !== null && <button type="button" className="button small" onClick={() => setBefore(null)}>Newest</button>}
          {data.next_cursor !== null && <button type="button" className="button small" onClick={() => setBefore(data.next_cursor)}>Older</button>}</div></div>
    </>}</Async>
  </section>;
}
