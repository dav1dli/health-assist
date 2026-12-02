// Clinical › Intake › one upload: the original and its extracted page text on the left; on
// the right the latest draft with its source quotes and every action of the process — ask the
// agent to draft or revise, write or correct it yourself, accept / reject / defer the exact
// revision shown, or file the text as unverified. Refreshes itself while work is running.

import { useEffect, useState, type FormEvent } from 'react';
import { ArrowLeft } from 'lucide-react';
import { api, apiUrl, useApi } from '../../../api/client.ts';
import type { IntakeDetail as Detail, IntakePages } from '../../../api/types.ts';
import { useSession } from '../../../app/context.ts';
import { Link } from '../../../app/router.tsx';
import { Dialog } from '../../../components/Dialog.tsx';
import { Async, Badge, ErrorBanner, Notice, PageHeader } from '../../../components/States.tsx';
import { OriginalViewer } from '../../../components/Viewers.tsx';
import { dateTime, plural, shortHash } from '../../../lib/format.ts';
import { formatDay } from '../../../lib/time.ts';
import { ProposalForm, emptyProposal } from './ProposalForm.tsx';
import { ProposalView, authorLabel, normalized } from './ProposalView.tsx';

const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
const FAILURES: Record<string, string> = {
  unsupported_file: 'The file type is not supported.', encrypted_pdf: 'The PDF is password-protected.',
  too_many_pages: 'The document has more than 30 pages.', unreadable: 'No readable text was found (try a sharper scan or photo).',
  too_much_text: 'A page holds too much text.', extraction_error: 'Reading the text failed.',
  needs_clearer_original: 'The agent needs a clearer original.', not_a_medical_document: 'The agent found no medical content.',
  too_many_attempts: 'The agent did not finish after three attempts.', upload_changed: 'The upload changed meanwhile.',
};
const EVENTS: Record<string, string> = {
  uploaded: 'uploaded', extracted: 'text read', extraction_failed: 'text not readable', extraction_retried: 'reading retried',
  draft_requested: 'draft requested', draft_cancelled: 'draft request withdrawn', draft_claimed: 'agent started drafting',
  draft_failed: 'draft failed', proposed: 'revision saved', decided: 'decision', filed_unverified: 'filed as unverified',
  discarded: 'discarded', reopened: 'reopened', transcribed: 'text read from the image / corrected',
};

export default function IntakeDetail({ params }: { params: Record<string, string> }) {
  const valid = UUID.test(params.id);
  const detail = useApi<Detail>(valid ? `/api/intake/documents/${params.id}` : null);
  return <div className="page">
    <Link to="/clinical/intake" className="back-link"><ArrowLeft size={15} aria-hidden/> Intake</Link>
    {!valid ? <ErrorBanner error={new Error('This is not an upload address.')}/> :
      <Async state={detail} loadingLabel="Loading the upload…">{data => <Body data={data} reload={detail.reload}/>}</Async>}
  </div>;
}

function useAutoReload(active: boolean, reload: () => void) {
  useEffect(() => {
    if (!active) return;
    const timer = setInterval(reload, 4000);
    return () => clearInterval(timer);
  }, [active, reload]);
}

function Body({ data, reload }: { data: Detail; reload: () => void }) {
  const session = useSession();
  const openRequest = data.draft_requests?.find(item => item.status === 'requested' || item.status === 'claimed') ?? null;
  useAutoReload(data.status === 'extracting' || !!openRequest, reload);
  const header = <PageHeader eyebrow="Intake upload" title={data.filename} subtitle={<>{data.media_type} · {data.bytes.toLocaleString('en-GB')} bytes
    {data.page_count ? ` · ${plural(data.page_count, 'page')}` : ''} · received {dateTime(data.received_at)}</>}/>;

  if (data.status) {  // not extracted (yet), or discarded before
    return <>{header}
      {data.status === 'discarded' ? <Discarded data={data} reload={reload}/>
        : data.status === 'extracting' ? <Notice>Reading the text of this document… This page updates by itself.</Notice> : <>
        <ErrorBanner error={new Error(FAILURES[data.failure_code ?? ''] ?? 'Reading the text failed.')} title="The text could not be read."/>
        {session.canWrite && <div className="intake-actions">
          <Action label="Try again" path={`/api/intake/documents/${data.document_id}/retry-extraction`} body={{}} onDone={reload}/>
          <DiscardButton data={data} onDone={reload}/></div>}
      </>}
      <History data={data}/>
    </>;
  }
  return <>{header}
    {data.discarded && <Discarded data={data} reload={reload}/>}
    <div className="split intake-review">
      <Sources data={data} reload={reload}/>
      <section className="card pane" aria-labelledby="review-title"><Review data={data} openRequest={openRequest} reload={reload}/></section>
    </div>
    <History data={data}/>
  </>;
}

function Sources({ data, reload }: { data: Detail; reload: () => void }) {
  const session = useSession();
  const pages = useApi<IntakePages>(`/api/intake/documents/${data.document_id}/pages`, { v: data.transcription?.version ?? 0 });
  const [chosen, setTab] = useState<'image' | 'ocr' | 'original' | null>(null);
  const [editing, setEditing] = useState(false);
  const hasTranscription = !!data.transcription;
  const tab = chosen ?? (hasTranscription ? 'image' : 'ocr');
  const tabs: [typeof tab, string][] = [['image', 'Read from image'], ['ocr', 'OCR text'], ['original', 'Original']];
  return <section className="card pane" aria-label="Document">
    <div className="tabs small" role="tablist">
      {tabs.map(([key, label]) => <button key={key} type="button" role="tab" aria-selected={tab === key}
        className={`tab${tab === key ? ' active' : ''}`} onClick={() => { setTab(key); setEditing(false); }}>{label}</button>)}
    </div>
    {tab === 'original' ? <OriginalViewer src={apiUrl(`/api/intake/documents/${data.document_id}/original`)} mediaType={data.media_type} filename={data.filename}/>
      : <Async state={pages} loadingLabel="Loading the text…">{text => tab === 'ocr' ? <div className="page-text">
        <p className="hint">Machine-read on this server ({text.extraction_method.replace(/_/g, ' ')}); often wrong on forms. Compare with the original.</p>
        {text.pages.map((page, index) => <section key={index}><h3>Page {index + 1}</h3><pre className="source-text">{page}</pre></section>)}
      </div> : editing ? <TranscriptionEditor data={data} text={text} onDone={() => { setEditing(false); reload(); }} onCancel={() => setEditing(false)}/>
        : <div className="page-text">
        {text.transcription ? <p className="hint">Version {text.transcription.version}: {text.transcription.source === 'model_image'
          ? `read from the page image by ${text.transcription.model ?? 'the agent\'s model'}` : `written by ${text.transcription.actor}`}, {dateTime(text.transcription.created_at)}.
          Check it against the original; correct it if something is misread.</p>
          : <p className="muted">Nothing read from the image yet. Ask the agent to draft (it reads the page images first), or write the text yourself.</p>}
        {session.canWrite && !data.accepted && !data.discarded && <p><button type="button" className="button small" onClick={() => setEditing(true)}>
          {text.transcription ? 'Correct the text' : 'Write the text'}</button></p>}
        {text.transcription?.pages.map((page, index) => <section key={index}><h3>Page {index + 1}</h3><pre className="source-text">{page}</pre></section>)}
      </div>}</Async>}
  </section>;
}

function TranscriptionEditor({ data, text, onDone, onCancel }: { data: Detail; text: IntakePages; onDone: () => void; onCancel: () => void }) {
  const [pages, setPages] = useState<string[]>(() => text.transcription?.pages ?? text.pages);
  return <Submit label="Save as a new version" path={`/api/intake/documents/${data.document_id}/transcriptions`}
    body={() => ({ expected_source: data.source_sha256, expected_version: text.transcription?.version ?? null, pages })} onDone={onDone}>
    <p className="hint">Write each page exactly as printed or written, compared with the original. {text.transcription ? '' : 'It starts from the OCR text.'}
      A draft quoting an earlier version cannot be accepted afterwards; write or request a new revision.</p>
    {pages.map((page, index) => <label key={index}>Page {index + 1}<textarea className="source-text" rows={Math.min(30, Math.max(6, page.split('\n').length + 1))}
      maxLength={30000} value={page} onChange={event => setPages(current => current.map((item, i) => i === index ? event.target.value : item))}/></label>)}
    <button type="button" className="button" onClick={onCancel}>Cancel</button>
  </Submit>;
}

function Review({ data, openRequest, reload }: { data: Detail; openRequest: Detail['draft_requests'][number] | null; reload: () => void }) {
  const session = useSession();
  const [editing, setEditing] = useState(false);
  const pages = useApi<IntakePages>(editing ? `/api/intake/documents/${data.document_id}/pages` : null,
    { v: data.transcription?.version ?? 0 });
  const proposal = data.proposal;
  const accepted = !!data.accepted;
  const lastRequest = data.draft_requests?.[data.draft_requests.length - 1];
  const latestDecision = proposal ? data.decisions.filter(item => item.revision === proposal.revision).at(-1) : undefined;

  if (editing) {
    return <><h2 id="review-title">{proposal ? `Correct revision ${proposal.revision}` : 'Write the draft'}</h2>
      <Async state={pages} loadingLabel="Loading the text…">{text => <ProposalForm documentId={data.document_id} source={data.source_sha256}
        baseRevision={proposal?.revision ?? null} initial={proposal ? normalized(proposal.payload) : emptyProposal(data.filename)}
        layers={{ ocr: text.pages, transcription: text.transcription?.pages ?? null }}
        onSaved={() => { setEditing(false); reload(); }} onCancel={() => setEditing(false)}/>}</Async></>;
  }
  return <>
    <h2 id="review-title">{proposal ? `Draft, revision ${proposal.revision}` : 'Draft'}</h2>
    {accepted && <Notice tone="success">Accepted (revision {data.accepted!.revision}) and filed.
      {data.filed_document && <> <Link to={`/clinical/documents/${data.filed_document.id}`}>Open the filed document</Link>.</>}</Notice>}
    {!accepted && data.filed_document && <Notice>Filed as an unverified document. <Link to={`/clinical/documents/${data.filed_document.id}`}>Open it</Link>.
      You can still draft, review and accept it; acceptance replaces the unverified text.</Notice>}
    {openRequest && <Notice>{openRequest.status === 'claimed' ? 'The agent is drafting' : 'Waiting for the agent to draft'}
      {openRequest.base_revision ? ` a revision of revision ${openRequest.base_revision}` : ''}{openRequest.note ? <> — your note: <q>{openRequest.note}</q></> : ''}.
      This page updates by itself.
      {session.canWrite && <> <Action label="Withdraw request" small path={`/api/intake/draft-requests/${openRequest.id}/cancel`} body={{}} onDone={reload}/></>}</Notice>}
    {!openRequest && lastRequest?.status === 'failed' && (!proposal || lastRequest.base_revision === proposal.revision) &&
      <ErrorBanner error={new Error(FAILURES[lastRequest.failure_code ?? ''] ?? 'The draft failed.')} title="The agent could not draft this document."/>}

    {proposal && !accepted && <TelegramChoice data={data} reload={reload}/>}
    {proposal ? <>
      <p className="hint">{authorLabel(proposal.payload.extraction_model)} · {dateTime(proposal.created_at)} · {shortHash(proposal.sha256)}{' '}
        <Badge tone={proposal.hash_verified ? 'good' : 'bad'}>{proposal.hash_verified ? 'unchanged since saved' : 'integrity check failed'}</Badge>
        {latestDecision && <> <Badge tone={latestDecision.decision === 'accept' ? 'good' : latestDecision.decision === 'reject' ? 'bad' : 'warn'}>
          {latestDecision.decision === 'defer' ? 'deferred' : `${latestDecision.decision}ed`} by {latestDecision.reviewer}</Badge></>}</p>
      {staleTranscription(data) && <Notice tone="warning">The text read from the image was corrected after this revision
        (now version {data.transcription?.version}). This revision cannot be accepted: correct it yourself or ask the agent to revise.</Notice>}
      <ProposalView proposal={proposal.payload}/>
    </> : !openRequest && <p className="muted">No draft yet. Ask the agent to draft one, write it yourself, or file the text without structured facts.</p>}

    {session.canWrite && !accepted && !data.discarded && <Actions data={data} openRequest={!!openRequest} onEdit={() => setEditing(true)} reload={reload}
      rejected={latestDecision?.decision === 'reject' || latestDecision?.decision === 'correct'}/>}

    {data.decisions.length > 0 && <><h3>Decisions</h3>
      <table className="data-table compact"><thead><tr><th>Decision</th><th>Revision</th><th>By</th><th>When</th><th>Reason</th></tr></thead>
        <tbody>{data.decisions.map(item => <tr key={item.id}><td><Badge tone={item.decision === 'accept' ? 'good' : item.decision === 'reject' ? 'bad' : 'warn'}>{item.decision}</Badge></td>
          <td>{item.revision}</td><td>{item.reviewer}</td><td>{dateTime(item.decided_at)}</td><td className="wrap">{item.reason}</td></tr>)}</tbody></table></>}
    {data.review_intents.length > 0 && <><h3>Choices made in Telegram</h3><ul>{data.review_intents.map((item, index) =>
      <li key={index}>{item.choice} for revision {item.revision} by {item.acts_as ?? `Telegram user ${item.telegram_user_id}`} · {dateTime(item.created_at)}</li>)}</ul></>}
  </>;
}

type Dialogs = null | 'draft' | 'revise' | 'accept' | 'reject' | 'defer' | 'file' | 'table';

function Actions({ data, openRequest, rejected, onEdit, reload }: {
  data: Detail; openRequest: boolean; rejected: boolean; onEdit: () => void; reload: () => void;
}) {
  const [dialog, setDialog] = useState<Dialogs>(null);
  const proposal = data.proposal;
  const close = () => setDialog(null);
  const done = () => { setDialog(null); reload(); };
  return <div className="intake-actions">
    {proposal && !rejected && proposal.hash_verified && !staleTranscription(data) && <button type="button" className="button primary" onClick={() => setDialog('accept')}>Accept and file…</button>}
    {proposal && !proposal.hash_verified && <p className="hint">This revision does not match its stored hash and cannot be accepted; write a new revision.</p>}
    {proposal && <button type="button" className="button" onClick={() => setDialog('reject')}>Reject…</button>}
    {proposal && <button type="button" className="button" onClick={() => setDialog('defer')}>Defer…</button>}
    <button type="button" className="button" onClick={onEdit}>{proposal ? 'Correct it myself' : 'Write it myself'}</button>
    <button type="button" className="button" onClick={() => setDialog('table')}>Draft from a table…</button>
    {!openRequest && <button type="button" className="button" onClick={() => setDialog(proposal ? 'revise' : 'draft')}>
      {proposal ? 'Ask the agent to revise…' : 'Ask the agent to draft…'}</button>}
    {!data.filed_document && <button type="button" className="button" onClick={() => setDialog('file')}>File as unverified…</button>}
    {!data.filed_document && <DiscardButton data={data} onDone={reload}/>}

    <Dialog title={dialog === 'revise' ? 'Ask the agent to revise' : 'Ask the agent to draft'} open={dialog === 'draft' || dialog === 'revise'} onClose={close}>
      <DraftRequestForm data={data} revise={dialog === 'revise'} onDone={done}/></Dialog>
    <Dialog title="Accept and file" open={dialog === 'accept'} onClose={close}><DecisionForm data={data} decision="accept" onDone={done}/></Dialog>
    <Dialog title="Reject this revision" open={dialog === 'reject'} onClose={close}><DecisionForm data={data} decision="reject" onDone={done}/></Dialog>
    <Dialog title="Defer" open={dialog === 'defer'} onClose={close}><DecisionForm data={data} decision="defer" onDone={done}/></Dialog>
    <Dialog title="Draft from a table" open={dialog === 'table'} onClose={close} wide>
      <TableDraft data={data} onDone={done}/></Dialog>
    <Dialog title="File as unverified" open={dialog === 'file'} onClose={close}>
      <p>The page text is filed as a searchable document marked <strong>unverified</strong>. No lab values, medications or purchases are recorded.
        OCR errors stay as they are.</p>
      <Action label="File as unverified" primary path={`/api/intake/documents/${data.document_id}/file-unverified`}
        body={{ expected_source: data.source_sha256 }} onDone={done}/>
    </Dialog>
  </div>;
}

type TablePreview = { found: boolean; page: number | null; lines: number; issues: string[];
  columns: { test: string; unit: string | null; reference: string | null; dates: string[] } | null;
  rows: { test: string; unit: string | null; reference: string | null;
    values: { date: string; text: string; plain_number: boolean; marker: string | null }[] }[] };

/** Read a lab history table (tests as rows, dates as columns) into one lab line per test and date. */
function TableDraft({ data, onDone }: { data: Detail; onDone: () => void }) {
  const [heading, setHeading] = useState('Complete Combined Table');
  const [preview, setPreview] = useState<TablePreview | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const look = async (event: FormEvent) => {
    event.preventDefault();
    setBusy(true); setError(null);
    try { setPreview(await api.get<TablePreview>(`/api/intake/documents/${data.document_id}/table`, { heading: heading.trim() })); }
    catch (caught) { setError(caught); } finally { setBusy(false); }
  };
  const create = async () => {
    setBusy(true); setError(null);
    try {
      await api.post(`/api/intake/documents/${data.document_id}/table-draft`,
        { expected_source: data.source_sha256, expected_revision: data.proposal?.revision ?? null, heading: heading.trim() });
      onDone();
    } catch (caught) { setError(caught); setBusy(false); }
  };
  const texts = preview ? preview.rows.reduce((n, r) => n + r.values.filter(v => !v.plain_number).length, 0) : 0;
  return <div className="dialog-form">
    <form className="inline-form" onSubmit={look}>
      <label>Heading above the table<input required minLength={3} maxLength={200} value={heading} onChange={e => { setHeading(e.target.value); setPreview(null); }}/></label>
      <button type="submit" className="button" disabled={busy}>Preview</button>
    </form>
    <p className="hint">Tests as rows, dates as column headers (e.g. 31.10.2019); the unit and reference columns are recognized by their
      header. Every value becomes one lab line with its date, quoting the table row. Empty cells and “--” are no measurement; a marker like
      “(+)” is taken off the value and noted. Nothing is filed until you review and accept the draft.</p>
    {preview && (!preview.found ? <ErrorBanner error={new Error(preview.issues.join('; '))} title="No table found."/> : <>
      <p><strong>{preview.lines}</strong> values from <strong>{preview.rows.length}</strong> tests on {preview.columns?.dates.length} dates
        (page {preview.page}){texts > 0 && <> · {texts} are text, not plain numbers (kept, not charted)</>}.</p>
      {preview.issues.length > 0 && <div className="banner banner-warning"><ul>{preview.issues.map((issue, i) => <li key={i}>{issue}</li>)}</ul></div>}
      <div className="table-scroll" style={{ maxHeight: '45vh' }}><table className="data-table compact">
        <thead><tr><th>Test</th><th>Unit</th><th>Reference</th>{preview.columns?.dates.map(d => <th key={d}>{formatDay(d)}</th>)}</tr></thead>
        <tbody>{preview.rows.map((row, i) => <tr key={i}><td>{row.test}</td><td>{row.unit ?? '—'}</td><td>{row.reference ?? '—'}</td>
          {preview.columns?.dates.map(d => { const v = row.values.find(x => x.date === d);
            return <td key={d} className={v && !v.plain_number ? 'muted' : undefined}>{v ? v.text : ''}{v?.marker && <sup title="marker removed"> ({v.marker})</sup>}</td>; })}</tr>)}</tbody>
      </table></div>
      <div className="form-actions"><button type="button" className="button primary" disabled={busy || !preview.lines} onClick={() => void create()}>
        {busy ? 'Creating…' : `Create draft with ${preview.lines} lines`}</button></div>
    </>)}
    {error !== null && <ErrorBanner error={error} title="Not created."/>}
  </div>;
}

function DraftRequestForm({ data, revise, onDone }: { data: Detail; revise: boolean; onDone: () => void }) {
  const [note, setNote] = useState('');
  const [consent, setConsent] = useState(false);
  return <Submit label={revise ? 'Ask for a revision' : 'Ask for a draft'} disabled={!consent || (revise && !note.trim())}
    path={`/api/intake/documents/${data.document_id}/draft-requests`}
    body={() => ({ expected_source: data.source_sha256, base_revision: revise ? data.proposal?.revision ?? null : null, note: note.trim() || null, consent: true })}
    onDone={onDone}>
    <label>{revise ? 'What should change?' : 'Note for the agent (optional)'}<textarea rows={3} maxLength={1000} value={note} required={revise}
      onChange={event => setNote(event.target.value)} placeholder={revise ? 'e.g. the date on page 1 is the collection date' : 'e.g. only page 2 has results'}/></label>
    <label className="check"><input type="checkbox" checked={consent} onChange={event => setConsent(event.target.checked)}/>
      Send the page images and text of this document to the agent's configured language model to read and draft the facts.</label>
    <p className="hint">The agent picks the request up on its next scheduled run (or at once with /intake_drafting in Telegram) and reports in chat.
      It reads each page image, writes down what it says, and drafts the facts with quotes. It only drafts; nothing is filed until you accept.</p>
  </Submit>;
}

/** A Telegram Accept/Reject for the revision shown, not yet decided: one click to confirm it here. */
function TelegramChoice({ data, reload }: { data: Detail; reload: () => void }) {
  const session = useSession();
  const [open, setOpen] = useState(false);
  const proposal = data.proposal!;
  const decided = data.decisions.some(item => item.revision === proposal.revision);
  const intent = [...data.review_intents].reverse()
    .find(item => item.revision === proposal.revision && item.proposal_sha256 === proposal.sha256);
  if (!intent || decided) return null;
  const who = intent.acts_as ?? `Telegram user ${intent.telegram_user_id}`;
  return <Notice tone="warning">Chosen in Telegram: <strong>{intent.choice}</strong> revision {proposal.revision} by {who},
    {' '}{dateTime(intent.created_at)}. It is not filed until it is confirmed here.
    {session.canWrite && <> <button type="button" className="button small primary" onClick={() => setOpen(true)}>
      {intent.choice === 'accept' ? 'Confirm accept…' : 'Confirm reject…'}</button></>}
    <Dialog title={intent.choice === 'accept' ? 'Confirm the Telegram accept' : 'Confirm the Telegram reject'} open={open} onClose={() => setOpen(false)}>
      <DecisionForm data={data} decision={intent.choice} onDone={() => { setOpen(false); reload(); }}
        initialReason={`Confirming the ${intent.choice} chosen in Telegram by ${who} on ${dateTime(intent.created_at)}.`}/>
    </Dialog>
  </Notice>;
}

function DecisionForm({ data, decision, onDone, initialReason }: {
  data: Detail; decision: 'accept' | 'reject' | 'defer'; onDone: () => void; initialReason?: string;
}) {
  const proposal = data.proposal!;
  const questions = normalized(proposal.payload).clarifications;
  const [reason, setReason] = useState(initialReason ?? (decision === 'accept' ? 'Checked against the original.' : ''));
  const [ack, setAck] = useState(false);
  return <Submit label={{ accept: 'Accept and file', reject: 'Reject', defer: 'Defer' }[decision]} primary={decision === 'accept'}
    disabled={!reason.trim() || (decision === 'accept' && questions.length > 0 && !ack)}
    path={`/api/intake/documents/${data.document_id}/decisions`}
    body={() => ({ expected_source: data.source_sha256, expected_revision: proposal.revision, expected_proposal: proposal.sha256, decision,
                   reason: reason.trim(), acknowledge_clarifications: decision === 'accept' && questions.length > 0 && ack })}
    onDone={onDone}>
    <p>Revision {proposal.revision} ({shortHash(proposal.sha256)}) — exactly what is shown on the page.
      {decision === 'accept' && ' It is filed as a human-reviewed transcription (not clinician validation): the document text and its lines as written. Lab results do not become measured values.'}
      {decision === 'reject' && ' To file it later, write or request a new revision.'}</p>
    {decision === 'accept' && questions.length > 0 && <label className="check"><input type="checkbox" checked={ack} onChange={event => setAck(event.target.checked)}/>
      Accept with {plural(questions.length, 'open question')}; they stay recorded with the filing.</label>}
    <label>Reason<textarea rows={2} maxLength={2000} required value={reason} onChange={event => setReason(event.target.value)}/></label>
  </Submit>;
}

function Submit({ label, path, body, onDone, disabled = false, primary = true, children }: {
  label: string; path: string; body: () => unknown; onDone: () => void; disabled?: boolean; primary?: boolean; children: React.ReactNode;
}) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const submit = async (event: FormEvent) => {
    event.preventDefault();
    setBusy(true); setError(null);
    try { await api.post(path, body()); onDone(); } catch (caught) { setError(caught); } finally { setBusy(false); }
  };
  return <form className="dialog-form" onSubmit={submit}>{children}
    {error !== null && <ErrorBanner error={error} title="Not saved."/>}
    <div className="form-actions"><button type="submit" className={`button${primary ? ' primary' : ''}`} disabled={busy || disabled}>{busy ? 'Saving…' : label}</button></div>
  </form>;
}

function Action({ label, path, body, onDone, primary = false, small = false }: {
  label: string; path: string; body: unknown; onDone: () => void; primary?: boolean; small?: boolean;
}) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const run = async () => {
    setBusy(true); setError(null);
    try { await api.post(path, body); onDone(); } catch (caught) { setError(caught); } finally { setBusy(false); }
  };
  return <>
    <button type="button" className={`button${primary ? ' primary' : ''}${small ? ' small' : ''}`} disabled={busy} onClick={() => void run()}>{busy ? 'Working…' : label}</button>
    {error !== null && <ErrorBanner error={error}/>}
  </>;
}

function staleTranscription(data: Detail): boolean {
  const quoted = data.proposal?.payload.transcription_version;
  return typeof quoted === 'number' && quoted !== data.transcription?.version;
}

function Discarded({ data, reload }: { data: Detail; reload: () => void }) {
  const session = useSession();
  const event = [...(data.events ?? [])].reverse().find(item => item.event === 'discarded');
  return <Notice tone="warning">Discarded{event ? <> by {event.actor} on {dateTime(event.created_at)}
    {typeof event.detail.reason === 'string' ? <> — <q>{event.detail.reason}</q></> : null}</> : null}. It is not in the queue and nothing can be
    drafted or filed until it is reopened. Uploading the same file again also reopens it.
    {session.canWrite && <> <Action label="Reopen" small path={`/api/intake/documents/${data.document_id}/reopen`} body={{}} onDone={reload}/></>}</Notice>;
}

function DiscardButton({ data, onDone }: { data: Detail; onDone: () => void }) {
  const [open, setOpen] = useState(false);
  const [reason, setReason] = useState('');
  return <>
    <button type="button" className="button" onClick={() => setOpen(true)}>Discard upload…</button>
    <Dialog title="Discard this upload" open={open} onClose={() => setOpen(false)}>
      <Submit label="Discard" disabled={!reason.trim()} path={`/api/intake/documents/${data.document_id}/discard`}
        body={() => ({ expected_source: data.source_sha256, reason: reason.trim() })} onDone={() => { setOpen(false); onDone(); }}>
        <p>The upload leaves the queue and an open draft request is withdrawn. Nothing is deleted: it stays in the history and
          can be reopened. Nothing from it is in the record unless it was filed.</p>
        <label>Reason<textarea rows={2} maxLength={500} required value={reason} onChange={event => setReason(event.target.value)}
          placeholder="e.g. a better scan is uploaded"/></label>
      </Submit>
    </Dialog>
  </>;
}

function History({ data }: { data: Detail }) {
  if (!data.events?.length) return null;
  return <details className="card table-details"><summary>History ({data.events.length})</summary>
    <table className="data-table compact"><thead><tr><th>When</th><th>What</th><th>Revision</th><th>By</th></tr></thead>
      <tbody>{data.events.map((item, index) => <tr key={index}><td>{dateTime(item.created_at)}</td>
        <td>{EVENTS[item.event] ?? item.event}{typeof item.detail.decision === 'string' ? `: ${item.detail.decision}` : ''}
          {typeof item.detail.reason === 'string' ? ` — ${item.detail.reason}` : ''}
          {typeof item.detail.code === 'string' ? ` (${item.detail.code})` : ''}</td>
        <td>{item.revision ?? '—'}</td><td>{item.actor}</td></tr>)}</tbody></table>
  </details>;
}
