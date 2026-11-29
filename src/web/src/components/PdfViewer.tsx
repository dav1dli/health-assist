// PDF pages rendered with pdf.js (react-pdf). The worker is bundled and served from the app
// origin (CSP worker-src 'self'). Loaded lazily by Viewers.tsx.

import { useState } from 'react';
import { ChevronLeft, ChevronRight } from 'lucide-react';
import { Document, Page, pdfjs } from 'react-pdf';

pdfjs.GlobalWorkerOptions.workerSrc = new URL('pdfjs-dist/build/pdf.worker.min.mjs', import.meta.url).toString();
// Image decoders (JBIG2 scans, JPEG 2000) shipped by the build (vite.config.ts); without
// them such pages render blank. One constant object: react-pdf reloads on a new one.
const OPTIONS = { wasmUrl: '/pdfjs/wasm/' };

export default function PdfViewer({ src, filename }: { src: string; filename: string }) {
  const [pages, setPages] = useState(0);
  const [page, setPage] = useState(1);
  const [width, setWidth] = useState(640);
  return <div className="viewer viewer-pdf" ref={node => { if (node) setWidth(Math.max(240, Math.min(900, node.clientWidth - 24))); }}>
    <Document file={src} options={OPTIONS} onLoadSuccess={({ numPages }) => { setPages(numPages); setPage(1); }}
      loading={<p className="viewer-message" role="status">Loading PDF…</p>}
      error={<p className="viewer-message" role="alert">This PDF could not be displayed. Use “Download original”.</p>}>
      {pages > 0 && <Page pageNumber={page} width={width} renderAnnotationLayer={false} renderTextLayer={false}/>}
    </Document>
    <div className="viewer-controls">
      <button type="button" className="button small" disabled={page <= 1} onClick={() => setPage(value => value - 1)}><ChevronLeft size={14} aria-hidden/> Previous</button>
      <span role="status">Page {pages ? page : 0} of {pages}</span>
      <button type="button" className="button small" disabled={page >= pages} onClick={() => setPage(value => value + 1)}>Next <ChevronRight size={14} aria-hidden/></button>
      <a className="button small" href={src} download={filename}>Download original</a>
    </div>
  </div>;
}
