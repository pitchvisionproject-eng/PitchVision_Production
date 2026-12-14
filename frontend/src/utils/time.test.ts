import { describe, expect, it } from 'vitest';
import {
  formatClockTime,
  parseFlexibleTime,
  validateOcrTimingOptions,
} from './time';

describe('time utilities for upload trim and clip padding', () => {
  it('parses seconds, MM:SS, and HH:MM:SS accurately', () => {
    expect(parseFlexibleTime('')).toEqual({ value: undefined });
    expect(parseFlexibleTime('90')).toEqual({ value: 90 });
    expect(parseFlexibleTime('30:00')).toEqual({ value: 1800 });
    expect(parseFlexibleTime('01:12:05')).toEqual({ value: 4325 });
  });

  it('rejects malformed or out-of-range time strings', () => {
    expect(parseFlexibleTime('-5').error).toBeTruthy();
    expect(parseFlexibleTime('10:75').error).toBeTruthy();
    expect(parseFlexibleTime('1:75:00').error).toBeTruthy();
  });

  it('formats clock time cleanly and validates trim + padding', () => {
    expect(formatClockTime(1800)).toBe('00:30:00');
    expect(
      validateOcrTimingOptions({
        timelineStart: '30:00',
        timelineEnd: '40:00',
        paddingBefore: '10',
        paddingAfter: '5',
      }),
    ).toEqual({
      startTime: 1800,
      endTime: 2400,
      paddingBefore: 10,
      paddingAfter: 5,
    });

    const badOrder = validateOcrTimingOptions({
      timelineStart: '40:00',
      timelineEnd: '30:00',
      paddingBefore: '',
      paddingAfter: '',
    });
    expect(badOrder.error).toContain('after start time');
  });
});

