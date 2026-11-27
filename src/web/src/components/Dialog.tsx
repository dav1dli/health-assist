// Modal dialog on the native <dialog> element: focus moves into it, Tab stays inside, Escape
// closes it, and focus returns to the opener when it closes.

import { useEffect, useRef, type ReactNode } from 'react';
import { X } from 'lucide-react';

export function Dialog({ title, open, onClose, children, wide = false }: {
  title: string; open: boolean; onClose: () => void; children: ReactNode; wide?: boolean;
}) {
  const ref = useRef<HTMLDialogElement>(null);
  useEffect(() => {
    const dialog = ref.current;
    if (!dialog) return;
    if (open && !dialog.open) {
      const opener = document.activeElement as HTMLElement | null;
      dialog.showModal();
      dialog.querySelector<HTMLElement>('input, select, textarea, button:not(.dialog-close)')?.focus();
      return () => { if (dialog.open) dialog.close(); opener?.focus?.(); };
    }
    if (!open && dialog.open) dialog.close();
  }, [open]);
  return <dialog ref={ref} className={`dialog${wide ? ' wide' : ''}`} aria-labelledby="dialog-title"
    onCancel={event => { event.preventDefault(); onClose(); }}>
    {open && <>
      <div className="dialog-head"><h2 id="dialog-title">{title}</h2>
        <button type="button" className="icon-button dialog-close" aria-label="Close" onClick={onClose}><X size={18} aria-hidden/></button></div>
      <div className="dialog-body">{children}</div>
    </>}
  </dialog>;
}
