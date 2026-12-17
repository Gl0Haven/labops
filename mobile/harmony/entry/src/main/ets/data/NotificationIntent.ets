import { Want } from '@kit.AbilityKit';

/**
 * Push click data is deliberately reduced to a server-issued opaque notice
 * identifier.  The phone never accepts runId/kind from an untrusted Want and
 * never logs or persists the payload. The handle is random and device-bound;
 * only the authenticated server can resolve it.
 */
export const INBOX_OPEN_ACTION: string = 'com.labops.companion.OPEN_INBOX';
const OPAQUE_KEYS: Array<string> = ['labopsInboxOpaque'];
const OPAQUE_PATTERN: RegExp = /^[A-Fa-f0-9]{64}$/;

function stringParameter(parameters: Record<string, Object> | undefined, key: string): string {
  if (parameters === undefined) {
    return '';
  }
  const value: Object | undefined = parameters[key];
  return typeof value === 'string' ? value.trim() : '';
}

/** Return only a validated, server-issued opaque click identifier. */
export function inboxOpaqueFromWant(want: Want | undefined): string {
  if (want === undefined || want.action !== INBOX_OPEN_ACTION || want.parameters === undefined) {
    return '';
  }
  for (let index: number = 0; index < OPAQUE_KEYS.length; index += 1) {
    const candidate: string = stringParameter(want.parameters, OPAQUE_KEYS[index]);
    if (OPAQUE_PATTERN.test(candidate)) {
      return candidate.toLowerCase();
    }
  }
  return '';
}

