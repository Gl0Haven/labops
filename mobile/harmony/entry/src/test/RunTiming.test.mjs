import test from 'node:test';
import assert from 'node:assert/strict';
import { finishLabel, forecastReason, measuredPercent, remainingLabel } from '../main/ets/data/RunTiming.ts';

test('progress requires a measured numerator and denominator; only completion displays 100%', () => {
  assert.equal(measuredPercent(4, 12), 33);
  assert.equal(measuredPercent(9999, 10000), 99);
  assert.equal(measuredPercent(12, 12), 100);
  for (const [done, total] of [[-1, 12], [1, 0], [13, 12], [NaN, 12], [1, NaN]]) {
    assert.equal(measuredPercent(done, total), -1);
  }
});

test('remaining time is readable at trial and stage scales', () => {
  assert.equal(remainingLabel(-1), '待估算');
  assert.equal(remainingLabel(0), '即将更新');
  assert.equal(remainingLabel(550), '9 分钟');
  assert.equal(remainingLabel(23 * 3600 + 14 * 60), '23 小时');
  assert.equal(remainingLabel(3 * 86400), '3 天');
  assert.equal(forecastReason('matched_vendor_unrecognized'), '等待新的进度记录');
});

test('finish falls on the correct local calendar day relative to the snapshot', () => {
  const at = new Date(2026, 11, 31, 23, 34).toISOString();
  const end = new Date(2027, 0, 1, 0, 7).toISOString();
  assert.equal(finishLabel(at, at), '今天 23:34');
  assert.equal(finishLabel(end, at), '明天 00:07');
  assert.equal(finishLabel('invalid', at), '');
});
