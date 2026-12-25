// Admin › Device sync: the address phones upload to (PulsHealth, Apple Health), the types new
// pairing codes ask for, and
// one connection per phone. Creating a connection or a new token shows the pairing code once
// (QR for the app's Scan Pairing Code, a link that opens the app, and the values to copy); the
// token is never shown again because only its hash is stored. Connections are revoked, never
// deleted.

import { useEffect, useState, type FormEvent } from 'react';
import { api, useApi } from '../../../api/client.ts';
import type { DeviceConnection, DevicePairing, DeviceSyncOverview, DeviceSyncTier, Subject } from '../../../api/types.ts';
import { useSession } from '../../../app/context.ts';
import { Dialog } from '../../../components/Dialog.tsx';
import { Async, Badge, ErrorBanner, Notice, PageHeader } from '../../../components/States.tsx';
import { dateTime } from '../../../lib/format.ts';

const TIER_TEXT: Record<DeviceSyncTier, string> = {
  free: 'Five types (PulsHealth without Pro)',
  full: 'Every type used here (PulsHealth Pro)',
};

export function shortType(identifier: string): string {
  return identifier.replace(/^HK(Quantity|Category|Workout|DataType|Correlation)?TypeIdentifier/, '') || identifier;
}

export default function DeviceSync() {
  const session = useSession();
  const overview = useApi<DeviceSyncOverview>('/api/admin/device-sync', {}, false);
  const [pairing, setPairing] = useState<DevicePairing | null>(null);
  const [revoking, setRevoking] = useState<DeviceConnection | null>(null);
  const [typesOf, setTypesOf] = useState<DeviceConnection | null>(null);
  const [message, setMessage] = useState<string | null>(null);
  const [error, setError] = useState<unknown>(null);
  const subjectName = (key: string) => session.subjects.find(item => item.subject_key === key)?.display_name ?? key;

  const newToken = async (connection: DeviceConnection) => {
    setError(null); setMessage(null);
    try {
      setPairing(await api.post<DevicePairing>(`/api/admin/device-sync/connections/${connection.id}/token`, {}, undefined, { subject: false }));
      overview.reload();
    } catch (caught) { setError(caught); }
  };

  return <div className="page">
    <PageHeader eyebrow="Admin" title="Device sync"
      subtitle="Apple Health data from the household's iPhones, uploaded by the PulsHealth app to this server."/>
    <Notice>Each phone gets its own connection: a user ID and a token, handed to the app as a pairing code. The token is shown
      once, when the connection is created or given a new token; only its fingerprint is stored. Received data is kept as sent
      and is not yet shown in the charts.</Notice>
    {message && <Notice tone="success">{message}</Notice>}
    {error !== null && <ErrorBanner error={error} title="Not changed."/>}
    <Async state={overview}>{data => <>
      <SettingsCard data={data} onSaved={() => { setMessage('Settings saved.'); overview.reload(); }}/>
      <section className="card">
        <h2>Phones</h2>
        {data.connections.length ? <div className="table-scroll"><table className="data-table">
          <thead><tr><th>Phone</th><th>Subject</th><th>Token</th><th>Last upload</th><th>Received</th><th>Status</th>
            <th><span className="visually-hidden">Actions</span></th></tr></thead>
          <tbody>{data.connections.map(item => <tr key={item.id} className={item.revoked_at ? 'disabled-row' : ''}>
            <td>{item.label}<br/><small className="muted"><code>{item.user_id}</code></small></td>
            <td>{subjectName(item.subject_key)}</td>
            <td><code>…{item.token_hint}</code><br/><small className="muted">{dateTime(item.token_created_at)}</small></td>
            <td>{item.last_batch_at ? dateTime(item.last_batch_at) : <span className="muted">none yet</span>}
              {item.last_seen_at && <><br/><small className="muted">seen {dateTime(item.last_seen_at)}</small></>}</td>
            <td>{item.batches ?? 0} batches<br/><small className="muted">{(item.samples ?? 0).toLocaleString()} samples</small>
              <br/><small className="muted">{importText(item)}</small></td>
            <td>{item.revoked_at ? <Badge>revoked</Badge> : <Badge tone="good">active</Badge>}</td>
            <td><div className="actions">
              <button type="button" className="button small" onClick={() => setTypesOf(item)}>Types</button>
              {!item.revoked_at && <>
                <button type="button" className="button small" disabled={!data.settings} onClick={() => void newToken(item)}>New token</button>
                <button type="button" className="button small danger-outline" onClick={() => setRevoking(item)}>Revoke</button>
              </>}
            </div></td>
          </tr>)}</tbody>
        </table></div> : <p className="muted">No phones connected yet.</p>}
        <h3>Connect a phone</h3>
        {data.settings ? <AddPhone subjects={session.subjects} onCreated={result => { setPairing(result); overview.reload(); }}/>
          : <p className="hint">Save the server address above first; the pairing code carries it.</p>}
      </section>
    </>}</Async>
    <Dialog title="Pair the phone" open={pairing !== null} onClose={() => setPairing(null)} wide>
      {pairing && <PairingCode pairing={pairing} onDone={() => setPairing(null)}/>}
    </Dialog>
    <Dialog title={revoking ? `Revoke ${revoking.label}` : 'Revoke'} open={revoking !== null} onClose={() => setRevoking(null)}>
      {revoking && <Revoke connection={revoking} onCancel={() => setRevoking(null)}
        onDone={() => { setMessage(`${revoking.label} revoked.`); setRevoking(null); overview.reload(); }}/>}
    </Dialog>
    <Dialog title={typesOf ? `Received from ${typesOf.label}` : 'Received types'} open={typesOf !== null} onClose={() => setTypesOf(null)}>
      {typesOf && <ReceivedTypes connection={typesOf}/>}
    </Dialog>
  </div>;
}

function SettingsCard({ data, onSaved }: { data: DeviceSyncOverview; onSaved: () => void }) {
  const [url, setUrl] = useState(data.settings?.public_url ?? '');
  const [tier, setTier] = useState<DeviceSyncTier>(data.settings?.tier ?? 'free');
  const [error, setError] = useState<unknown>(null);
  const [busy, setBusy] = useState(false);
  const submit = async (event: FormEvent) => {
    event.preventDefault();
    setBusy(true); setError(null);
    try {
      await api.put('/api/admin/device-sync/settings', { public_url: url.trim(), tier });
      onSaved();
    } catch (caught) { setError(caught); } finally { setBusy(false); }
  };
  return <section className="card">
    <h2>Server</h2>
    <form className="form-grid" onSubmit={submit}>
      <label>Address phones upload to<input type="url" required minLength={8} maxLength={300} value={url}
        placeholder="https://host.tailnet.ts.net:8445" onChange={event => setUrl(event.target.value)} autoComplete="off"/></label>
      <label>Types in new pairing codes<select value={tier} onChange={event => setTier(event.target.value as DeviceSyncTier)}>
        {(['free', 'full'] as const).map(item => <option key={item} value={item}>{TIER_TEXT[item]}</option>)}</select></label>
      <p className="hint span-2">New pairing codes ask for: {data.tiers[tier].map(shortType).join(', ')}. This limits nothing: paired
        phones send what is selected in PulsHealth, and everything they send is accepted.</p>
      <div className="form-actions"><button type="submit" className="button primary" disabled={busy}>{busy ? 'Saving…' : 'Save'}</button></div>
      {error !== null && <div className="span-2"><ErrorBanner error={error} title="Not saved."/></div>}
    </form>
    {data.settings && <p className="muted"><small>Saved {dateTime(data.settings.updated_at)} by {data.settings.updated_by}</small></p>}
  </section>;
}

function AddPhone({ subjects, onCreated }: { subjects: Subject[]; onCreated: (result: DevicePairing) => void }) {
  const [subject, setSubject] = useState(subjects.find(item => item.is_default)?.subject_key ?? subjects[0]?.subject_key ?? '');
  const [label, setLabel] = useState('iPhone');
  const [error, setError] = useState<unknown>(null);
  const [busy, setBusy] = useState(false);
  const submit = async (event: FormEvent) => {
    event.preventDefault();
    setBusy(true); setError(null);
    try {
      onCreated(await api.post<DevicePairing>('/api/admin/device-sync/connections', { subject_key: subject, label: label.trim() },
        undefined, { subject: false }));
    } catch (caught) { setError(caught); } finally { setBusy(false); }
  };
  return <form className="form-grid" onSubmit={submit}>
    <label>Subject (whose data the phone sends)<select required value={subject} onChange={event => setSubject(event.target.value)}>
      {subjects.map(item => <option key={item.subject_key} value={item.subject_key}>{item.display_name} ({item.subject_key})</option>)}</select></label>
    <label>Phone name<input required maxLength={100} value={label} onChange={event => setLabel(event.target.value)}/></label>
    <div className="form-actions"><button type="submit" className="button primary" disabled={busy}>{busy ? 'Creating…' : 'Create connection'}</button></div>
    {error !== null && <div className="span-2"><ErrorBanner error={error} title="Not created."/></div>}
  </form>;
}

function CopyValue({ label, value }: { label: string; value: string }) {
  const [copied, setCopied] = useState(false);
  const copy = async () => {
    try { await navigator.clipboard.writeText(value); setCopied(true); window.setTimeout(() => setCopied(false), 2000); } catch { setCopied(false); }
  };
  return <div className="copy-value"><span className="muted">{label}</span><code>{value}</code>
    <button type="button" className="button small" onClick={() => void copy()}>{copied ? 'Copied' : 'Copy'}</button></div>;
}

/** Import state of a phone's batches into wellbeing data (the worker imports when idle). */
export function importText(item: DeviceConnection): string {
  const batches = item.batches ?? 0;
  const imported = item.imported ?? 0;
  const failed = item.failed ?? 0;
  if (!batches) return 'nothing to import';
  const waiting = batches - imported - failed;
  return [`${imported} imported`, waiting ? `${waiting} waiting` : '', failed ? `${failed} not importable` : '']
    .filter(Boolean).join(', ');
}

// The QR code arrives as SVG markup; shown as an <img> from a blob: URL (allowed by the
// Content-Security-Policy, unlike data: URLs), so the SVG never becomes part of the page.
function QrImage({ svg }: { svg: string }) {
  const [url, setUrl] = useState<string | null>(null);
  useEffect(() => {
    const objectUrl = URL.createObjectURL(new Blob([svg], { type: 'image/svg+xml' }));
    setUrl(objectUrl);
    return () => URL.revokeObjectURL(objectUrl);
  }, [svg]);
  return url ? <img className="pairing-qr" src={url} alt="PulsHealth pairing code"/> : null;
}

function PairingCode({ pairing, onDone }: { pairing: DevicePairing; onDone: () => void }) {
  return <div className="pairing">
    <Notice tone="warning">This token is shown only now. Pair the phone before closing; if it gets lost, make a new token.</Notice>
    <div className="pairing-grid">
      <QrImage svg={pairing.qr_svg}/>
      <ol>
        <li>On the iPhone, connect to the tailnet (Tailscale).</li>
        <li>In PulsHealth: Connections › Add a connection › your own server › <strong>Scan Pairing Code</strong>, and scan this code.
          On the iPhone itself, tap <a href={pairing.pairing_code}>Open in PulsHealth</a> instead.</li>
        <li>Check the types on the review screen, then Continue and allow Health access.</li>
      </ol>
    </div>
    <details><summary>Values for manual entry</summary>
      <CopyValue label="Server URL" value={pairing.public_url}/>
      <CopyValue label="Token" value={pairing.token}/>
      <CopyValue label="User ID" value={pairing.user_id}/>
    </details>
    <div className="form-actions"><button type="button" className="button primary" onClick={onDone}>Done</button></div>
  </div>;
}

function Revoke({ connection, onDone, onCancel }: { connection: DeviceConnection; onDone: () => void; onCancel: () => void }) {
  const [error, setError] = useState<unknown>(null);
  const [busy, setBusy] = useState(false);
  const revoke = async () => {
    setBusy(true); setError(null);
    try {
      await api.post(`/api/admin/device-sync/connections/${connection.id}/revoke`, {}, undefined, { subject: false });
      onDone();
    } catch (caught) { setError(caught); } finally { setBusy(false); }
  };
  return <div>
    <p>The phone's uploads are refused from now on. Data already received stays. To connect the phone again, create a new connection.</p>
    {error !== null && <ErrorBanner error={error} title="Not revoked."/>}
    <div className="form-actions"><button type="button" className="button" onClick={onCancel}>Cancel</button>
      <button type="button" className="button danger" disabled={busy} onClick={() => void revoke()}>{busy ? 'Revoking…' : 'Revoke'}</button></div>
  </div>;
}

function ReceivedTypes({ connection }: { connection: DeviceConnection }) {
  const types = useApi<{ types: Record<string, number> }>(`/api/admin/device-sync/connections/${connection.id}/types`, {}, false);
  return <Async state={types} empty={data => !Object.keys(data.types).length} emptyTitle="Nothing received yet.">{data =>
    <table className="data-table compact"><thead><tr><th>Type</th><th>Samples</th></tr></thead>
      <tbody>{Object.entries(data.types).map(([type, count]) => <tr key={type}><td title={type}>{shortType(type)}</td>
        <td>{count.toLocaleString()}</td></tr>)}</tbody></table>}</Async>;
}
