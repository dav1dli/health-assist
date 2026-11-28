import { test } from 'node:test';
import assert from 'node:assert/strict';
import { clockLabel, clockSpan, coverageLabel, fadedReason, graphIntervals, hypnogramPosition, localHour, nightView, observedMean, timingRange } from '../src/lib/sleep-plot.ts';

const at = text => Date.parse(text);
const sessions = [
  { ordinal: 0, start_at: '2026-11-23T22:00:00Z', end_at: '2026-11-24T06:00:00Z', utc_offset_minutes: 60, offset_assumed: false },
  { ordinal: 1, start_at: '2026-11-24T13:00:00Z', end_at: '2026-11-24T13:30:00Z', utc_offset_minutes: 60, offset_assumed: false },
];
const segments = [
  [0, 0, 'awake', at('2026-11-23T22:00:00Z'), at('2026-11-23T22:30:00Z')],
  [1, 0, 'light', at('2026-11-23T22:30:00Z'), at('2026-11-24T02:00:00Z')],
  [2, 0, 'deep', at('2026-11-24T02:00:00Z'), at('2026-11-24T05:30:00Z')],
  [3, 0, 'awake', at('2026-11-24T05:30:00Z'), at('2026-11-24T06:00:00Z')],
  [4, 1, 'nap', at('2026-11-24T13:00:00Z'), at('2026-11-24T13:30:00Z')],
];

test('the main night (the backend main_session) spans first to last asleep stage', () => {
  const view = nightView(sessions, graphIntervals(sessions, segments), 0, false);
  assert.equal(view.main.ordinal, 0);
  assert.equal(view.range.start, at('2026-11-23T22:30:00Z'));
  assert.equal(view.range.end, at('2026-11-24T05:30:00Z'));
  assert.equal(view.totals.light + view.totals.deep, 7 * 3600000);
  assert.equal(view.totals.nap, 0);
});

test('including other sessions widens the span and keeps naps apart', () => {
  const view = nightView(sessions, graphIntervals(sessions, segments), 0, true);
  assert.equal(view.range.end, at('2026-11-24T13:30:00Z'));
  assert.equal(view.totals.nap, 1800000);
  assert.ok(view.totals.gap > 0);
});

test('local hours, clock labels, positions and the timing scale', () => {
  assert.equal(localHour('2026-11-23T22:00:00Z', 60, '2026-11-24'), -1);
  assert.equal(clockLabel(-1), '23:00 (-1d)');
  assert.equal(clockLabel(7.25), '07:15');
  assert.deepEqual(hypnogramPosition({ start: 0, end: 100 }, { start: 25, end: 50 }), { left: 250, width: 250 });
  assert.throws(() => hypnogramPosition({ start: 0, end: 100 }, { start: 50, end: 150 }));
  const range = timingRange([{ day: '2026-11-24', ordinal: 0, start_at: sessions[0].start_at, end_at: sessions[0].end_at, utc_offset_minutes: 60, offset_assumed: false, segments: [] }]);
  assert.deepEqual(range, { min: -1, max: 7 });
  assert.equal(timingRange([]), null);
});

test('observed mean ignores missing days', () => {
  assert.deepEqual(observedMean([{ mean_sleep_ms: 100, observed_days: 1 }, { mean_sleep_ms: null, observed_days: 0 }, { mean_sleep_ms: 400, observed_days: 2 }]), { days: 3, value: 300 });
});

test('the UI does not choose a main session itself', () => {
  const intervals = graphIntervals(sessions, segments);
  assert.equal(nightView(sessions, intervals, null, false), null);
  assert.equal(nightView(sessions, intervals, 7, false), null);
  assert.equal(nightView(sessions, intervals, 1, false).main.ordinal, 1);  // a selected nap session
});

test('faded only for low coverage or discarded inputs, with the reason', () => {
  assert.equal(fadedReason({ flags: ['overlap_resolved', 'offset_assumed', 'partial'] }), null);
  assert.equal(fadedReason(undefined), null);
  assert.equal(fadedReason({ flags: ['low_coverage'], flag_reasons: { low_coverage: 'stages cover 72.5 % of the main session (below 80 %)' } }),
    'stages cover 72.5 % of the main session (below 80 %)');
  assert.equal(fadedReason({ flags: ['inputs_discarded', 'low_coverage'] }),
    'stages cover less than 80 % of the main session; inputs of this night were discarded');
});

test('clock spans and coverage labels', () => {
  assert.equal(clockSpan('23:05', '06:40'), '23:05–06:40');
  assert.equal(clockSpan(null, '06:40'), null);
  assert.equal(coverageLabel('80.0'), '80.0 %');
  assert.equal(coverageLabel(null), '—');
});
