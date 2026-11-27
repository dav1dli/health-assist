// Viewers for originals and document text: PDF (lazy, pdf.js), images, Markdown (no raw
// HTML, no images or links, paged in sections) and plain text. Originals are fetched from
// the API with the same credentials; nothing is embedded from other origins.

import { lazy, Suspense, useEffect, useState } from 'react';
import ReactMarkdown from 'react-markdown';
import remarkGfm from 'remark-gfm';
import { ChevronLeft, ChevronRight } from 'lucide-react';
import { ErrorBanner, Loading } from './States.tsx';
import { ApiError } from '../api/client.ts';

const PdfViewer = lazy(() => import('./PdfViewer.tsx'));
const SECTION = 30000;

export function SafeMarkdown({ text }: { text: string }) {
  return <div className="markdown"><ReactMarkdown remarkPlugins={[remarkGfm]} skipHtml
    components={{ img: ({ alt }) => <span>[{alt || 'image omitted'}]</span>, a: ({ children }) => <span>{children}</span> }}>{text}</ReactMarkdown></div>;
}

/** Long text in sections, as Markdown or as source text. */
export function TextViewer({ text, markdown }: { text: string; markdown: boolean }) {
  const sections = Math.max(1, Math.ceil(text.length / SECTION));
  const [section, setSection] = useState(0);
  const [raw, setRaw] = useState(!markdown);
  const part = text.slice(section * SECTION, (section + 1) * SECTION);
  return <div className="viewer viewer-text">
    {(sections > 1 || markdown) && <div className="viewer-controls">
      {sections > 1 && <>
        <button type="button" className="button small" disabled={section === 0} onClick={() => setSection(value => value - 1)}><ChevronLeft size={14} aria-hidden/> Previous</button>
        <span>Section {section + 1} of {sections}</span>
        <button type="button" className="button small" disabled={section + 1 >= sections} onClick={() => setSection(value => value + 1)}>Next <ChevronRight size={14} aria-hidden/></button>
      </>}
      {markdown && <label className="check"><input type="checkbox" checked={raw} onChange={event => setRaw(event.target.checked)}/> Source text</label>}
    </div>}
    {raw ? <pre className="source-text">{part}</pre> : <SafeMarkdown text={part}/>}
  </div>;
}

function FetchedText({ src, markdown }: { src: string; markdown: boolean }) {
  const [state, setState] = useState<{ text: string | null; error: unknown }>({ text: null, error: null });
  useEffect(() => {
    const controller = new AbortController();
    setState({ text: null, error: null });
    fetch(src, { signal: controller.signal, cache: 'no-store', credentials: 'same-origin' })
      .then(async response => {
        if (!response.ok) {
          let code = `http_${response.status}`, message = `The original could not be loaded (${response.status}).`;
          try { const body = await response.json(); code = body.error ?? code; message = body.message ?? message; } catch { /* not JSON */ }
          throw new ApiError(response.status, code, message);
        }
        const blob = await response.blob();
        if (blob.size > 10 * 1024 * 1024) throw new Error('The original is larger than 10 MiB; download it instead.');
        return blob.text();
      })
      .then(text => { if (!controller.signal.aborted) setState({ text, error: null }); })
      .catch(error => { if (!controller.signal.aborted) setState({ text: null, error }); });
    return () => controller.abort();
  }, [src]);
  if (state.error) return <ErrorBanner error={state.error} title="Original unavailable."/>;
  if (state.text === null) return <Loading label="Loading original…"/>;
  return <TextViewer text={state.text} markdown={markdown}/>;
}

/** The original file at `src` (an API URL) by its media type. */
export function OriginalViewer({ src, mediaType, filename }: { src: string; mediaType: string; filename: string }) {
  const type = mediaType.split(';')[0].trim().toLowerCase();
  if (type === 'application/pdf') return <Suspense fallback={<Loading label="Loading PDF viewer…"/>}><PdfViewer src={src} filename={filename}/></Suspense>;
  if (type.startsWith('image/')) return <div className="viewer viewer-image"><img src={src} alt={`Original: ${filename}`}/>
    <div className="viewer-controls"><a className="button small" href={src} download={filename}>Download original</a></div></div>;
  if (type === 'text/markdown' || type === 'text/plain') return <><FetchedText src={src} markdown={type === 'text/markdown'}/>
    <div className="viewer-controls"><a className="button small" href={src} download={filename}>Download original</a></div></>;
  return <div className="viewer"><p className="viewer-message">This file type ({type}) cannot be shown here.</p>
    <a className="button small" href={src} download={filename}>Download original</a></div>;
}
