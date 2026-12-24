import { test } from 'node:test';
import assert from 'node:assert/strict';
import { clockAt, duration, groupThousands, metricLabel, num, offsetLabel, roundDecimal, sourceLabel } from '../src/lib/format.ts';

test('decimal strings are rounded as text', () => {
  assert.equal(roundDecimal('90.0000000000000000', 2), '90');
  assert.equal(roundDecimal('5.3400000000000000', 2), '5.34');
  assert.equal(roundDecimal('2.345', 2), '2.35');
  assert.equal(roundDecimal('9.995', 2), '10');
  assert.equal(roundDecimal('-0.004', 2), '0');
  assert.equal(roundDecimal('-1.25', 1), '-1.3');
  assert.equal(roundDecimal('0.1', 0), '0');
  assert.equal(roundDecimal('99.5', 0), '100');
  assert.equal(roundDecimal('< 0.5', 2), '< 0.5');
});

test('num groups thousands and keeps placeholders', () => {
  assert.equal(groupThousands('11132'), '11,132');
  assert.equal(num('1234567.891', 1), '1,234,567.9');
  assert.equal(num(null), '—');
  assert.equal(num(12), '12');
  assert.equal(num('70.0'), '70');
});

test('durations, offsets and clock times', () => {
  assert.equal(duration(27404447), '7h 36m');
  assert.equal(duration(1800000), '30m');
  assert.equal(duration(null), '—');
  assert.equal(offsetLabel(60), '+01:00');
  assert.equal(offsetLabel(-330), '-05:30');
  assert.equal(clockAt('2026-11-23T22:15:59Z', 60), '23:15');
});

test('labels', () => {
  assert.equal(metricLabel('lab.synthetic.glucose'), 'Synthetic glucose');
  assert.equal(metricLabel('heart_rate'), 'Heart rate');
  assert.equal(sourceLabel({ device_code: 'watch', source_code: 'app' }), 'watch · app');
  assert.equal(sourceLabel({ device_code: 'manual', source_code: 'manual', ingest_source: 'manual_entry' }), 'Manual entry');
  assert.equal(sourceLabel({ device_code: 'Apple Health', source_code: 'com.aspiegel.health' }), 'Huawei Health (Apple Health)');
  assert.equal(sourceLabel({ device_code: 'Apple Health/iPhone', source_code: 'com.apple.health.0000-synthetic' }), 'iPhone (Apple Health)');
  assert.equal(sourceLabel({ device_code: 'Apple Health', source_code: 'com.example.scale' }), 'com.example.scale (Apple Health)');
});
