export const DEFAULT_CLIP_PADDING_BEFORE = 10;
export const DEFAULT_CLIP_PADDING_AFTER = 5;

export interface ParsedNumberResult {
  value?: number;
  error?: string;
}

/**
 * Parse a time offset in seconds, MM:SS, or HH:MM:SS format into seconds.
 * Returns { value: undefined } when the input is blank.
 */
export function parseFlexibleTime(raw: string, label = 'Time'): ParsedNumberResult {
  const trimmed = raw.trim();
  if (!trimmed) {
    return { value: undefined };
  }

  if (!trimmed.includes(':')) {
    const num = Number(trimmed);
    if (!Number.isFinite(num) || num < 0) {
      return { error: `${label} must be seconds (>= 0), MM:SS, or HH:MM:SS.` };
    }
    return { value: num };
  }

  const parts = trimmed.split(':').map((part) => part.trim());
  if (parts.length !== 2 && parts.length !== 3) {
    return { error: `${label} must use MM:SS or HH:MM:SS format.` };
  }

  const nums = parts.map((part) => (part === '' ? Number.NaN : Number(part)));
  if (nums.some((n) => !Number.isFinite(n) || n < 0)) {
    return { error: `${label} contains invalid numbers.` };
  }

  if (parts.length === 2) {
    const [mins, secs] = nums;
    if (!Number.isInteger(mins) || secs >= 60) {
      return { error: `${label}: use whole minutes and seconds below 60 (e.g. 30:00).` };
    }
    return { value: mins * 60 + secs };
  }

  const [hours, mins, secs] = nums;
  if (!Number.isInteger(hours) || !Number.isInteger(mins) || mins >= 60 || secs >= 60) {
    return { error: `${label}: use HH:MM:SS with minutes/seconds below 60 (e.g. 00:30:00).` };
  }
  return { value: hours * 3600 + mins * 60 + secs };
}

/**
 * Parse a non-negative duration in seconds for clip padding fields.
 */
export function parsePaddingSeconds(raw: string, label: string): ParsedNumberResult {
  const trimmed = raw.trim();
  if (!trimmed) {
    return { value: undefined };
  }
  const num = Number(trimmed);
  if (!Number.isFinite(num) || num < 0 || num > 120) {
    return { error: `${label} must be between 0 and 120 seconds.` };
  }
  return { value: num };
}

/**
 * Format seconds cleanly as HH:MM:SS for trim previews.
 */
export function formatClockTime(totalSeconds: number): string {
  const whole = Math.max(0, Math.round(totalSeconds));
  const h = Math.floor(whole / 3600);
  const m = Math.floor((whole % 3600) / 60);
  const s = whole % 60;
  return [h, m, s].map((v) => String(v).padStart(2, '0')).join(':');
}

export interface TimelineTrimResult {
  startTime?: number;
  endTime?: number;
  paddingBefore?: number;
  paddingAfter?: number;
  error?: string;
}

/**
 * Validate and normalize optional timeline trim + clip padding fields together.
 */
export function validateOcrTimingOptions(fields: {
  timelineStart: string;
  timelineEnd: string;
  paddingBefore: string;
  paddingAfter: string;
}): TimelineTrimResult {
  const startParsed = parseFlexibleTime(fields.timelineStart, 'Start time');
  if (startParsed.error) return { error: startParsed.error };

  const endParsed = parseFlexibleTime(fields.timelineEnd, 'End time');
  if (endParsed.error) return { error: endParsed.error };

  if (endParsed.value !== undefined && endParsed.value <= 0) {
    return { error: 'End time must be greater than 0.' };
  }
  if (
    startParsed.value !== undefined &&
    endParsed.value !== undefined &&
    endParsed.value <= startParsed.value
  ) {
    return { error: 'End time must be after start time.' };
  }

  const beforeParsed = parsePaddingSeconds(fields.paddingBefore, 'Padding before');
  if (beforeParsed.error) return { error: beforeParsed.error };

  const afterParsed = parsePaddingSeconds(fields.paddingAfter, 'Padding after');
  if (afterParsed.error) return { error: afterParsed.error };

  return {
    startTime: startParsed.value,
    endTime: endParsed.value,
    paddingBefore: beforeParsed.value,
    paddingAfter: afterParsed.value,
  };
}

