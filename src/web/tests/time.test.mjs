import { test } from 'node:test';
import assert from 'node:assert/strict';
import { calendarDays, moveAnchor, parseDate, periodBounds, periodLabel, slots, slotRange } from '../src/lib/time.ts';

test('parseDate accepts only real calendar dates', () => {
  assert.ok(parseDate('2024-02-29'));
  assert.equal(parseDate('2023-02-29'), null);
  assert.equal(parseDate('2024-2-1'), null);
  assert.equal(parseDate('1899-12-31'), null);
});

test('period bounds match the backend windows (end exclusive, Monday weeks)', () => {
  assert.deepEqual(periodBounds({ window: 'day', anchor: '2026-11-27' }), { start: '2026-11-27', end: '2026-11-28' });
  assert.deepEqual(periodBounds({ window: 'week', anchor: '2026-11-27' }), { start: '2026-11-23', end: '2026-11-30' });
  assert.deepEqual(periodBounds({ window: 'month', anchor: '2026-11-27' }), { start: '2026-11-01', end: '2026-12-01' });
  assert.deepEqual(periodBounds({ window: 'year', anchor: '2026-11-27' }), { start: '2026-01-01', end: '2027-01-01' });
  assert.deepEqual(periodBounds({ window: '3y', anchor: '2026-11-27' }), { start: '2024-01-01', end: '2027-01-01' });
  assert.deepEqual(periodBounds({ window: '10y', anchor: '2026-11-27' }), { start: '2017-01-01', end: '2027-01-01' });
});

test('moving the anchor clamps the day of month', () => {
  assert.equal(moveAnchor({ window: 'month', anchor: '2026-03-31' }, -1), '2026-02-28');
  assert.equal(moveAnchor({ window: 'week', anchor: '2026-11-27' }, 1), '2026-12-04');
  assert.equal(moveAnchor({ window: 'year', anchor: '2024-02-29' }, 1), '2025-02-28');
  assert.equal(moveAnchor({ window: 'day', anchor: '1900-01-01' }, -1), null);
});

test('slots follow the bucket starts and clip to the range', () => {
  const weeks = slots('2026-11-01', '2026-12-01', 'week');
  assert.equal(weeks[0].key, '2026-10-26');
  assert.equal(weeks[0].start, '2026-11-01');
  assert.equal(weeks.at(-1).end, '2026-12-01');
  assert.equal(slots('2026-01-01', '2027-01-01', 'month').length, 12);
  assert.equal(slotRange({ key: '2026-11-02', start: '2026-11-02', end: '2026-11-03' }), '2 Nov 2026');
  assert.match(periodLabel({ window: 'week', anchor: '2026-11-27' }), /23 Nov 2026 – 29 Nov 2026/);
});

test('calendar has six Monday-first weeks', () => {
  const days = calendarDays('2026-11-15');
  assert.equal(days.length, 42);
  assert.equal(days[0].value, '2026-10-26');
  assert.equal(days.filter(day => day.inMonth).length, 30);
});
