// Calendar popover (adapted from the legacy StatsDatePicker): a grid of days with keyboard
// navigation (arrows: days/weeks, Page Up/Down: months, Home/End: week bounds), month jump,
// Escape closes and returns focus to the trigger.

import { useEffect, useId, useRef, useState, type KeyboardEvent } from 'react';
import { CalendarDays, ChevronLeft, ChevronRight, X } from 'lucide-react';
import { calendarDays, moveAnchor, parseDate, today } from '../lib/time.ts';

export function DatePicker({ value, label, onChange }: { value: string; label: string; onChange: (date: string) => void }) {
  const [open, setOpen] = useState(false);
  const [viewDate, setViewDate] = useState(value);
  const root = useRef<HTMLDivElement>(null);
  const trigger = useRef<HTMLButtonElement>(null);
  const id = useId();
  const close = (restoreFocus = false) => { setOpen(false); if (restoreFocus) trigger.current?.focus(); };

  useEffect(() => { setOpen(false); }, [value]);
  useEffect(() => {
    if (!open) return;
    const outside = (event: Event) => { if (event.target instanceof Node && !root.current?.contains(event.target)) setOpen(false); };
    const escape = (event: globalThis.KeyboardEvent) => {
      if (event.key === 'Escape') { event.preventDefault(); setOpen(false); trigger.current?.focus(); }
    };
    document.addEventListener('pointerdown', outside);
    document.addEventListener('focusin', outside);
    document.addEventListener('keydown', escape);
    return () => {
      document.removeEventListener('pointerdown', outside);
      document.removeEventListener('focusin', outside);
      document.removeEventListener('keydown', escape);
    };
  }, [open]);
  useEffect(() => {
    if (open) root.current?.querySelector<HTMLButtonElement>(`button[data-date="${viewDate}"]`)?.focus();
  }, [open, viewDate]);

  const previous = moveAnchor({ window: 'month', anchor: viewDate }, -1);
  const next = moveAnchor({ window: 'month', anchor: viewDate }, 1);
  const days = calendarDays(viewDate);
  const heading = new Intl.DateTimeFormat('en-GB', { month: 'long', year: 'numeric', timeZone: 'UTC' }).format(parseDate(viewDate)!);
  const dateLabel = (date: string) => new Intl.DateTimeFormat('en-GB', { dateStyle: 'full', timeZone: 'UTC' }).format(new Date(`${date}T00:00:00Z`));
  const keys = (event: KeyboardEvent<HTMLButtonElement>, date: string) => {
    let target: string | null = null;
    if (event.key === 'ArrowLeft' || event.key === 'ArrowRight') target = moveAnchor({ window: 'day', anchor: date }, event.key === 'ArrowLeft' ? -1 : 1);
    else if (event.key === 'ArrowUp' || event.key === 'ArrowDown') target = moveAnchor({ window: 'week', anchor: date }, event.key === 'ArrowUp' ? -1 : 1);
    else if (event.key === 'PageUp' || event.key === 'PageDown') target = moveAnchor({ window: 'month', anchor: date }, event.key === 'PageUp' ? -1 : 1);
    else if (event.key === 'Home' || event.key === 'End') {
      const current = parseDate(date)!;
      const weekday = (current.getUTCDay() + 6) % 7;
      current.setUTCDate(current.getUTCDate() + (event.key === 'Home' ? -weekday : 6 - weekday));
      target = current.toISOString().slice(0, 10);
    } else return;
    event.preventDefault();
    if (target && parseDate(target)) setViewDate(target);
  };

  return <div className="date-picker" ref={root}>
    <button ref={trigger} type="button" className="button date-trigger" aria-label={`Choose date: ${label}`} aria-haspopup="dialog"
      aria-expanded={open} aria-controls={open ? id : undefined}
      onClick={() => { if (open) close(); else { setViewDate(value); setOpen(true); } }}>
      <CalendarDays size={15} aria-hidden/><span>{label}</span></button>
    {open && <div id={id} role="dialog" aria-label="Choose a date" className="calendar">
      <div className="calendar-heading">
        <button type="button" aria-label="Previous month" disabled={!previous} onClick={() => previous && setViewDate(previous)}><ChevronLeft size={16} aria-hidden/></button>
        <strong aria-live="polite">{heading}</strong>
        <button type="button" aria-label="Next month" disabled={!next} onClick={() => next && setViewDate(next)}><ChevronRight size={16} aria-hidden/></button>
        <button type="button" aria-label="Close calendar" onClick={() => close(true)}><X size={16} aria-hidden/></button>
      </div>
      <label className="calendar-jump">Month
        <input type="month" min="1900-01" max="9990-12" value={viewDate.slice(0, 7)}
          onChange={event => { const day = `${event.target.value}-01`; if (parseDate(day)) setViewDate(day); }}/></label>
      <div role="grid" aria-label={heading} className="calendar-grid">
        <div role="row" className="calendar-row">{['Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun'].map(day => <span role="columnheader" key={day}>{day}</span>)}</div>
        {Array.from({ length: 6 }, (_, week) => <div role="row" className="calendar-row" key={week}>
          {days.slice(week * 7, week * 7 + 7).map(day => <div role="gridcell" aria-selected={day.value === value} key={day.value}>
            <button type="button" data-date={day.value} className={day.inMonth ? '' : 'outside'} aria-label={dateLabel(day.value)}
              aria-current={day.value === today() ? 'date' : undefined} tabIndex={day.value === viewDate ? 0 : -1}
              onKeyDown={event => keys(event, day.value)} onClick={() => { onChange(day.value); close(true); }}>{day.day}</button>
          </div>)}
        </div>)}
      </div>
    </div>}
  </div>;
}
