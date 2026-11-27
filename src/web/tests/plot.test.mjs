import { test } from 'node:test';
import assert from 'node:assert/strict';
import { bandFor, bpBar, bpScale, cumulative, isoTime, niceTicks, pointLinks, pointMaxStep, safeTimeLabel, sampleSegments, scale, toNumber,
  weightedMean } from '../src/lib/plot.ts';

test('nice ticks cover the range', () => {
  assert.deepEqual(niceTicks(0, 10000, 4), [0, 2500, 5000, 7500, 10000]);
  const ticks = niceTicks(70.5, 78.2, 4);
  assert.ok(ticks[0] <= 70.5 && ticks.at(-1) >= 78.2);
  assert.deepEqual(niceTicks(5, 5, 2).length > 1, true);
});

test('scale and numbers', () => {
  const y = scale([0, 100], [200, 0]);
  assert.equal(y(50), 100);
  assert.equal(toNumber('75.9'), 75.9);
  assert.equal(toNumber(null), null);
  assert.equal(toNumber('x'), null);
});

test('sample segments break on gaps', () => {
  const points = [0, 60, 120, 4000, 4060].map(time => ({ time }));
  assert.deepEqual(sampleSegments(points, 1000).map(segment => segment.length), [3, 2]);
});

test('blood pressure bands use the stated bounds', () => {
  const bands = [
    { category: 'Normal', lower: 90, lower_inclusive: true, upper: 120, upper_inclusive: false },
    { category: 'Stage 2', lower: 140, lower_inclusive: true, upper: 180, upper_inclusive: true },
    { category: 'Severe', lower: 180, lower_inclusive: false, upper: null, upper_inclusive: false },
  ];
  assert.equal(bandFor(180, bands).category, 'Stage 2');
  assert.equal(bandFor(181, bands).category, 'Severe');
  assert.equal(bandFor(120, bands), null);
  assert.deepEqual(bpScale(72, 128).ticks.slice(0, 2), [60, 70]);
  assert.throws(() => bpScale(0, 10));
});

test('cumulative and weighted mean', () => {
  assert.deepEqual(cumulative([1, 2, 3]), [1, 3, 6]);
  assert.equal(cumulative([1, null]), null);
  assert.equal(weightedMean([{ v: 10, w: 1 }, { v: 20, w: 3 }, { v: null, w: 5 }], i => i.v, i => i.w), 17.5);
});

test('point series: consecutive values solid, long gaps dashed, isolated values keep a marker', () => {
  // day slots: 0,1,2 measured; 3–4 empty (short gap, solid); 5; 6–13 empty (8 slots apart, dashed); 14 isolated; then 30.
  const values = Array(31).fill(null);
  for (const index of [0, 1, 2, 5, 14, 30]) values[index] = 70 + index / 10;
  const links = pointLinks(values, pointMaxStep('day'));
  assert.deepEqual(links.markers, [0, 1, 2, 5, 14, 30]);
  assert.deepEqual(links.solid, [[0, 1, 2, 5]]);
  assert.deepEqual(links.dashed, [[5, 14], [14, 30]]);
  // exactly the expected interval (7 days) is still solid
  assert.deepEqual(pointLinks([1, null, null, null, null, null, null, 2], 7).solid, [[0, 7]]);
});

test('point series: a single value is a marker only; empty slots are never zero', () => {
  assert.deepEqual(pointLinks([null, 72.4, null], 7), { solid: [], dashed: [], markers: [1] });
  assert.deepEqual(pointLinks([null, null], 7), { solid: [], dashed: [], markers: [] });
  assert.deepEqual(pointLinks([0, null, 0], 1), { solid: [], dashed: [[0, 2]], markers: [0, 2] });  // a measured 0 is a value
  assert.deepEqual(pointLinks([NaN, 1, undefined, 2], 1).markers, [1, 3]);
});

test('point series: expected interval per resolution', () => {
  assert.equal(pointMaxStep('day'), 7);
  assert.equal(pointMaxStep('week'), 1);
  assert.equal(pointMaxStep('month'), 1);
  // week slots: neighbours solid, one empty week between → dashed
  assert.deepEqual(pointLinks([1, 2, null, 3], pointMaxStep('week')), { solid: [[0, 1]], dashed: [[1, 3]], markers: [0, 1, 3] });
});

test('blood pressure bar: diastolic to systolic, whisker for the bucket range', () => {
  const y = scale([50, 200], [300, 0]);  // 2 px per mmHg, upwards
  const single = bpBar({ systolic: 120, diastolic: 80, count: 1 }, y, 20);
  assert.equal(single.top, y(120));
  assert.equal(single.bottom, y(80));
  assert.equal(single.whisker, null);
  assert.ok(single.bottom > single.top);
  const bucket = bpBar({ systolic: 130, diastolic: 85, systolicMax: 150, diastolicMin: 70, count: 4 }, y, 20);
  assert.deepEqual(bucket.whisker, { top: y(150), bottom: y(70) });
  assert.ok(bucket.whisker.top < bucket.top && bucket.whisker.bottom > bucket.bottom);
  // several readings inside the bar's span: nothing to add
  assert.equal(bpBar({ systolic: 130, diastolic: 85, systolicMax: 130, diastolicMin: 85, count: 3 }, y, 20).whisker, null);
  // width follows the slot but stays visible and bounded
  assert.equal(bpBar({ systolic: 120, diastolic: 80 }, y, 2).barWidth, 2);
  assert.equal(bpBar({ systolic: 120, diastolic: 80 }, y, 400).barWidth, 12);
  assert.equal(bpBar({ systolic: NaN, diastolic: 80 }, y, 20), null);
});

test('time labels never throw on invalid instants', () => {
  const label = time => new Date(time).toISOString();
  assert.equal(safeTimeLabel(NaN, label), '');
  assert.equal(safeTimeLabel(8.64e15 + 1, label), '');
  assert.equal(safeTimeLabel(0, label), '1970-01-01T00:00:00.000Z');
  assert.equal(safeTimeLabel(0, () => { throw new RangeError('x'); }), '');
  assert.equal(isoTime(NaN), null);
  assert.equal(isoTime(1704877200000), '2024-01-10T09:00:00.000Z');
});
