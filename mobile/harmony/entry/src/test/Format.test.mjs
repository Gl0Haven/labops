import test from 'node:test';
import assert from 'node:assert/strict';
import { byteRate, durationText, friendlyTime, isoWithOffset, nextLocalHour, shortNumber } from '../main/ets/data/Format.ts';

test('durationText covers seconds, minutes and hours', () => {
  assert.equal(durationText(-1), '—');
  assert.equal(durationText(42), '42 秒');
  assert.equal(durationText(600), '10 分钟');
  assert.equal(durationText(3600 + 300), '1 小时 5 分钟');
  assert.equal(durationText(7200), '2 小时');
});

test('byteRate uses binary units', () => {
  assert.equal(byteRate(NaN), '—');
  assert.equal(byteRate(512), '512 B/s');
  assert.equal(byteRate(1536), '1.5 KiB/s');
  assert.equal(byteRate(5 * 1024 * 1024), '5.0 MiB/s');
});

test('shortNumber abbreviates', () => {
  assert.equal(shortNumber(1234), '1.2k');
  assert.equal(shortNumber(2500000), '2.5M');
  assert.equal(shortNumber(3), '3');
});

test('friendlyTime is relative to the injected clock', () => {
  const now = new Date(2026, 11, 17, 15, 0, 0).getTime();
  assert.equal(friendlyTime(new Date(2026, 11, 17, 9, 5).toISOString(), now), '09:05');
  assert.equal(friendlyTime(new Date(2026, 11, 16, 23, 30).toISOString(), now), '昨天 23:30');
  assert.equal(friendlyTime(new Date(2026, 10, 2, 8, 0).toISOString(), now), '11-02 08:00');
  assert.equal(friendlyTime(new Date(2025, 0, 3, 8, 0).toISOString(), now), '2025-01-03 08:00');
  assert.equal(friendlyTime('garbage', now), '');
});

test('nextLocalHour rolls to tomorrow once the hour has passed', () => {
  const now = new Date(2026, 11, 17, 15, 0, 0).getTime();
  assert.equal(nextLocalHour(23, now).getDate(), 17);
  assert.equal(nextLocalHour(8, now).getDate(), 18);
  assert.equal(nextLocalHour(15, now).getDate(), 18);
});

test('isoWithOffset carries an explicit zone that round-trips', () => {
  const date = new Date(2026, 11, 17, 23, 0, 0);
  const text = isoWithOffset(date);
  assert.match(text, /^2026-12-17T23:00:00[+-]\d{2}:\d{2}$/);
  assert.equal(Date.parse(text), date.getTime());
});
