/**
 * Pure display formatting shared by pages and components.
 *
 * Everything here is side-effect free; times are rendered in the phone's
 * local time zone from the ISO instants the gateway returns.
 */

export function pad2(value: number): string {
  return value < 10 ? '0' + String(value) : String(value);
}

/** `YYYY-MM-DD HH:mm:ss` in local time, or '' for an unparsable instant. */
export function localDateTime(value: string): string {
  const timestamp: number = Date.parse(value);
  if (!Number.isFinite(timestamp)) {
    return '';
  }
  const date: Date = new Date(timestamp);
  return String(date.getFullYear()) + '-' + pad2(date.getMonth() + 1) + '-' + pad2(date.getDate()) + ' ' +
    pad2(date.getHours()) + ':' + pad2(date.getMinutes()) + ':' + pad2(date.getSeconds());
}

/**
 * Short human time: `14:05` today, `昨天 14:05`, `12-03 14:05` this year,
 * full date otherwise.  `now` is injectable for tests.
 */
export function friendlyTime(value: string, now: number = Date.now()): string {
  const timestamp: number = Date.parse(value);
  if (!Number.isFinite(timestamp)) {
    return '';
  }
  const date: Date = new Date(timestamp);
  const today: Date = new Date(now);
  const clock: string = pad2(date.getHours()) + ':' + pad2(date.getMinutes());
  const startOfToday: number = new Date(today.getFullYear(), today.getMonth(), today.getDate()).getTime();
  if (timestamp >= startOfToday && timestamp < startOfToday + 86400000) {
    return clock;
  }
  if (timestamp >= startOfToday - 86400000 && timestamp < startOfToday) {
    return '昨天 ' + clock;
  }
  if (date.getFullYear() === today.getFullYear()) {
    return pad2(date.getMonth() + 1) + '-' + pad2(date.getDate()) + ' ' + clock;
  }
  return localDateTime(value).slice(0, 16);
}

export function durationText(seconds: number): string {
  if (!Number.isFinite(seconds) || seconds < 0) {
    return '—';
  }
  if (seconds < 60) {
    return String(Math.round(seconds)) + ' 秒';
  }
  const minutes: number = Math.round(seconds / 60);
  if (minutes < 60) {
    return String(minutes) + ' 分钟';
  }
  const hours: number = Math.floor(minutes / 60);
  const rest: number = minutes % 60;
  return String(hours) + ' 小时' + (rest > 0 ? ' ' + String(rest) + ' 分钟' : '');
}

export function shortNumber(value: number): string {
  if (!Number.isFinite(value)) {
    return '—';
  }
  if (Math.abs(value) >= 1000000) {
    return (value / 1000000).toFixed(1) + 'M';
  }
  if (Math.abs(value) >= 1000) {
    return (value / 1000).toFixed(1) + 'k';
  }
  return value.toFixed(value % 1 === 0 ? 0 : 2);
}

/** Bytes per second with binary units, e.g. `1.2 MiB/s`. */
export function byteRate(value: number): string {
  if (!Number.isFinite(value) || value < 0) {
    return '—';
  }
  const units: Array<string> = ['B/s', 'KiB/s', 'MiB/s', 'GiB/s'];
  let scaled: number = value;
  let index: number = 0;
  while (scaled >= 1024 && index < units.length - 1) {
    scaled = scaled / 1024;
    index += 1;
  }
  return (index === 0 ? String(Math.round(scaled)) : scaled.toFixed(scaled >= 100 ? 0 : 1)) + ' ' + units[index];
}

export function reading(value: number, digits: number, unit: string): string {
  return Number.isFinite(value) ? value.toFixed(digits) + unit : '—';
}

/**
 * ISO-8601 instant with the phone's UTC offset, e.g. `2026-12-17T23:00:00+08:00`.
 * The gateway requires an explicit zone for reminder deadlines.
 */
export function isoWithOffset(date: Date): string {
  const offsetMinutes: number = -date.getTimezoneOffset();
  const sign: string = offsetMinutes >= 0 ? '+' : '-';
  const absolute: number = Math.abs(offsetMinutes);
  return String(date.getFullYear()) + '-' + pad2(date.getMonth() + 1) + '-' + pad2(date.getDate()) + 'T' +
    pad2(date.getHours()) + ':' + pad2(date.getMinutes()) + ':00' +
    sign + pad2(Math.floor(absolute / 60)) + ':' + pad2(absolute % 60);
}

/** The next local occurrence of `hour:00` after `now` (today or tomorrow). */
export function nextLocalHour(hour: number, now: number = Date.now()): Date {
  const base: Date = new Date(now);
  const candidate: Date = new Date(base.getFullYear(), base.getMonth(), base.getDate(), hour, 0, 0, 0);
  if (candidate.getTime() <= now) {
    candidate.setDate(candidate.getDate() + 1);
  }
  return candidate;
}
