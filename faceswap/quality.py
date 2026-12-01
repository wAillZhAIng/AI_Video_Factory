"""Hard quality gate for a swapped video; never trusts the encoder's exit status alone."""
from __future__ import annotations

import subprocess


def count_frames(path: str, ffprobe: str = "ffprobe") -> int:
    out = subprocess.run([ffprobe, "-v", "error", "-count_frames", "-select_streams", "v:0", "-show_entries",
                          "stream=nb_read_frames", "-of", "csv=p=0", path], capture_output=True, text=True)
    try:
        return int(out.stdout.strip().split(",")[0])
    except (ValueError, IndexError):
        return -1


def full_decode(path: str, ffmpeg: str = "ffmpeg") -> bool:
    return subprocess.run([ffmpeg, "-v", "error", "-xerror", "-i", path, "-f", "null", "-"],
                          capture_output=True).returncode == 0


def verify_output(source: str, output: str, source_info: dict, output_info: dict, swap_stats: dict) -> dict:
    problems = []
    if not full_decode(output):
        problems.append("OUTPUT_NOT_DECODABLE")
    if output_info["width"] % 2 or output_info["height"] % 2:
        problems.append("ODD_DIMENSIONS")
    if (output_info["width"], output_info["height"]) != (swap_stats["width"], swap_stats["height"]):
        problems.append("DIMENSIONS_CHANGED")
    frames_out = count_frames(output)
    if frames_out < 0 or abs(frames_out - swap_stats["total"]) > 1:
        problems.append(f"FRAME_COUNT_MISMATCH:{frames_out}/{swap_stats['total']}")
    if abs(output_info["duration"] - source_info["duration"]) > .15 and source_info["duration"]:
        problems.append("DURATION_MISMATCH")
    if source_info["audio"] and not output_info["audio"]:
        problems.append("AUDIO_LOST")
    if output_info["fps"] != source_info["fps"]:
        problems.append("FPS_CHANGED")
    total = max(1, swap_stats["total"])
    coverage = swap_stats["swapped"] / total
    return {"ok": not problems, "problems": problems, "frames_out": frames_out,
            "swap_coverage_ratio": round(coverage, 4)}
