import { ThemePalette } from '../theme/Theme';

export type StatusTone = 'danger' | 'warning' | 'positive' | 'neutral';

const DANGER: Array<string> = ['FAILED', 'ERROR', 'BLOCKED', 'UNAVAILABLE', 'REJECTED'];
const WARNING: Array<string> = ['PENDING', 'WAITING', 'QUEUED', 'AWAITING_DESKTOP', 'REVIEW', 'SENT', 'UNKNOWN',
  'DEGRADED', 'STALE', 'ASKED', 'WAIT_MANUAL', 'WAIT_AUTO', 'DRAFT', 'CLAIMED'];
const POSITIVE: Array<string> = ['RUNNING', 'ACTIVE', 'READY', 'AVAILABLE', 'COMPLETED', 'COMPLETE', 'REPLIED',
  'STARTING', 'SUCCEEDED', 'DONE'];

/** Map a gateway state string onto one of four visual tones. */
export function statusTone(value: string): StatusTone {
  const normalized: string = value.trim().toUpperCase();
  if (DANGER.indexOf(normalized) >= 0) {
    return 'danger';
  }
  if (WARNING.indexOf(normalized) >= 0) {
    return 'warning';
  }
  if (POSITIVE.indexOf(normalized) >= 0) {
    return 'positive';
  }
  return 'neutral';
}

export function toneForeground(tone: StatusTone, palette: ThemePalette): string {
  if (tone === 'danger') {
    return palette.danger;
  }
  if (tone === 'warning') {
    return palette.warning;
  }
  return tone === 'positive' ? palette.teal : palette.textSecondary;
}

export function toneBackground(tone: StatusTone, palette: ThemePalette): string {
  if (tone === 'danger') {
    return palette.dangerSoft;
  }
  if (tone === 'warning') {
    return palette.warningSoft;
  }
  return tone === 'positive' ? palette.tealSoft : palette.panelRaised;
}
