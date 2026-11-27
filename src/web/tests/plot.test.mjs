import { test } from 'node:test';
import assert from 'node:assert/strict';
import { bandFor, bpScale, cumulative, niceTicks, sampleSegments, scale, toNumber, weightedMean } from '../src/lib/plot.ts';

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
