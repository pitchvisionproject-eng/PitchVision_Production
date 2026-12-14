import { useMemo, type Dispatch, type SetStateAction } from 'react';
import {
  DEFAULT_CLIP_PADDING_AFTER,
  DEFAULT_CLIP_PADDING_BEFORE,
  formatClockTime,
  parseFlexibleTime,
} from '../../utils/time';

interface OcrTimingFieldsProps {
  timelineStart: string;
  timelineEnd: string;
  paddingBefore: string;
  paddingAfter: string;
  onTimelineStartChange: Dispatch<SetStateAction<string>>;
  onTimelineEndChange: Dispatch<SetStateAction<string>>;
  onPaddingBeforeChange: Dispatch<SetStateAction<string>>;
  onPaddingAfterChange: Dispatch<SetStateAction<string>>;
  disabled?: boolean;
}

export default function OcrTimingFields({
  timelineStart,
  timelineEnd,
  paddingBefore,
  paddingAfter,
  onTimelineStartChange,
  onTimelineEndChange,
  onPaddingBeforeChange,
  onPaddingAfterChange,
  disabled = false,
}: OcrTimingFieldsProps) {
  const trimPreview = useMemo(() => {
    const s = parseFlexibleTime(timelineStart, 'Start');
    const e = parseFlexibleTime(timelineEnd, 'End');
    if (s.error) return s.error;
    if (e.error) return e.error;
    if (s.value === undefined && e.value === undefined) return null;
    if (s.value !== undefined && e.value !== undefined) {
      if (e.value <= s.value) return 'End time must be after start time.';
      const span = e.value - s.value;
      const mins = Math.floor(span / 60);
      const secs = Math.round(span % 60);
      return `Trim window: ${formatClockTime(s.value)} → ${formatClockTime(e.value)} (${mins}m ${secs}s)`;
    }
    if (s.value !== undefined) {
      return `Starts at ${formatClockTime(s.value)} (${s.value}s) to end of video`;
    }
    return `Starts at 00:00:00 → stops at ${formatClockTime(e.value!)} (${e.value}s)`;
  }, [timelineStart, timelineEnd]);

  return (
    <div className="space-y-3">
      <div>
        <p className="text-xs font-medium text-slate-400">Custom timeline trim (optional)</p>
        <p className="text-xs text-slate-500">
          Scan and keep highlights strictly within this range. Accepts seconds, <code className="text-slate-300">MM:SS</code> (e.g. <code className="text-slate-300">30:00</code>), or <code className="text-slate-300">HH:MM:SS</code>.
        </p>
        <div className="mt-2 grid grid-cols-2 gap-3">
          <input
            type="text"
            value={timelineStart}
            onChange={(e) => onTimelineStartChange(e.target.value)}
            placeholder="Start (e.g. 30:00 or 1800)"
            className="w-full rounded-lg border border-slate-700 bg-slate-900 px-3 py-2 text-sm text-slate-100 placeholder:text-slate-500 focus:border-blue-500 focus:outline-none disabled:opacity-60"
            disabled={disabled}
          />
          <input
            type="text"
            value={timelineEnd}
            onChange={(e) => onTimelineEndChange(e.target.value)}
            placeholder="End (e.g. 40:00 or 2400)"
            className="w-full rounded-lg border border-slate-700 bg-slate-900 px-3 py-2 text-sm text-slate-100 placeholder:text-slate-500 focus:border-blue-500 focus:outline-none disabled:opacity-60"
            disabled={disabled}
          />
        </div>
        {trimPreview ? (
          <p className="mt-1.5 text-xs text-blue-300">{trimPreview}</p>
        ) : null}
      </div>

      <div>
        <p className="text-xs font-medium text-slate-400">Clip padding (optional)</p>
        <p className="text-xs text-slate-500">
          Extra seconds kept before/after each event. Defaults to {DEFAULT_CLIP_PADDING_BEFORE}s before, {DEFAULT_CLIP_PADDING_AFTER}s after (clean action with smooth fades).
        </p>
        <div className="mt-2 grid grid-cols-2 gap-3">
          <input
            type="number"
            min={0}
            max={120}
            step="0.5"
            value={paddingBefore}
            onChange={(e) => onPaddingBeforeChange(e.target.value)}
            placeholder={`Before (seconds, default ${DEFAULT_CLIP_PADDING_BEFORE})`}
            className="w-full rounded-lg border border-slate-700 bg-slate-900 px-3 py-2 text-sm text-slate-100 placeholder:text-slate-500 focus:border-blue-500 focus:outline-none disabled:opacity-60"
            disabled={disabled}
          />
          <input
            type="number"
            min={0}
            max={120}
            step="0.5"
            value={paddingAfter}
            onChange={(e) => onPaddingAfterChange(e.target.value)}
            placeholder={`After (seconds, default ${DEFAULT_CLIP_PADDING_AFTER})`}
            className="w-full rounded-lg border border-slate-700 bg-slate-900 px-3 py-2 text-sm text-slate-100 placeholder:text-slate-500 focus:border-blue-500 focus:outline-none disabled:opacity-60"
            disabled={disabled}
          />
        </div>
      </div>
    </div>
  );
}
