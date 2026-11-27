// Admin › Access: Google principals (grant, change role/subject, disable/enable — never
// deleted) with their audit trail, and subjects (create, rename, time zone, default).

import { useState, type FormEvent } from 'react';
import { api, useApi } from '../../../api/client.ts';
import type { Principal, PrincipalEvent, Subject } from '../../../api/types.ts';
import { useSession } from '../../../app/context.ts';
import type { Role } from '../../../app/menu.ts';
import { Dialog } from '../../../components/Dialog.tsx';
import { Async, Badge, ErrorBanner, Notice, PageHeader } from '../../../components/States.tsx';
import { dateTime } from '../../../lib/format.ts';

const ROLES: Role[] = ['reader', 'user', 'admin'];
const ROLE_TEXT: Record<Role, string> = { reader: 'reader — view one subject', user: 'user — view and edit one subject', admin: 'admin — everything, all subjects' };

export default function Access() {
  const session = useSession();
  const principals = useApi<{ items: Principal[] }>('/api/admin/access/principals', { include_disabled: true }, false);
  const [eventsFor, setEventsFor] = useState<number | null>(null);
  const [eventsKey, setEventsKey] = useState(0);
  const [editing, setEditing] = useState<Principal | null>(null);
  const [message, setMessage] = useState<string | null>(null);
  const changed = (text: string) => { setMessage(text); principals.reload(); setEventsKey(value => value + 1); };
  return <div className="page">
    <PageHeader eyebrow="Admin" title="Access" subtitle="Who can sign in with Google, their role and subject; and the household's subjects."/>
    <Notice>The local administrator always has full access and is not listed. Disabling keeps the principal and its audit trail; nothing is deleted.</Notice>
    {message && <Notice tone="success">{message}</Notice>}
    <section className="card">
      <h2>Google accounts</h2>
      <Async state={principals} empty={data => !data.items.length} emptyTitle="No Google accounts have access yet.">{data =>
        <div className="table-scroll"><table className="data-table">
          <thead><tr><th>Account</th><th>Role</th><th>Subject</th><th>Status</th><th>Changed</th><th><span className="visually-hidden">Actions</span></th></tr></thead>
          <tbody>{data.items.map(item => <tr key={item.id} className={item.enabled ? '' : 'disabled-row'}>
            <td>{item.identity}</td><td><Badge tone={item.role === 'admin' ? 'bad' : item.role === 'user' ? 'info' : 'neutral'}>{item.role}</Badge></td>
            <td>{item.subject_key ?? 'all'}</td><td>{item.enabled ? <Badge tone="good">enabled</Badge> : <Badge>disabled</Badge>}</td>
            <td>{dateTime(item.updated_at)}<br/><small className="muted">{item.updated_by}</small></td>
            <td><div className="actions"><button type="button" className="button small" onClick={() => { setMessage(null); setEditing(item); }}>Edit</button>
              <button type="button" className="button small" onClick={() => setEventsFor(item.id)}>History</button></div></td>
          </tr>)}</tbody>
        </table></div>}</Async>
      <h3>Grant access</h3>
      <GrantForm subjects={session.subjects} onDone={identity => changed(`Access granted to ${identity}.`)}/>
    </section>
    <Events key={`${eventsFor}-${eventsKey}`} principal={eventsFor} onAll={() => setEventsFor(null)}/>
    <Subjects/>
    <Dialog title={editing ? `Change ${editing.identity}` : 'Change access'} open={editing !== null} onClose={() => setEditing(null)}>
      {editing && <EditPrincipal principal={editing} subjects={session.subjects} onDone={text => { setEditing(null); changed(text); }} onCancel={() => setEditing(null)}/>}
    </Dialog>
  </div>;
}

function GrantForm({ subjects, onDone }: { subjects: Subject[]; onDone: (identity: string) => void }) {
  const [identity, setIdentity] = useState('');
  const [role, setRole] = useState<Role>('reader');
  const [subject, setSubject] = useState(subjects.find(item => item.is_default)?.subject_key ?? subjects[0]?.subject_key ?? '');
  const [error, setError] = useState<unknown>(null);
  const [busy, setBusy] = useState(false);
  const submit = async (event: FormEvent) => {
    event.preventDefault();
    setBusy(true); setError(null);
    try {
      await api.post('/api/admin/access/principals', { auth_method: 'google', identity: identity.trim().toLowerCase(), role,
        subject_key: role === 'admin' ? null : subject }, undefined, { subject: false });
      onDone(identity.trim().toLowerCase());
      setIdentity('');
    } catch (caught) { setError(caught); } finally { setBusy(false); }
  };
  return <form className="form-grid" onSubmit={submit}>
    <label>Google account (verified email)<input type="email" required minLength={3} maxLength={254} value={identity} onChange={event => setIdentity(event.target.value)} autoComplete="off"/></label>
    <label>Role<select value={role} onChange={event => setRole(event.target.value as Role)}>{ROLES.map(item => <option key={item} value={item}>{ROLE_TEXT[item]}</option>)}</select></label>
    {role !== 'admin' && <label>Subject<select required value={subject} onChange={event => setSubject(event.target.value)}>
      {subjects.map(item => <option key={item.subject_key} value={item.subject_key}>{item.display_name} ({item.subject_key})</option>)}</select></label>}
    <div className="form-actions"><button type="submit" className="button primary" disabled={busy}>{busy ? 'Granting…' : 'Grant access'}</button></div>
    {error !== null && <div className="span-2"><ErrorBanner error={error} title="Not granted."/></div>}
  </form>;
}

function EditPrincipal({ principal, subjects, onDone, onCancel }: { principal: Principal; subjects: Subject[]; onDone: (text: string) => void; onCancel: () => void }) {
  const [role, setRole] = useState<Role>(principal.role);
  const [subject, setSubject] = useState(principal.subject_key ?? subjects.find(item => item.is_default)?.subject_key ?? '');
  const [enabled, setEnabled] = useState(principal.enabled);
  const [error, setError] = useState<unknown>(null);
  const [busy, setBusy] = useState(false);
  const submit = async (event: FormEvent) => {
    event.preventDefault();
    const body: Record<string, unknown> = {};
    if (role !== principal.role) body.role = role;
    if (role !== 'admin' && subject !== principal.subject_key) body.subject_key = subject;
    if (enabled !== principal.enabled) body.enabled = enabled;
    if (!Object.keys(body).length) { onCancel(); return; }
    setBusy(true); setError(null);
    try {
      await api.patch(`/api/admin/access/principals/${principal.id}`, body);
      onDone(`${principal.identity} updated.`);
    } catch (caught) { setError(caught); } finally { setBusy(false); }
  };
  return <form className="form-grid single" onSubmit={submit}>
    <label>Role<select value={role} onChange={event => setRole(event.target.value as Role)}>{ROLES.map(item => <option key={item} value={item}>{ROLE_TEXT[item]}</option>)}</select></label>
    {role !== 'admin' ? <label>Subject<select value={subject} onChange={event => setSubject(event.target.value)}>
      {subjects.map(item => <option key={item.subject_key} value={item.subject_key}>{item.display_name} ({item.subject_key})</option>)}</select></label>
      : <p className="hint">Admins see every subject.</p>}
    <label className="check"><input type="checkbox" checked={enabled} onChange={event => setEnabled(event.target.checked)}/> Enabled (can sign in)</label>
    {error !== null && <ErrorBanner error={error} title="Not changed."/>}
    <div className="form-actions"><button type="button" className="button" onClick={onCancel}>Cancel</button>
      <button type="submit" className="button primary" disabled={busy}>{busy ? 'Saving…' : 'Save'}</button></div>
  </form>;
}

function Events({ principal, onAll }: { principal: number | null; onAll: () => void }) {
  const [before, setBefore] = useState<number | null>(null);
  const events = useApi<{ items: PrincipalEvent[]; next_cursor: number | null }>('/api/admin/access/events', { principal, before, limit: 25 }, false);
  return <section className="card">
    <div className="detail-heading"><h2>Access audit{principal !== null ? ` · principal ${principal}` : ''}</h2>
      {principal !== null && <button type="button" className="button small" onClick={onAll}>Show all</button>}</div>
    <Async state={events} empty={data => !data.items.length} emptyTitle="No access changes recorded.">{data => <>
      <div className="table-scroll"><table className="data-table compact">
        <thead><tr><th>When</th><th>Account</th><th>Event</th><th>Role</th><th>Subject</th><th>Enabled</th><th>By</th></tr></thead>
        <tbody>{data.items.map(item => <tr key={item.id}><td>{dateTime(item.created_at)}</td><td>{item.identity}</td><td>{item.event}</td>
          <td>{item.role}</td><td>{item.subject_key ?? 'all'}</td><td>{item.enabled ? 'yes' : 'no'}</td><td>{item.actor}</td></tr>)}</tbody>
      </table></div>
      <div className="pagination"><span/><div>{before !== null && <button type="button" className="button small" onClick={() => setBefore(null)}>Newest</button>}
        {data.next_cursor !== null && <button type="button" className="button small" onClick={() => setBefore(data.next_cursor)}>Older</button>}</div></div>
    </>}</Async>
  </section>;
}

function Subjects() {
  const session = useSession();
  const [editing, setEditing] = useState<Subject | null>(null);
  const [error, setError] = useState<unknown>(null);
  const [message, setMessage] = useState<string | null>(null);
  const run = async (action: () => Promise<unknown>, text: string) => {
    setError(null); setMessage(null);
    try { await action(); setMessage(text); session.refreshMe(); return true; } catch (caught) { setError(caught); return false; }
  };
  return <section className="card">
    <h2>Subjects</h2>
    {message && <Notice tone="success">{message}</Notice>}
    {error !== null && <ErrorBanner error={error} title="Not changed."/>}
    {session.subjects.length ? <div className="table-scroll"><table className="data-table">
      <thead><tr><th>Subject</th><th>Key</th><th>Home time zone</th><th>Default</th><th><span className="visually-hidden">Actions</span></th></tr></thead>
      <tbody>{session.subjects.map(item => <tr key={item.subject_key}><td>{item.display_name}</td><td><code>{item.subject_key}</code></td><td>{item.home_timezone}</td>
        <td>{item.is_default ? <Badge tone="good">default</Badge> : <button type="button" className="button small"
          onClick={() => void run(() => api.post(`/api/admin/subjects/${item.subject_key}/default`, {}, undefined, { subject: false }), `${item.display_name} is now the default subject.`)}>Make default</button>}</td>
        <td><button type="button" className="button small" onClick={() => setEditing(item)}>Edit</button></td></tr>)}</tbody>
    </table></div> : <p className="muted">No subjects yet.</p>}
    <h3>Add a subject</h3>
    <CreateSubject onCreate={(body, text) => run(() => api.post('/api/admin/subjects', body, undefined, { subject: false }), text)}/>
    <Dialog title={editing ? `Edit ${editing.display_name}` : 'Edit subject'} open={editing !== null} onClose={() => setEditing(null)}>
      {editing && <EditSubject subject={editing} onSave={async (body, text) => { if (await run(() => api.patch(`/api/admin/subjects/${editing.subject_key}`, body), text)) setEditing(null); }}
        onCancel={() => setEditing(null)}/>}
    </Dialog>
  </section>;
}

function CreateSubject({ onCreate }: { onCreate: (body: Record<string, string>, text: string) => Promise<boolean> }) {
  const [key, setKey] = useState('');
  const [name, setName] = useState('');
  const [zone, setZone] = useState(Intl.DateTimeFormat().resolvedOptions().timeZone || 'UTC');
  return <form className="form-grid" onSubmit={async event => { event.preventDefault();
    if (await onCreate({ subject_key: key.trim(), display_name: name.trim(), home_timezone: zone.trim() }, `Subject ${name.trim()} created.`)) { setKey(''); setName(''); } }}>
    <label>Key (lower case, digits, - and _)<input required pattern="[a-z0-9][a-z0-9_\-]{0,62}" maxLength={63} value={key} onChange={event => setKey(event.target.value)}/></label>
    <label>Display name<input required maxLength={200} value={name} onChange={event => setName(event.target.value)}/></label>
    <label>Home time zone<input required maxLength={64} value={zone} onChange={event => setZone(event.target.value)}/></label>
    <div className="form-actions"><button type="submit" className="button primary">Create subject</button></div>
  </form>;
}

function EditSubject({ subject, onSave, onCancel }: { subject: Subject; onSave: (body: Record<string, string>, text: string) => Promise<void>; onCancel: () => void }) {
  const [name, setName] = useState(subject.display_name);
  const [zone, setZone] = useState(subject.home_timezone);
  return <form className="form-grid single" onSubmit={event => { event.preventDefault();
    const body: Record<string, string> = {};
    if (name.trim() !== subject.display_name) body.display_name = name.trim();
    if (zone.trim() !== subject.home_timezone) body.home_timezone = zone.trim();
    if (!Object.keys(body).length) { onCancel(); return; }
    void onSave(body, `${name.trim()} updated.${body.home_timezone ? ' Run a wellbeing refresh for the new time zone.' : ''}`); }}>
    <label>Display name<input required maxLength={200} value={name} onChange={event => setName(event.target.value)}/></label>
    <label>Home time zone<input required maxLength={64} value={zone} onChange={event => setZone(event.target.value)}/></label>
    <div className="form-actions"><button type="button" className="button" onClick={onCancel}>Cancel</button><button type="submit" className="button primary">Save</button></div>
  </form>;
}
