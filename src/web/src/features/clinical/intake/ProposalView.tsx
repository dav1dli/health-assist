// A proposal as the reviewer reads it: what kind of document, the open questions, and each
// extracted line next to the exact text it was taken from (page and quote).

import type { Evidence, Proposal } from '../../../api/types.ts';
import { Badge } from '../../../components/States.tsx';
import { formatDay } from '../../../lib/time.ts';

const dash = (value: string | null | undefined) => (value === null || value === undefined || value === '' ? '—' : value);
const day = (value: string | null | undefined) => (value ? formatDay(value) : '—');

export function quoteLayer(line: Evidence): string {
  return line.quote_source === 'transcription' ? 'read from image' : 'OCR';
}

function Quote({ line }: { line: Evidence }) {
  return <td className="quote"><span className="muted">p. {line.page} · {quoteLayer(line)}</span> <q>{line.source_text}</q>
    {(line.uncertainties ?? []).map((text, index) => <div key={index}><Badge tone="warn">{text}</Badge></div>)}</td>;
}

export function authorLabel(model: string | undefined): string {
  if (model === 'human_form') return 'written in the form';
  if (model === 'table_parser') return 'read from a table';
  return model ? `drafted by the agent (${model})` : 'drafted';
}

/** A stored payload with every list present: payloads that fail the model (hash not verified)
 * may lack fields, and must still render. */
export function normalized(payload: Partial<Proposal> | null | undefined): Proposal {
  const value = payload ?? {};
  const list = <T,>(items: T[] | undefined) => (Array.isArray(items) ? items : []);
  const pharmacy = value.pharmacy && typeof value.pharmacy === 'object' ? { ...value.pharmacy, items: list(value.pharmacy.items) } : null;
  return { ...value, document_type: value.document_type ?? 'other', title: value.title ?? '', summary: value.summary ?? '',
           laboratories: list(value.laboratories), medications: list(value.medications), clarifications: list(value.clarifications),
           pharmacy } as Proposal;
}

/** ``stillOpen``: question → the person's answer, for questions answered in the request that
 * produced this revision but kept open by the agent. */
export function ProposalView({ proposal: stored, stillOpen }: { proposal: Proposal; stillOpen?: Map<string, string> }) {
  const proposal = normalized(stored);
  const pharmacy = proposal.pharmacy;
  return <div className="proposal">
    <dl className="meta-grid">
      <div><dt>Kind</dt><dd>{String(proposal.document_type).replace(/_/g, ' ')}</dd></div>
      <div><dt>Document date</dt><dd>{day(proposal.document_date)}</dd></div>
      <div className="span-2"><dt>Title</dt><dd>{proposal.title}</dd></div>
      {proposal.patient_name && <div className="span-2"><dt>Patient name</dt><dd>{proposal.patient_name.name}{' '}
        <span className="muted">from <q>{proposal.patient_name.source_text}</q></span></dd></div>}
    </dl>
    {proposal.summary && <p className="draft-summary"><span className="muted">Draft summary (not evidence): </span>{proposal.summary}</p>}
    {proposal.clarifications.length > 0 && <div className="banner banner-warning" role="note"><strong>Open questions</strong>
      <ul>{proposal.clarifications.map((text, index) => <li key={index}>{text}
        {stillOpen?.get(text) && <div className="muted">You answered: <q>{stillOpen.get(text)}</q> — the agent kept this question open
          (the answer may contradict the document); answer again or correct it yourself.</div>}</li>)}</ul></div>}

    {proposal.laboratories.length > 0 && <><h3>Laboratory results ({proposal.laboratories.length})</h3>
      <div className="table-scroll"><table className="data-table compact">
        <thead><tr><th>Test</th><th>Result as written</th><th>Reference</th><th>Collected</th><th>Source</th></tr></thead>
        <tbody>{proposal.laboratories.map((line, index) => <tr key={index}>
          <td>{line.test_name}{line.specimen && <div className="muted">{line.specimen}</div>}</td>
          <td className="value">{line.result_text} {line.unit ?? ''}</td><td>{dash(line.reference_text)}</td>
          <td>{day(line.collection_date)}</td><Quote line={line}/></tr>)}</tbody>
      </table></div></>}

    {proposal.medications.length > 0 && <><h3>Medications ({proposal.medications.length})</h3>
      <div className="table-scroll"><table className="data-table compact">
        <thead><tr><th>Drug</th><th>Dose and schedule</th><th>Dates</th><th>Indication</th><th>Source</th></tr></thead>
        <tbody>{proposal.medications.map((line, index) => <tr key={index}>
          <td><strong>{line.drug_name}</strong> {line.strength ?? ''} {line.formulation ?? ''}</td>
          <td>{[line.dose, line.route, line.schedule_text].filter(Boolean).join(' · ') || '—'}</td>
          <td>{line.start_date || line.end_date ? `${day(line.start_date)} – ${day(line.end_date)}` : '—'}</td>
          <td>{line.indication_text ? <>{line.indication_text} <Badge tone={line.indication_source === 'explicit_document' ? 'neutral' : 'warn'}>
            {line.indication_source === 'explicit_document' ? 'in the document' : 'reported by the patient'}</Badge></> : '—'}</td>
          <Quote line={line}/></tr>)}</tbody>
      </table></div></>}

    {pharmacy && <><h3>Pharmacy sale</h3>
      <dl className="meta-grid">
        <div><dt>Sale date</dt><dd>{day(pharmacy.sale_date)}</dd></div>
        <div><dt>Pharmacy</dt><dd>{dash(pharmacy.pharmacy_name)}</dd></div>
        <div><dt>Total</dt><dd>{pharmacy.total_price ? `${pharmacy.total_price} ${pharmacy.currency ?? '(currency unknown)'}` : '—'}
          {pharmacy.currency_source === 'default_eur' && <> <Badge tone="warn">EUR assumed</Badge></>}</dd></div>
        <div><dt>Source</dt><dd><span className="muted">p. {pharmacy.page} · {quoteLayer(pharmacy)}</span> <q>{pharmacy.source_text}</q></dd></div>
      </dl>
      {pharmacy.items.length > 0 && <div className="table-scroll"><table className="data-table compact">
        <thead><tr><th>Product</th><th>Quantity</th><th>Unit price</th><th>Line total</th><th>Source</th></tr></thead>
        <tbody>{pharmacy.items.map((line, index) => <tr key={index}><td>{line.product_name}</td><td>{dash(line.quantity)}</td>
          <td>{dash(line.unit_price)}</td><td>{dash(line.line_total)}</td><Quote line={line}/></tr>)}</tbody>
      </table></div>}</>}

    {!proposal.laboratories.length && !proposal.medications.length && !pharmacy &&
      <p className="muted">No structured lines; accepting files the document text with this title and kind.</p>}
  </div>;
}
