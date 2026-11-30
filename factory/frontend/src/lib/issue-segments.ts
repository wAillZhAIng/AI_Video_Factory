import type { IssueSegment } from "@/lib/types";

const frame = (value: unknown): value is number => Number.isSafeInteger(value) && (value as number) >= 0;
const seconds = (value: unknown): value is number => typeof value === "number" && Number.isFinite(value) && value >= 0;

function formatTime(value: number): string {
  const milliseconds = Math.round(value * 1000);
  return `${String(Math.floor(milliseconds / 60000)).padStart(2, "0")}:${String(Math.floor(milliseconds % 60000 / 1000)).padStart(2, "0")}.${String(milliseconds % 1000).padStart(3, "0")}`;
}

export function resolveIssueSegment(segment: IssueSegment, fps?: number) {
  const first = segment.start_frame;
  const exclusive = frame(segment.end_frame_exclusive) ? segment.end_frame_exclusive
    : frame(segment.end_frame) && segment.end_frame < Number.MAX_SAFE_INTEGER ? segment.end_frame + 1 : undefined;
  const frameRange = frame(first) && frame(exclusive) && exclusive > first
    ? { start_frame: first, end_frame_exclusive: exclusive } : undefined;
  const realTimes = seconds(segment.start) && seconds(segment.end) && segment.end >= segment.start;
  const canConvert = frameRange && seconds(fps) && fps > 0;
  const start = realTimes ? segment.start! : canConvert ? frameRange.start_frame / fps : null;
  const end = realTimes ? segment.end! : canConvert ? frameRange.end_frame_exclusive / fps : null;
  const label = start !== null && end !== null ? `${formatTime(start)} – ${formatTime(end)}`
    : frameRange ? `第 ${frameRange.start_frame}–${frameRange.end_frame_exclusive - 1} 帧` : "时间未知";
  return { start, end, label, frameRange };
}
