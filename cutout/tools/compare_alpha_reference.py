#!/usr/bin/env python3
"""Compare two transparent videos without asserting an arbitrary parity gate."""
from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import tempfile
from fractions import Fraction
from pathlib import Path

import cv2
import numpy as np


def frame_alpha_metrics(reference: np.ndarray, candidate: np.ndarray, *, threshold: int = 128,
                        boundary_tolerance: int = 2) -> dict:
    if reference.dtype != np.uint8 or candidate.dtype != np.uint8:
        raise ValueError("alpha frames must be uint8")
    if reference.ndim != 2 or candidate.ndim != 2 or reference.shape != candidate.shape:
        raise ValueError("alpha frames must be same-sized two-dimensional arrays")
    if not 0 <= threshold <= 255 or boundary_tolerance < 0:
        raise ValueError("threshold must be 0..255 and boundary tolerance must be non-negative")

    ref = reference.astype(np.float32) / 255.0
    got = candidate.astype(np.float32) / 255.0
    mae = float(np.mean(np.abs(ref - got)))
    rmse = float(np.sqrt(np.mean(np.square(ref - got))))
    ref_binary = reference >= threshold
    got_binary = candidate >= threshold
    union = np.count_nonzero(ref_binary | got_binary)
    intersection = np.count_nonzero(ref_binary & got_binary)
    iou = float(intersection / union) if union else 1.0

    kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (3, 3))
    ref_edge = ref_binary ^ cv2.erode(ref_binary.astype(np.uint8), kernel).astype(bool)
    got_edge = got_binary ^ cv2.erode(got_binary.astype(np.uint8), kernel).astype(bool)
    ref_count, got_count = int(ref_edge.sum()), int(got_edge.sum())
    if ref_count == 0 and got_count == 0:
        boundary_precision = boundary_recall = boundary_f1 = 1.0
    elif ref_count == 0 or got_count == 0:
        boundary_precision = boundary_recall = boundary_f1 = 0.0
    else:
        distance_to_ref = cv2.distanceTransform((~ref_edge).astype(np.uint8), cv2.DIST_L2, 3)
        distance_to_got = cv2.distanceTransform((~got_edge).astype(np.uint8), cv2.DIST_L2, 3)
        boundary_precision = float(np.mean(distance_to_ref[got_edge] <= boundary_tolerance))
        boundary_recall = float(np.mean(distance_to_got[ref_edge] <= boundary_tolerance))
        denom = boundary_precision + boundary_recall
        boundary_f1 = (2.0 * boundary_precision * boundary_recall / denom) if denom else 0.0
    return {
        "alpha_mae": mae,
        "alpha_rmse": rmse,
        "binary_iou": iou,
        "boundary_precision": boundary_precision,
        "boundary_recall": boundary_recall,
        "boundary_f1": boundary_f1,
        "reference_foreground_coverage": float(ref_binary.mean()),
        "candidate_foreground_coverage": float(got_binary.mean()),
        "mean_absolute_alpha_change_reference": None,
        "mean_absolute_alpha_change_candidate": None,
        "temporal_change_mae": None,
    }


def normalize_luma_alpha(reference_luma: np.ndarray, *, black: int = 16, white: int = 235) -> np.ndarray:
    """Convert a video-range grayscale matte carrier into an 8-bit Alpha mask."""
    if reference_luma.dtype != np.uint8 or reference_luma.ndim != 2:
        raise ValueError("reference luma must be a two-dimensional uint8 array")
    if not (0 <= black < white <= 255):
        raise ValueError("luma black/white levels must satisfy 0 <= black < white <= 255")
    normalized = (reference_luma.astype(np.float32) - black) * (255.0 / (white - black))
    return np.rint(np.clip(normalized, 0.0, 255.0)).astype(np.uint8)


def _stream_info(path: Path, ffprobe: str) -> dict:
    result = subprocess.run(
        [ffprobe, "-v", "error", "-select_streams", "v:0", "-show_frames", "-show_entries",
         "stream=width,height,avg_frame_rate,codec_name,time_base:frame=best_effort_timestamp,pkt_duration", "-of", "json", str(path)],
        capture_output=True, text=True, errors="replace", check=True,
    )
    payload = json.loads(result.stdout)
    streams = payload.get("streams") or []
    if not streams:
        raise ValueError(f"no video stream in {path}")
    stream = streams[0]
    fps_text = stream.get("avg_frame_rate")
    fps = Fraction(fps_text) if fps_text and fps_text != "0/0" else None
    width, height = int(stream.get("width") or 0), int(stream.get("height") or 0)
    if width <= 0 or height <= 0 or not fps or fps <= 0:
        raise ValueError(f"invalid video dimensions or frame rate in {path}")
    base = Fraction(stream.get('time_base') or '0')
    frames = payload.get('frames') or []
    try:
        pts = [int(frame['best_effort_timestamp']) for frame in frames]
    except (KeyError,TypeError,ValueError) as error:
        raise ValueError(f'video lacks complete integer frame PTS: {path}') from error
    if base <= 0 or not pts or any(a >= b for a,b in zip(pts,pts[1:])):
        raise ValueError(f'video has invalid/nonmonotonic frame PTS: {path}')
    origin = pts[0]
    relative = [value-origin for value in pts]
    return {"width":width,"height":height,"fps":fps,"codec_name":stream.get("codec_name"),
        'time_base':base,'relative_pts':relative,'relative_seconds':[float(value*base) for value in relative]}


def compare_alpha_videos(reference_path: str | Path, candidate_path: str | Path, *,
                         ffmpeg: str = "ffmpeg", ffprobe: str = "ffprobe",
                         threshold: int = 128, boundary_tolerance: int = 2,
                         reference_mode: str = "alpha", luma_black: int = 16,
                         luma_white: int = 235) -> dict:
    reference = Path(reference_path).expanduser().resolve()
    candidate = Path(candidate_path).expanduser().resolve()
    for path in (reference, candidate):
        if not path.is_file():
            raise FileNotFoundError(path)
    if reference_mode not in {"alpha", "luma-limited", "grayscale-rgb"}:
        raise ValueError("reference_mode must be alpha, luma-limited, or grayscale-rgb")
    if reference_mode == "luma-limited" and not (0 <= luma_black < luma_white <= 255):
        raise ValueError("luma black/white levels must satisfy 0 <= black < white <= 255")
    ref_info, got_info = _stream_info(reference, ffprobe), _stream_info(candidate, ffprobe)
    if (ref_info["width"], ref_info["height"]) != (
            got_info["width"], got_info["height"]):
        raise ValueError(f"reference/candidate stream mismatch: {ref_info} != {got_info}")
    ref_pts,got_pts = ref_info['relative_seconds'],got_info['relative_seconds']
    tolerance = float((ref_info['time_base']+got_info['time_base'])/2)+1e-9
    if len(ref_pts) != len(got_pts):
        raise ValueError('reference/candidate real PTS frame counts differ')
    timing_error = max(abs(a-b) for a,b in zip(ref_pts,got_pts))
    if timing_error > tolerance:
        raise ValueError(f'reference/candidate real PTS mismatch: {timing_error}s > {tolerance}s')
    width, height = ref_info["width"], ref_info["height"]
    reference_frame_size = width * height * (1 if reference_mode == "luma-limited" else 3 if reference_mode == "grayscale-rgb" else 4)
    candidate_frame_size = width * height * 4
    reference_command = [ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin"]
    if reference_mode == "alpha" and ref_info.get("codec_name") == "vp9":
        reference_command += ["-c:v","libvpx-vp9"]
    reference_command += ["-i", str(reference), "-map", "0:v:0", "-fps_mode", "passthrough"]
    if reference_mode == "luma-limited":
        # Jianying can store a matte in neutral-chroma, video-range luma instead
        # of a codec Alpha plane. Extract Y without range expansion first.
        reference_command += ["-vf", "format=yuv444p,extractplanes=y", "-f", "rawvideo",
                              "-pix_fmt", "gray", "pipe:1"]
    elif reference_mode == "grayscale-rgb":
        reference_command += ["-f","rawvideo","-pix_fmt","rgb24","pipe:1"]
    else:
        reference_command += ["-f", "rawvideo", "-pix_fmt", "rgba", "pipe:1"]
    candidate_command = [ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin"]
    if got_info.get("codec_name") == "vp9":
        candidate_command += ["-c:v","libvpx-vp9"]
    candidate_command += ["-i", str(candidate), "-map", "0:v:0", "-fps_mode", "passthrough", "-f", "rawvideo",
                         "-pix_fmt", "rgba", "pipe:1"]
    commands = [reference_command, candidate_command]
    processes = []
    errors = []
    per_frame = []
    previous_ref = previous_got = None
    try:
        for command in commands:
            error_file = tempfile.TemporaryFile()
            errors.append(error_file)
            processes.append(subprocess.Popen(command, stdout=subprocess.PIPE, stderr=error_file))
        frame_index = 0
        while True:
            raw_ref = _read_exact(processes[0].stdout, reference_frame_size)
            raw_got = _read_exact(processes[1].stdout, candidate_frame_size)
            if not raw_ref and not raw_got:
                break
            if len(raw_ref) != reference_frame_size or len(raw_got) != candidate_frame_size:
                raise ValueError(f"videos have different or truncated frame streams at frame {frame_index}")
            if reference_mode == "luma-limited":
                alpha_ref = normalize_luma_alpha(
                    np.frombuffer(raw_ref, dtype=np.uint8).reshape(height, width),
                    black=luma_black, white=luma_white,
                )
            elif reference_mode == "grayscale-rgb":
                alpha_ref = np.frombuffer(raw_ref,dtype=np.uint8).reshape(height,width,3)[:,:,0]
            else:
                rgba_ref = np.frombuffer(raw_ref, dtype=np.uint8).reshape(height, width, 4)
                alpha_ref = rgba_ref[:, :, 3]
            rgba_got = np.frombuffer(raw_got, dtype=np.uint8).reshape(height, width, 4)
            current = frame_alpha_metrics(
                alpha_ref, rgba_got[:, :, 3], threshold=threshold,
                boundary_tolerance=boundary_tolerance,
            )
            if previous_ref is not None:
                ref_delta = float(np.mean(np.abs(
                    alpha_ref.astype(np.int16) - previous_ref.astype(np.int16)
                )) / 255.0)
                got_delta = float(np.mean(np.abs(
                    rgba_got[:, :, 3].astype(np.int16) - previous_got.astype(np.int16)
                )) / 255.0)
                current["mean_absolute_alpha_change_reference"] = ref_delta
                current["mean_absolute_alpha_change_candidate"] = got_delta
                current["temporal_change_mae"] = abs(ref_delta - got_delta)
            if frame_index >= len(ref_pts):
                raise ValueError('Decoded frame stream exceeds probed real PTS frame count')
            current['reference_time_seconds'] = ref_pts[frame_index]
            current['candidate_time_seconds'] = got_pts[frame_index]
            per_frame.append(current)
            previous_ref = alpha_ref.copy()
            previous_got = rgba_got[:, :, 3].copy()
            frame_index += 1
        for process, error_file in zip(processes, errors):
            process.stdout.close()
            return_code = process.wait()
            if return_code:
                error_file.seek(0)
                detail = error_file.read().decode("utf-8", "replace")[-1000:]
                raise RuntimeError(f"FFmpeg decode failed with exit {return_code}: {detail}")
        if not per_frame:
            raise ValueError("the reference and candidate contain no decodable frames")
        if len(per_frame) != len(ref_pts):
            raise ValueError("Decoded frame count differs from probed real PTS; no CFR duplication is permitted")
    finally:
        for process in processes:
            if process.poll() is None:
                process.kill()
                process.wait()
        for error_file in errors:
            error_file.close()

    def mean(key):
        values = [row[key] for row in per_frame if row[key] is not None]
        return float(np.mean(values)) if values else None

    metrics = ["alpha_mae", "alpha_rmse", "binary_iou", "boundary_precision",
               "boundary_recall", "boundary_f1", "reference_foreground_coverage",
               "candidate_foreground_coverage", "mean_absolute_alpha_change_reference",
               "mean_absolute_alpha_change_candidate", "temporal_change_mae"]
    return {
        "status": "compared_unrated",
        "parity_decision": None,
        "reference": str(reference),
        "candidate": str(candidate),
        "stream": {"width": width, "height": height, "fps": str(ref_info["fps"]),
                   "frames": len(per_frame)},
        'timing_verification':{'reference_time_base':str(ref_info['time_base']),
            'candidate_time_base':str(got_info['time_base']),'frames_compared':len(ref_pts),
            'max_pts_error_seconds':timing_error,'allowed_container_quantization_seconds':tolerance,
            'decoder_fps_mode':'passthrough'},
        "threshold": threshold,
        "boundary_tolerance_pixels": boundary_tolerance,
        "reference_mode": reference_mode,
        "reference_luma_normalization": ({"black": luma_black, "white": luma_white,
                                          "formula": "round(255 * clamp((Y - black) / (white - black), 0, 1))"}
                                         if reference_mode == "luma-limited" else None),
        "aggregate": {key: mean(key) for key in metrics},
        "per_frame": per_frame,
        "note": "Metrics are evidence for review, not an automatic claim of parity.",
    }


def _read_exact(pipe, size: int) -> bytes:
    chunks = bytearray()
    while len(chunks) < size:
        chunk = pipe.read(size - len(chunks))
        if not chunk:
            break
        chunks.extend(chunk)
    return bytes(chunks)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--reference", required=True, type=Path,
                        help="transparent output exported by the reference app")
    parser.add_argument("--candidate", required=True, type=Path,
                        help="transparent output from the independent backend")
    parser.add_argument("--ffmpeg", default=shutil.which("ffmpeg") or "ffmpeg")
    parser.add_argument("--ffprobe", default=shutil.which("ffprobe") or "ffprobe")
    parser.add_argument("--threshold", type=int, default=128)
    parser.add_argument("--boundary-tolerance", type=int, default=2)
    parser.add_argument("--reference-mode", choices=("alpha", "luma-limited", "grayscale-rgb"), default="alpha",
                        help="reference carries codec Alpha, or a video-range grayscale matte in Y")
    parser.add_argument("--luma-black", type=int, default=16)
    parser.add_argument("--luma-white", type=int, default=235)
    parser.add_argument("--report", type=Path)
    args = parser.parse_args(argv)
    result = compare_alpha_videos(
        args.reference, args.candidate, ffmpeg=args.ffmpeg, ffprobe=args.ffprobe,
        threshold=args.threshold, boundary_tolerance=args.boundary_tolerance,
        reference_mode=args.reference_mode, luma_black=args.luma_black,
        luma_white=args.luma_white,
    )
    encoded = json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False)
    if args.report:
        args.report.expanduser().resolve().write_text(encoded + "\n", encoding="utf-8")
    print(encoded)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
