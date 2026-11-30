"""Derive receipt evidence for a Jianying fine-matting export.

This worker intentionally has no relationship to a local cutout model, a
manual editor path, or the old Comfy worker.  It only proves that the RGB and
Alpha masters already exported by Jianying have matching presentation clocks
and decoded pixel identities before Factory registers them.
"""
from __future__ import annotations

import argparse
import bisect
import json
import sys
from pathlib import Path


BACKEND_ROOT = Path(__file__).resolve().parents[2]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from app.integrations.media_contract import decoded_frame_hashes, digest, frame_timestamps, probe


def _write_json(path: Path, value) -> None:
    """Atomically publish evidence only after the complete computation passes."""
    path = Path(path)
    temporary = path.with_suffix(path.suffix + ".part")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(path)


def derive(directory: Path) -> None:
    """Create the frame and timeline evidence for one immutable export pair."""
    directory = Path(directory).resolve()
    rgb, alpha = directory / "RGB.mkv", directory / "Alpha.mkv"
    if not rgb.is_file() or not alpha.is_file():
        raise ValueError("JIANYING_EXPORT_TRACKS_MISSING")
    media = probe(rgb)
    rgb_pts, alpha_pts = frame_timestamps(rgb), frame_timestamps(alpha)
    if (not rgb_pts or rgb_pts != alpha_pts or len(rgb_pts) != media["frame_count"]
            or any(abs(at - index / media["fps"]) > .0015 for index, at in enumerate(rgb_pts))):
        raise ValueError("JIANYING_EXPORT_PRESENTATION_TIMESTAMPS_MISMATCH")
    if any(after < before for before, after in zip(rgb_pts, rgb_pts[1:])):
        raise ValueError("JIANYING_EXPORT_PRESENTATION_TIMESTAMPS_INVALID")

    # This is deliberately retained as a concrete identity map, even though a
    # Jianying RGB master maps to itself.  Consumers can therefore verify the
    # exported timeline without assuming an unrecorded re-encode or source
    # normalization step.
    elapsed = [at - rgb_pts[0] for at in rgb_pts]
    indices = []
    for at in rgb_pts:
        position = bisect.bisect_left(elapsed, at)
        choices = [index for index in (position - 1, position) if 0 <= index < len(elapsed)]
        indices.append(min(choices, key=lambda index: abs(elapsed[index] - at)))
    hashes = {
        "algorithm": "sha256",
        "rgb_pixel_format": "rgb48le",
        "alpha_pixel_format": "gray16le",
        "rgb": decoded_frame_hashes(rgb, "rgb48le"),
        "alpha": decoded_frame_hashes(alpha, "gray16le"),
    }
    if len(hashes["rgb"]) != media["frame_count"] or len(hashes["alpha"]) != media["frame_count"]:
        raise ValueError("JIANYING_EXPORT_DECODED_HASH_COUNT_MISMATCH")
    mapping = {
        "source_sha256": digest(rgb),
        "original": media,
        "normalized": media,
        "normalization_applied": False,
        "reason": "Jianying fine-matting exported RGB/Alpha; actual decoded presentation timestamps",
        "original_frame_timestamps_s": rgb_pts,
        "normalized_to_source_frame": indices,
        "normalized_frame_timestamps_s": rgb_pts,
        "alpha_frame_timestamps_s": alpha_pts,
    }
    _write_json(directory / "frame_hashes.json", hashes)
    _write_json(directory / "time_mapping.json", mapping)
    _write_json(directory / "import_evidence.json", {
        "media": media,
        "presentation_timestamps_verified": True,
        "cutout_inference_executions": 0,
    })


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--directory", required=True, type=Path)
    arguments = parser.parse_args()
    derive(arguments.directory)


if __name__ == "__main__":
    main()
