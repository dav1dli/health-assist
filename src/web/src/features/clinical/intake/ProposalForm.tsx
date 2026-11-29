// Write or correct a proposal by hand (saved as a new revision labelled "written in the
// form"). Every line quotes the extracted page text exactly; the quote is checked here as you
// type and again by the server. "Use selected text" takes the text selected in the page pane.

import { useState, type FormEvent, type ReactNode } from 'react';
import { Plus, Trash2 } from 'lucide-react';
import { api } from '../../../api/client.ts';
import type { LabLine, MedicationLine, Pharmacy, PharmacyItem, Proposal } from '../../../api/types.ts';
import { Badge, ErrorBanner } from '../../../components/States.tsx';

const TYPES: Proposal['document_type'][] = ['laboratory', 'prescription', 'pharmacy_receipt', 'other'];

export function emptyProposal(filename: string): Proposal {
  return { document_type: 'laboratory', title: filename.replace(/\.[a-z0-9]+$/i, ''), summary: '', document_date: null,
           medications: [], laboratories: [], pharmacy: null, clarifications: [] };
}

/** The page (1-based) containing `text`, or 0. */
function pageOf(pages: string[], text: string): number {
  if (!text) return 0;
  const index = pages.findIndex(page => page.includes(text));
  return index + 1;
}

function selectionIn(pages: string[]): { text: string; page: number } | null {
  const text = (window.getSelection()?.toString() ?? '').trim();
  const page = pageOf(pages, text);
  return text && page ? { text, page } : null;
}

const blank = (value: string | null | undefined) => (value === undefined || value === null || value.trim() === '' ? null : value.trim());

/** Empty optional fields become null (the model keeps unknown values as null). */
function clean<T extends Record<string, unknown>>(line: T, required: string[]): T {
  const out: Record<string, unknown> = {};
  for (const [key, value] of Object.entries(line)) {
    out[key] = typeof value === 'string' && !required.includes(key) ? blank(value) : value;
  }
  return out as T;
}

function QuoteField({ value, page, pages, onChange }: {
  value: string; page: number; pages: string[]; onChange: (text: string, page: number) => void;
}) {
  const found = !!value && (pages[page - 1] ?? '').includes(value);
  const elsewhere = !found && pageOf(pages, value);
  return <div className="quote-field">
    <label>Quote from page <select value={page} onChange={event => onChange(value, Number(event.target.value))}>
      {pages.map((_, index) => <option key={index} value={index + 1}>{index + 1}</option>)}</select>
      <textarea required rows={2} maxLength={3000} value={value} onChange={event => onChange(event.target.value, page)}/></label>
    <div className="quote-tools">
      <button type="button" className="link-button" onClick={() => { const picked = selectionIn(pages); if (picked) onChange(picked.text, picked.page); }}>
        Use selected text</button>
      {value && (found ? <Badge tone="good">found on page {page}</Badge>
        : elsewhere ? <button type="button" className="link-button" onClick={() => onChange(value, elsewhere)}>found on page {elsewhere} – use it</button>
        : <Badge tone="bad">not on the page (must match exactly)</Badge>)}
    </div>
  </div>;
}

function Row({ title, onRemove, children }: { title: string; onRemove: () => void; children: ReactNode }) {
  return <fieldset className="form-row"><legend>{title}</legend>{children}
    <button type="button" className="icon-button" aria-label={`Remove ${title}`} onClick={onRemove}><Trash2 size={16} aria-hidden/></button></fieldset>;
}

function Text({ label, value, onChange, required = false, max = 300, type = 'text' }: {
  label: string; value: string | null | undefined; onChange: (value: string) => void; required?: boolean; max?: number; type?: string;
}) {
  return <label>{label}<input type={type} required={required} maxLength={max} value={value ?? ''} onChange={event => onChange(event.target.value)}/></label>;
}

export function ProposalForm({ documentId, source, baseRevision, initial, pages, onSaved, onCancel }: {
  documentId: string; source: string; baseRevision: number | null; initial: Proposal; pages: string[];
  onSaved: () => void; onCancel: () => void;
}) {
  const [draft, setDraft] = useState<Proposal>(() => structuredClone(initial));
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const set = (change: Partial<Proposal>) => setDraft(current => ({ ...current, ...change }));
  const firstPage = { page: 1, source_text: '' };

  const labs = draft.laboratories;
  const setLab = (index: number, change: Partial<LabLine>) => set({ laboratories: labs.map((line, i) => i === index ? { ...line, ...change } : line) });
  const meds = draft.medications;
  const setMed = (index: number, change: Partial<MedicationLine>) => set({ medications: meds.map((line, i) => i === index ? { ...line, ...change } : line) });
  const pharmacy = draft.pharmacy;
  const setPharmacy = (change: Partial<Pharmacy>) => set({ pharmacy: pharmacy ? { ...pharmacy, ...change } : null });
  const setItem = (index: number, change: Partial<PharmacyItem>) =>
    setPharmacy({ items: (pharmacy?.items ?? []).map((line, i) => i === index ? { ...line, ...change } : line) });

  const submit = async (event: FormEvent) => {
    event.preventDefault();
    setBusy(true); setError(null);
    const proposal: Proposal = {
      ...draft, document_date: blank(draft.document_date), summary: draft.summary.trim(),
      clarifications: draft.clarifications.map(text => text.trim()).filter(Boolean),
      laboratories: labs.map(line => clean(line, ['test_name', 'result_text', 'source_text'])),
      medications: meds.map(line => {
        const out = clean(line, ['drug_name', 'source_text']);
        return { ...out, indication_source: out.indication_text ? (line.indication_source === 'not_documented' || !line.indication_source ? 'explicit_document' : line.indication_source) : 'not_documented' };
      }),
      pharmacy: pharmacy ? { ...clean(pharmacy, ['source_text']), items: pharmacy.items.map(line => clean(line, ['product_name', 'source_text'])) } : null,
    };
    delete proposal.extraction_model;
    try {
      await api.post(`/api/intake/documents/${documentId}/proposals`, { expected_source: source, expected_revision: baseRevision, proposal });
      onSaved();
    } catch (caught) {
      setError(caught);
    } finally {
      setBusy(false);
    }
  };

  return <form className="proposal-form" onSubmit={submit}>
    <p className="hint">Copy values exactly as written. Leave anything unknown empty; do not interpret or convert.
      Select text in the page pane and press "Use selected text" to fill a quote.</p>
    <div className="form-grid">
      <label>Kind<select value={draft.document_type} onChange={event => set({ document_type: event.target.value as Proposal['document_type'] })}>
        {TYPES.map(type => <option key={type} value={type}>{type.replace(/_/g, ' ')}</option>)}</select></label>
      <Text label="Document date" type="date" value={draft.document_date} onChange={value => set({ document_date: value })}/>
      <Text label="Title" required value={draft.title} onChange={value => set({ title: value })}/>
    </div>
    <label>Summary (optional, not evidence)<textarea rows={2} maxLength={6000} value={draft.summary} onChange={event => set({ summary: event.target.value })}/></label>

    <h3>Laboratory results</h3>
    {labs.map((line, index) => <Row key={index} title={`Result ${index + 1}`} onRemove={() => set({ laboratories: labs.filter((_, i) => i !== index) })}>
      <div className="form-grid">
        <Text label="Test" required value={line.test_name} onChange={value => setLab(index, { test_name: value })}/>
        <Text label="Result as written" required max={100} value={line.result_text} onChange={value => setLab(index, { result_text: value })}/>
        <Text label="Unit" max={100} value={line.unit} onChange={value => setLab(index, { unit: value })}/>
        <Text label="Reference" max={500} value={line.reference_text} onChange={value => setLab(index, { reference_text: value })}/>
        <Text label="Collected" type="date" value={line.collection_date} onChange={value => setLab(index, { collection_date: value })}/>
      </div>
      <QuoteField value={line.source_text} page={line.page} pages={pages} onChange={(text, page) => setLab(index, { source_text: text, page })}/>
    </Row>)}
    <button type="button" className="button small" onClick={() => set({ laboratories: [...labs, { ...firstPage, test_name: '', result_text: '' }] })}>
      <Plus size={14} aria-hidden/> Add a result</button>

    <h3>Medications</h3>
    {meds.map((line, index) => <Row key={index} title={`Medication ${index + 1}`} onRemove={() => set({ medications: meds.filter((_, i) => i !== index) })}>
      <div className="form-grid">
        <Text label="Drug" required value={line.drug_name} onChange={value => setMed(index, { drug_name: value })}/>
        <Text label="Strength" max={100} value={line.strength} onChange={value => setMed(index, { strength: value })}/>
        <Text label="Form" max={100} value={line.formulation} onChange={value => setMed(index, { formulation: value })}/>
        <Text label="Dose" max={100} value={line.dose} onChange={value => setMed(index, { dose: value })}/>
        <Text label="Route" max={100} value={line.route} onChange={value => setMed(index, { route: value })}/>
        <Text label="Schedule as written" max={2000} value={line.schedule_text} onChange={value => setMed(index, { schedule_text: value })}/>
        <Text label="Start" type="date" value={line.start_date} onChange={value => setMed(index, { start_date: value })}/>
        <Text label="End" type="date" value={line.end_date} onChange={value => setMed(index, { end_date: value })}/>
        <Text label="Indication" max={1000} value={line.indication_text} onChange={value => setMed(index, { indication_text: value })}/>
        <label>Indication source<select value={line.indication_source === 'patient_reported' ? 'patient_reported' : 'explicit_document'}
          onChange={event => setMed(index, { indication_source: event.target.value as MedicationLine['indication_source'] })}>
          <option value="explicit_document">written in the document</option><option value="patient_reported">reported by the patient</option></select></label>
      </div>
      <QuoteField value={line.source_text} page={line.page} pages={pages} onChange={(text, page) => setMed(index, { source_text: text, page })}/>
    </Row>)}
    <button type="button" className="button small" onClick={() => set({ medications: [...meds, { ...firstPage, drug_name: '' }] })}>
      <Plus size={14} aria-hidden/> Add a medication</button>

    <h3>Pharmacy sale</h3>
    {pharmacy ? <Row title="Sale" onRemove={() => set({ pharmacy: null })}>
      <div className="form-grid">
        <Text label="Sale date" type="date" value={pharmacy.sale_date} onChange={value => setPharmacy({ sale_date: value })}/>
        <Text label="Pharmacy" value={pharmacy.pharmacy_name} onChange={value => setPharmacy({ pharmacy_name: value })}/>
        <Text label="Total" max={20} value={pharmacy.total_price} onChange={value => setPharmacy({ total_price: value.replace(',', '.') })}/>
        <label>Currency<select value={pharmacy.currency_source === 'ambiguous_symbol' ? 'ambiguous' : pharmacy.currency ?? ''}
          onChange={event => setPharmacy(event.target.value === 'ambiguous' ? { currency: null, currency_source: 'ambiguous_symbol' }
            : event.target.value ? { currency: event.target.value, currency_source: 'explicit_document' } : { currency: null, currency_source: null })}>
          <option value="">not printed (EUR is assumed and marked)</option><option value="EUR">EUR</option><option value="CHF">CHF</option>
          <option value="GBP">GBP</option><option value="USD">USD</option><option value="ambiguous">symbol printed but ambiguous</option></select></label>
      </div>
      <QuoteField value={pharmacy.source_text} page={pharmacy.page} pages={pages} onChange={(text, page) => setPharmacy({ source_text: text, page })}/>
      {pharmacy.items.map((line, index) => <Row key={index} title={`Item ${index + 1}`} onRemove={() => setPharmacy({ items: pharmacy.items.filter((_, i) => i !== index) })}>
        <div className="form-grid">
          <Text label="Product" required value={line.product_name} onChange={value => setItem(index, { product_name: value })}/>
          <Text label="Quantity" max={20} value={line.quantity} onChange={value => setItem(index, { quantity: value.replace(',', '.') })}/>
          <Text label="Unit price" max={20} value={line.unit_price} onChange={value => setItem(index, { unit_price: value.replace(',', '.') })}/>
          <Text label="Line total" max={20} value={line.line_total} onChange={value => setItem(index, { line_total: value.replace(',', '.') })}/>
        </div>
        <QuoteField value={line.source_text} page={line.page} pages={pages} onChange={(text, page) => setItem(index, { source_text: text, page })}/>
      </Row>)}
      <button type="button" className="button small" onClick={() => setPharmacy({ items: [...pharmacy.items, { ...firstPage, product_name: '' }] })}>
        <Plus size={14} aria-hidden/> Add an item</button>
    </Row> : <button type="button" className="button small" onClick={() => set({ pharmacy: { ...firstPage, items: [] } })}>
      <Plus size={14} aria-hidden/> Add a pharmacy sale</button>}

    <h3>Open questions</h3>
    <label>One per line; accepting later requires acknowledging them<textarea rows={3} value={draft.clarifications.join('\n')}
      onChange={event => set({ clarifications: event.target.value.split('\n') })}/></label>

    {error !== null && <ErrorBanner error={error} title="Not saved."/>}
    <div className="form-actions">
      <button type="submit" className="button primary" disabled={busy}>{busy ? 'Saving…' : `Save as revision ${(baseRevision ?? 0) + 1}`}</button>
      <button type="button" className="button" onClick={onCancel}>Cancel</button>
    </div>
  </form>;
}
