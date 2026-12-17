/**
 * Presentation rules for the experiment queue actions.
 *
 * The queue response is authoritative.  These helpers only decide which
 * controls are meaningful for the reported state; the server still enforces
 * the project grant and the run identity checks for every operation.
 */

export interface ExperimentActionAvailability {
  unknown: boolean;
  canStop: boolean;
  canRetry: boolean;
  canResume: boolean;
  canPriority: boolean;
}

const CHECKPOINT_PATTERN: RegExp = /^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$/;

function normaliseState(value: string): string {
  return value.trim().toUpperCase();
}

export function experimentActionAvailability(
  stateInput: string,
  authorised: boolean,
  resumeSupported: boolean
): ExperimentActionAvailability {
  const state: string = normaliseState(stateInput);
  const unknown: boolean = state.length === 0 || state === 'UNKNOWN';
  if (!authorised || unknown) {
    return {
      unknown: unknown,
      canStop: false,
      canRetry: false,
      canResume: false,
      canPriority: false
    };
  }

  // LAUNCHED is retained by the host until a verified run receipt is
  // reconciled.  The host decides whether the run is still active/terminal;
  // presenting retry/resume here is safe because the operation is grant and
  // state checked again at the server boundary.
  const canStop: boolean = state === 'LAUNCHED' || state === 'RUNNING';
  const canRetryOrResume: boolean = state === 'LAUNCH_FAILED' || state === 'FAILED' || state === 'LAUNCHED';
  const waiting: boolean = state === 'DRAFT' || state === 'QUEUED' || state === 'ASKED' ||
    state === 'WAIT_MANUAL' || state === 'WAIT_AUTO';
  return {
    unknown: false,
    canStop: canStop,
    canRetry: canRetryOrResume,
    canResume: canRetryOrResume && resumeSupported,
    canPriority: waiting
  };
}

export function validExperimentCheckpoint(valueInput: string): boolean {
  const value: string = valueInput.trim();
  return value.length > 0 && value.length <= 128 && CHECKPOINT_PATTERN.test(value);
}

export function clampExperimentPriority(value: number): number {
  if (!Number.isFinite(value)) {
    return 0;
  }
  return Math.max(-100, Math.min(100, value));
}

