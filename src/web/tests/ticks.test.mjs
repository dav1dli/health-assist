import { test } from 'node:test';
import assert from 'node:assert/strict';
import { clampLabel, clockHour, clockIn, clockTicks, formatTimeTick, formatValueTick, maxTicks, slotTickPositions, TIME_STEPS, timeLabels,
  timeTicks, valueTicks, zoneOffset } from '../src/lib/ticks.ts';

const at = text => Date.parse(text);
const iso = time => new Date(time).toISOString();
const text = label => label.sub ? `${label.main} ${label.sub}` : label.main;
const NICE = [1, 2, 2.5, 5];
const isNice = step => NICE.some(factor => { const ratio = step / factor / 10 ** Math.floor(Math.log10(step / factor)); return Math.abs(ratio - 1) < 1e-9; });

test('density: one x label per 80 px, one y label per 40 px, never fewer than two', () => {
  assert.equal(maxTicks(300, 80), 4);
  assert.equal(maxTicks(600, 80), 8);
  assert.equal(maxTicks(1200, 80), 16);
  assert.equal(maxTicks(184, 40), 5);
  assert.equal(maxTicks(10, 80), 2);
  assert.equal(maxTicks(Number.NaN, 80), 2);
});

test('value ticks: nice steps, padded domain, density per height', () => {
  const weight = valueTicks(116.3, 123.8, 120);
  assert.deepEqual(weight.ticks, [115, 120, 125]);
  assert.deepEqual(weight.domain, [115, 125]);
  const bp = valueTicks(60, 160, 224);
  assert.deepEqual(bp.ticks, [60, 80, 100, 120, 140, 160]);
  for (const [low, high] of [[0.3, 7.9], [1234, 98765], [-3, 4], [36.2, 37.1], [0, 1], [97, 99]]) {
    for (const pixels of [120, 184, 300, 600]) {
      const result = valueTicks(low, high, pixels);
      assert.ok(result.ticks.length >= 2 && result.ticks.length <= maxTicks(pixels, 40), `${low}-${high} @${pixels}: ${result.ticks}`);
      assert.ok(isNice(result.step), `step ${result.step}`);
      assert.ok(result.domain[0] <= low && result.domain[1] >= high);
      result.ticks.forEach((tick, index) => index && assert.ok(Math.abs(tick - result.ticks[index - 1] - result.step) < 1e-9));
    }
  }
  assert.equal(valueTicks(2.1, 7.4, 184).step, 2);
  assert.deepEqual(valueTicks(0, 9, 184, { zero: true }).ticks, [0, 2.5, 5, 7.5, 10]);
});

test('value ticks: bars start at zero, flat and empty series still get two ticks', () => {
  const bars = valueTicks(3200, 11800, 184, { zero: true });
  assert.equal(bars.ticks[0], 0);
  assert.equal(bars.domain[0], 0);
  assert.ok(bars.domain[1] >= 11800);
  assert.deepEqual(valueTicks(0, 0, 184, { zero: true }).domain, [0, 1]);
  assert.ok(valueTicks(72, 72, 184).ticks.length >= 2);
  assert.ok(valueTicks(Number.NaN, Number.NaN, 184).ticks.length >= 2);
});

test('value tick labels use the step decimals and grouping', () => {
  assert.equal(formatValueTick(115, 5), '115');
  assert.equal(formatValueTick(7.5, 2.5), '7.5');
  assert.equal(formatValueTick(5, 2.5), '5');
  assert.equal(formatValueTick(80, 2.5), '80');
  assert.equal(formatValueTick(0.25, 0.25), '0.25');
  assert.equal(formatValueTick(10000, 2500), '10,000');
  assert.equal(formatValueTick(-0, 1), '0');
});

test('time ticks respect the density for 300, 600 and 1200 px', () => {
  const spans = [
    ['2026-11-24T00:00:00Z', '2026-11-25T00:00:00Z'], ['2026-11-23T00:00:00Z', '2026-11-30T00:00:00Z'],
    ['2026-11-01T00:00:00Z', '2026-12-01T00:00:00Z'], ['2026-01-01T00:00:00Z', '2027-01-01T00:00:00Z'],
    ['2024-01-01T00:00:00Z', '2027-01-01T00:00:00Z'], ['2017-01-01T00:00:00Z', '2027-01-01T00:00:00Z'],
    ['2026-11-24T07:10:00Z', '2026-11-24T08:05:00Z'],
  ];
  for (const [start, end] of spans) {
    for (const pixels of [300, 600, 1200]) {
      const ticks = timeTicks(at(start), at(end), pixels, 0);
      assert.ok(ticks.times.length >= 2, `${start} @${pixels}: ${ticks.times.length}`);
      assert.ok(ticks.times.length <= maxTicks(pixels, 80), `${start} @${pixels}: ${ticks.step.label} gives ${ticks.times.length}`);
      for (const time of ticks.times) assert.ok(time >= at(start) && time < at(end));
    }
  }
});

test('the smallest ladder step that fits is chosen', () => {
  assert.equal(timeTicks(at('2026-11-24T00:00:00Z'), at('2026-11-25T00:00:00Z'), 1100, 0).step.label, '2 h');
  assert.equal(timeTicks(at('2026-11-24T00:00:00Z'), at('2026-11-25T00:00:00Z'), 280, 0).step.label, '6 h');
  assert.equal(timeTicks(at('2026-11-23T00:00:00Z'), at('2026-11-30T00:00:00Z'), 1100, 0).step.label, '12 h');
  assert.equal(timeTicks(at('2026-11-23T00:00:00Z'), at('2026-11-30T00:00:00Z'), 1100, 0, { minStep: 86400000 }).step.label, '1 day');
  assert.equal(timeTicks(at('2026-01-01T00:00:00Z'), at('2027-01-01T00:00:00Z'), 1100, 0, { minStep: 28 * 86400000 }).step.label, '1 month');
  assert.equal(timeTicks(at('2026-11-24T07:10:00Z'), at('2026-11-24T08:05:00Z'), 600, 0).step.label, '15 min');
});

test('a month axis does not label every day; it labels Mondays', () => {
  const ticks = timeTicks(at('2026-11-01T00:00:00Z'), at('2026-12-01T00:00:00Z'), 1100, 0);
  assert.ok(ticks.times.length < 15);
  assert.equal(ticks.step.unit, 'week');
  for (const time of ticks.times) assert.equal(new Date(time).getUTCDay(), 1);
  assert.deepEqual(ticks.times.map(time => iso(time).slice(0, 10)), ['2026-11-02', '2026-11-09', '2026-11-16', '2026-11-23', '2026-11-30']);
});

test('ticks fall on calendar boundaries: midnight, the 1st, 1 January', () => {
  const year = timeTicks(at('2026-01-01T00:00:00Z'), at('2027-01-01T00:00:00Z'), 1100, 0);
  assert.equal(year.step.label, '1 month');
  assert.ok(year.times.every(time => new Date(time).getUTCDate() === 1));
  const phoneYear = timeTicks(at('2026-01-01T00:00:00Z'), at('2027-01-01T00:00:00Z'), 280, 0);
  assert.deepEqual(phoneYear.times.map(time => iso(time).slice(5, 10)), ['01-01', '04-01', '07-01', '10-01']);
  const decade = timeTicks(at('2017-01-01T00:00:00Z'), at('2027-01-01T00:00:00Z'), 1100, 0);
  assert.equal(decade.step.unit, 'year');
  assert.ok(decade.times.every(time => iso(time).slice(4, 10) === '-01-01'));
  const phoneDecade = timeTicks(at('2017-01-01T00:00:00Z'), at('2027-01-01T00:00:00Z'), 280, 0);
  assert.deepEqual(timeLabels(phoneDecade, 0).map(label => label.main), ['2020', '2025']);
  const threeYears = timeTicks(at('2024-01-01T00:00:00Z'), at('2027-01-01T00:00:00Z'), 600, 0);
  assert.equal(threeYears.step.label, '6 months');
});

test('ticks align in the displayed zone with a fixed offset (no DST)', () => {
  // Midnight at UTC+05:30 is 18:30 UTC the day before.
  const ticks = timeTicks(at('2026-11-23T18:30:00Z'), at('2026-11-24T18:30:00Z'), 600, 330);
  assert.equal(ticks.step.label, '3 h');
  assert.equal(iso(ticks.times[0]), '2026-11-23T18:30:00.000Z');
  assert.deepEqual(timeLabels(ticks, 330).map(label => label.main), ['00:00', '03:00', '06:00', '09:00', '12:00', '15:00', '18:00', '21:00']);
  const west = timeTicks(at('2026-11-24T05:00:00Z'), at('2026-11-25T05:00:00Z'), 600, -300);
  assert.equal(formatTimeTick(west.times[0], west.step, -300).main, '00:00');
  assert.equal(clockIn(at('2026-11-24T05:00:00Z'), -300), '00:00');
});

test('IANA zones: offsets and midnight alignment', () => {
  assert.equal(zoneOffset('Europe/Berlin', at('2026-01-15T12:00:00Z')), 60);
  assert.equal(zoneOffset('Europe/Berlin', at('2026-07-15T12:00:00Z')), 120);
  assert.equal(zoneOffset('No/Such_Zone', 0), 0);
  const ticks = timeTicks(at('2026-07-14T22:00:00Z'), at('2026-07-15T22:00:00Z'), 600, 'Europe/Berlin');
  assert.equal(iso(ticks.times[0]), '2026-07-14T22:00:00.000Z');
  assert.equal(formatTimeTick(ticks.times[0], ticks.step, 'Europe/Berlin').main, '00:00');
});

test('labels per step, with the larger unit on the first tick and on boundary changes', () => {
  const hour = TIME_STEPS.find(item => item.label === '6 h');
  assert.deepEqual(formatTimeTick(at('2026-11-30T18:00:00Z'), hour, 0), { main: '18:00', sub: '30 Nov' });
  assert.deepEqual(formatTimeTick(at('2026-12-01T00:00:00Z'), hour, 0, at('2026-11-30T18:00:00Z')), { main: '00:00', sub: '1 Dec' });
  assert.deepEqual(formatTimeTick(at('2026-12-01T06:00:00Z'), hour, 0, at('2026-12-01T00:00:00Z')), { main: '06:00', sub: null });
  const days = timeTicks(at('2026-11-27T00:00:00Z'), at('2026-12-05T00:00:00Z'), 1100, 0, { minStep: 86400000 });
  assert.deepEqual(timeLabels(days, 0).map(text), ['27 Nov 2026', '28 Nov', '29 Nov', '30 Nov', '1 Dec', '2 Dec', '3 Dec', '4 Dec']);
  const months = timeTicks(at('2026-10-01T00:00:00Z'), at('2027-04-01T00:00:00Z'), 600, 0);
  assert.equal(months.step.label, '1 month');
  assert.deepEqual(timeLabels(months, 0).map(text), ['Oct 2026', 'Nov', 'Dec', 'Jan 2027', 'Feb', 'Mar']);
  const years = TIME_STEPS.find(item => item.label === '1 year');
  assert.deepEqual(formatTimeTick(at('2027-01-01T00:00:00Z'), years, 0, at('2026-01-01T00:00:00Z')), { main: '2027', sub: null });
  const weeks = timeTicks(at('2026-12-01T00:00:00Z'), at('2027-02-01T00:00:00Z'), 600, 0);
  const weekLabels = timeLabels(weeks, 0);
  assert.equal(weekLabels[0].sub, '2026');
  assert.ok(weekLabels.some(label => label.sub === '2027'));
});

test('sample axes may include their end', () => {
  const workout = [at('2026-11-26T17:00:00Z'), at('2026-11-26T17:30:00Z')];
  assert.equal(timeTicks(...workout, 900, 60).times.length, 2);
  assert.deepEqual(timeLabels(timeTicks(...workout, 900, 60, { includeEnd: true }), 60).map(label => label.main), ['18:00', '18:15', '18:30']);
});

test('a tiny span or invalid input gives no crash', () => {
  assert.deepEqual(timeTicks(5, 5, 600, 0).times, []);
  assert.deepEqual(timeTicks(Number.NaN, 5, 600, 0).times, []);
  assert.equal(clockIn(Number.NaN, 0), '');
});

test('clock ticks cross midnight with hour labels', () => {
  const night = clockTicks(20.5, 33.2, 300);
  assert.equal(night.step, 2);
  assert.deepEqual(night.ticks.map(tick => tick.label), ['20:00', '22:00', '00:00', '02:00', '04:00', '06:00', '08:00', '10:00']);
  assert.deepEqual(night.domain, [20, 34]);
  const before = clockTicks(-2.5, 7.2, 260);
  assert.equal(before.ticks[0].label, '20:00');
  assert.ok(before.ticks.some(tick => tick.label === '00:00'));
  assert.ok(clockTicks(-6, 30, 120).ticks.length <= maxTicks(120, 40) + 1);
  assert.equal(clockHour(-1), '23:00');
  assert.equal(clockHour(31.5), '07:30');
});

test('slot axes: ticks on slot starts sit at slot centres, others are interpolated', () => {
  const day = 86400000;
  const slots = Array.from({ length: 7 }, (_, index) => ({ start: index * day, end: (index + 1) * day }));
  assert.deepEqual(slotTickPositions([0, 2 * day], slots, 40, 100), [90, 290]);
  assert.deepEqual(slotTickPositions([day / 2, 3 * day], slots, 40, 100), [90, 340]);
  assert.deepEqual(slotTickPositions([8 * day], slots, 40, 100), [null]);
  assert.equal(clampLabel(2, 6, 300), 6 * 5.8 / 2);
  assert.equal(clampLabel(299, 6, 300), 300 - 6 * 5.8 / 2);
});
