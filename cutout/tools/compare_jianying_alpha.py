"""Compare a local Jianying cache with a source-bound VideoFusion Alpha receipt."""

import argparse
from dataclasses import dataclass
from decimal import Decimal
from fractions import Fraction
from hashlib import file_digest
import json
from pathlib import Path
import re
import subprocess
import sys

import numpy as np


@dataclass(frozen=True)
class Timeline:
    width: int
    height: int
    pts_us: tuple[int, ...]
    tick_us: int
    rotation: int
    codec: str
    tagged_alpha: bool


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def sha256(path):
    with path.open("rb") as file:
        return file_digest(file, "sha256").hexdigest()


def video_timeline(path, ffprobe):
    path = path.resolve(strict=True)
    command = [ffprobe, "-v", "error", "-select_streams", "v:0", "-of", "json"]
    # Older FFprobe builds lack the stream_side_data selector. Read the stream
    # separately so both older and current builds expose any display rotation.
    metadata = subprocess.check_output([*command, "-show_streams", str(path)])
    frames = subprocess.check_output([
        *command, "-show_entries", "frame=best_effort_timestamp_time", str(path),
    ])
    streams = json.loads(metadata).get("streams", [])
    if len(streams) != 1:
        raise ValueError(f"Missing video stream in {path.name}")
    stream = streams[0]
    rotations = [item["rotation"] for item in stream.get("side_data_list", []) if "rotation" in item]
    tags = stream.get("tags", {})
    return Timeline(
        stream["width"], stream["height"],
        tuple(round(Decimal(frame["best_effort_timestamp_time"]) * 1_000_000)
              for frame in json.loads(frames).get("frames", [])),
        max(1, round(Fraction(stream["time_base"]) * 1_000_000)),
        int(rotations[0] if rotations else tags.get("rotate", 0)) % 360,
        stream["codec_name"], {key.casefold(): value for key, value in tags.items()}.get("alpha_mode") == "1",
    )


def cache_timeline(root):
    index = read_json(root / "mocf")
    parts = index["data"].removesuffix(",").split(",")
    if not all(re.fullmatch(r"0|[1-9][0-9]*", part) for part in parts):
        raise ValueError("Invalid mask timestamps")
    timestamps = tuple(map(int, parts))
    if (index["desc"]["num"] != len(timestamps) or len(timestamps) < 2
            or tuple(sorted(set(timestamps))) != timestamps):
        raise ValueError("Mask timestamps or count are inconsistent")
    ranges = read_json(root / "matting_result.json")["result_time_range"]
    if len(ranges) != 1 or ranges[0]["start"] != 0 or timestamps[0] != 0:
        raise ValueError("Expected one full-clip matte starting at zero")
    last_gap = timestamps[-1] - timestamps[-2]
    if not timestamps[-1] < ranges[0]["end"] <= timestamps[-1] + 2 * last_gap:
        raise ValueError("Mask range does not cover the last frame")
    names = set(parts)
    for folder in ("mask", "maskinfo"):
        if {entry.name for entry in (root / folder).iterdir()} != names:
            raise ValueError(f"Unexpected or missing entries in {folder}")
    return timestamps


def require_aligned(cache_pts, timeline, label):
    pts = timeline.pts_us
    if len(cache_pts) != len(pts) or any(a >= b for a, b in zip(pts, pts[1:])):
        raise ValueError(f"{label} frame count or PTS order differs from the cache")
    # Allow the container's timestamp rounding, capped below a quarter frame.
    allowance = min(timeline.tick_us + 2, min(b - a for a, b in zip(cache_pts, cache_pts[1:])) / 4)
    largest_error = max(abs(a - b) for a, b in zip(cache_pts, pts))
    if largest_error > allowance:
        raise ValueError(f"{label} and cache PTS differ by {largest_error} us")
    return largest_error


def read_mask(root, timestamp, expected_size=None):
    box = read_json(root / "maskinfo" / str(timestamp))["boundingBox"]
    width, height = box["width"], box["height"]
    if (not all(type(n) is int and 0 < n <= 4096 for n in (width, height))
            or expected_size is not None and expected_size != (width, height)):
        raise ValueError("Inconsistent mask dimensions")
    raw = (root / "mask" / str(timestamp)).read_bytes()
    if len(raw) != width * height:
        raise ValueError(f"Invalid raw mask size at {timestamp} us")
    coordinates = tuple(box[key] for key in ("left", "top", "right", "bottom"))
    x1, y1, x2, y2 = coordinates
    if not (0 <= x1 <= x2 <= 1 and 0 <= y1 <= y2 <= 1):
        raise ValueError(f"Invalid mask bounding box at {timestamp} us")
    frame = np.frombuffer(raw, dtype=np.uint8).reshape(height, width)
    rows, columns = np.nonzero(frame)
    error = None
    if len(rows):
        # The enclosing box is independent evidence for the decoded row order.
        measured = (columns.min() / width, rows.min() / height,
                    (columns.max() + 1) / width, (rows.max() + 1) / height)
        error = float(max(abs(a - b) for a, b in zip(measured, coordinates)))
    return frame, error


def frame_scores(reference, candidate):
    delta = np.abs(np.subtract(reference, candidate, dtype=np.int16))
    ref_binary, cand_binary = reference >= 128, candidate >= 128
    union = np.count_nonzero(ref_binary | cand_binary)
    intersection = np.count_nonzero(ref_binary & cand_binary)
    return float(delta.mean() / 255), intersection / union if union else 1.0, ref_binary, cand_binary


def compare_frames(root, timestamps, candidate, width, height, ffmpeg):
    command = [
        ffmpeg, "-v", "error", "-nostdin", "-noautorotate", "-c:v", "libvpx-vp9",
        "-i", str(candidate.resolve(strict=True)), "-map", "0:v:0",
        "-vf", f"alphaextract,scale={width}:{height}:flags=area",
        "-fps_mode", "passthrough", "-f", "rawvideo", "-pix_fmt", "gray", "pipe:1",
    ]
    previous = None
    rows, bbox_errors, temporal_errors = [], [], []
    with subprocess.Popen(command, stdout=subprocess.PIPE) as decoder:
        try:
            for timestamp in timestamps:
                reference, bbox_error = read_mask(root, timestamp, (width, height))
                raw = decoder.stdout.read(width * height)
                if len(raw) != width * height:
                    raise ValueError(f"Candidate Alpha decoding stopped at {timestamp} us")
                pixels = np.frombuffer(raw, dtype=np.uint8).reshape(height, width)
                mae, iou, ref_binary, cand_binary = frame_scores(reference, pixels)
                rows.append({"timestamp_us": timestamp, "alpha_mae": mae, "foreground_iou": iou})
                if bbox_error is not None:
                    bbox_errors.append(bbox_error)
                if previous is not None:
                    ref_changes = ref_binary ^ previous[0]
                    cand_changes = cand_binary ^ previous[1]
                    temporal_errors.append(float((ref_changes ^ cand_changes).mean()))
                previous = ref_binary, cand_binary
            if decoder.stdout.read(1):
                raise ValueError("Candidate contains more frames than the cache")
        except BaseException:
            if decoder.poll() is None:
                decoder.terminate()
            raise
        if decoder.wait():
            raise ValueError("Candidate Alpha decoding failed")
    if not bbox_errors or float(np.percentile(bbox_errors, 95)) > 0.05:
        raise ValueError("The cache bounding boxes do not support the assumed mask pixel order")
    return {
        "alpha_mae": float(np.mean([row["alpha_mae"] for row in rows])),
        "mean_foreground_iou_alpha_ge_128": float(np.mean([row["foreground_iou"] for row in rows])),
        "mean_changed_pixel_disagreement_alpha_ge_128": float(np.mean(temporal_errors)),
        "identical_on_comparison_grid": not any(row["alpha_mae"] for row in rows),
        "worst_frames": sorted(rows, key=lambda row: -row["alpha_mae"])[:5],
        "cache_bbox_error_p95": float(np.percentile(bbox_errors, 95)),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cache", type=Path, required=True)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--reference-source-sha256", required=True,
                        help="Recorded SHA-256 of the original used to create this exact cache")
    parser.add_argument("--candidate", type=Path, required=True)
    parser.add_argument("--receipt", type=Path, required=True)
    parser.add_argument("--reference-mode", default="unverified")
    parser.add_argument("--ffmpeg", default="ffmpeg")
    parser.add_argument("--ffprobe", default="ffprobe")
    args = parser.parse_args()
    try:
        original_sha = sha256(args.source)
        candidate_sha = sha256(args.candidate)
        receipt = read_json(args.receipt)
        if not original_sha == args.reference_source_sha256 == receipt["media_sha256"]:
            raise ValueError("Reference, receipt and original source hashes do not match")
        if candidate_sha != receipt["result_sha256"]:
            raise ValueError("Candidate hash differs from its receipt")
        timestamps = cache_timeline(args.cache)
        source = video_timeline(args.source, args.ffprobe)
        candidate = video_timeline(args.candidate, args.ffprobe)
        if (source.rotation or candidate.rotation
                or (source.width, source.height) != (candidate.width, candidate.height)):
            raise ValueError("Source and candidate must have the same raster dimensions and zero rotation")
        if candidate.codec != "vp9" or not candidate.tagged_alpha:
            raise ValueError("Candidate must be a VP9 stream tagged with Alpha")
        source_error = require_aligned(timestamps, source, "Source")
        candidate_error = require_aligned(timestamps, candidate, "Candidate")
        first, _ = read_mask(args.cache, timestamps[0])
        height, width = first.shape
        metrics = compare_frames(args.cache, timestamps, args.candidate, width, height, args.ffmpeg)
    except (OSError, ValueError, KeyError, TypeError, subprocess.CalledProcessError) as exc:
        parser.error(str(exc))
    print(json.dumps({
        "source_sha256": original_sha,
        "candidate_sha256": candidate_sha,
        "reference_mode": args.reference_mode,
        "reference_source_binding": "provided source hash; cache metadata has no source hash",
        "frames": len(timestamps),
        "grid": [width, height],
        "grid_policy": "area resampling candidate Alpha to full-frame cache grid",
        "source_pts_max_error_us": source_error,
        "candidate_pts_max_error_us": candidate_error,
        **metrics,
    }, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
