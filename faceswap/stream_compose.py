"""Scheme A engine: one-time RGB foreground analysis cache + streaming face-swap & straight-alpha overlay."""
from __future__ import annotations

import argparse
import fcntl
import functools
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from fractions import Fraction
from pathlib import Path

import cv2
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))

from analyzer import analyze  # noqa: E402
from config import load_config  # noqa: E402
from core import (  # noqa: E402
    Attributes,
    Detector,
    Embedder,
    Enhancer,
    Occluder,
    RegionParser,
    Swapper,
    box_mask,
    fade_by_angle,
    fade_by_visibility,
    iou,
    lab_match,
)
from audio_reconstructor import reconstruct_audio_and_subtitles  # noqa: E402
from face_synthesizer import (  # noqa: E402
    claim_or_pick_pooled_face,
    commit_synthesized_face_claim,
    pick_emergency_fallback_face,
    synthesize,
)
from models import missing  # noqa: E402
from video_variations import (  # noqa: E402
    TARGET_FPS,
    VideoVariationRenderer,
    build_variation_plan,
    reconstruct_timeline_and_finalize,
)


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _face_roi_bounds(inv_m: np.ndarray, width: int, height: int, crop_size: int = 256, pad: int = 2):
    """Clamped bounding box (x0, y0, x1, y1) of the warped crop quad, or None if empty."""
    corners = np.array([[0, 0, 1], [crop_size, 0, 1], [crop_size, crop_size, 1], [0, crop_size, 1]], dtype=np.float32)
    pts = (np.asarray(inv_m, dtype=np.float32) @ corners.T).T
    x0 = max(0, int(np.floor(pts[:, 0].min())) - pad)
    y0 = max(0, int(np.floor(pts[:, 1].min())) - pad)
    x1 = min(width, int(np.ceil(pts[:, 0].max())) + pad)
    y1 = min(height, int(np.ceil(pts[:, 1].max())) + pad)
    if x1 <= x0 or y1 <= y0:
        return None
    return x0, y0, x1, y1


def _roi_matrix(inv_m: np.ndarray, bounds) -> np.ndarray:
    shifted = np.asarray(inv_m, dtype=np.float32).copy()
    shifted[0, 2] -= bounds[0]
    shifted[1, 2] -= bounds[1]
    return shifted


def _blend_roi(fg: np.ndarray, patch_roi: np.ndarray, m3_roi: np.ndarray, bounds) -> None:
    x0, y0, x1, y1 = bounds
    roi = fg[y0:y1, x0:x1].astype(np.float32)
    fg[y0:y1, x0:x1] = np.clip(roi * (1.0 - m3_roi) + patch_roi.astype(np.float32) * m3_roi, 0, 255).astype(np.uint8)


@functools.lru_cache(maxsize=4)
def _supports_videotoolbox(ffmpeg: str = "ffmpeg") -> bool:
    if sys.platform != "darwin":
        return False
    try:
        out = subprocess.run([ffmpeg, "-hide_banner", "-encoders"], capture_output=True, text=True, timeout=15).stdout
    except (OSError, subprocess.SubprocessError):
        return False
    return "h264_videotoolbox" in out


def _build_encode_cmd(width: int, height: int, rate: Fraction, frame_count: int, crf: int, output_path,
                      *, use_videotoolbox: bool | None = None, ffmpeg: str = "ffmpeg") -> list[str]:
    if use_videotoolbox is None:
        use_videotoolbox = _supports_videotoolbox(ffmpeg)
    rate_text = f"{rate.numerator}/{rate.denominator}"
    if use_videotoolbox:
        codec = ["-c:v", "h264_videotoolbox", "-q:v", str(max(45, min(85, round(100 - crf * 1.8)))), "-bf", "0"]
    else:
        codec = ["-c:v", "libx264", "-preset", "veryfast", "-crf", str(crf)]
    return [
        ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
        "-f", "rawvideo", "-pix_fmt", "bgr24", "-s", f"{width}x{height}", "-r", rate_text, "-i", "-",
        "-an", "-frames:v", str(frame_count), "-fps_mode", "passthrough",
        "-enc_time_base", f"{rate.denominator}/{rate.numerator}",
        "-video_track_timescale", str(rate.numerator),
        *codec,
        "-pix_fmt", "yuv420p", "-movflags", "+faststart", str(output_path),
    ]


def _analysis_cache_key(rgb_sha256: str, config: dict, stride: int, *, target_fps: float | None = None) -> str:
    payload = {
        "v": 2 if target_fps is not None else 1,
        "rgb_sha256": rgb_sha256,
        "stride": stride,
        "multi_host_mode": config["multi_host_mode"],
        "reference_similarity": float(config["reference_similarity"]),
        "cluster_similarity": float(config["cluster_similarity"]),
        "yaw_fade_start_deg": float(config["yaw_fade_start_deg"]),
        "yaw_fade_end_deg": float(config["yaw_fade_end_deg"]),
        "occlusion_full_visible": float(config["occlusion_full_visible"]),
        "occlusion_skip_visible": float(config["occlusion_skip_visible"]),
        "mask_blur": float(config["mask_blur"]),
    }
    if target_fps is not None:
        payload["target_fps"] = round(float(target_fps), 3)
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()[:24]


def _ffmpeg_reader(path: Path, width: int, height: int, *, pix_fmt: str, vf: str | None = None, ffmpeg: str = "ffmpeg"):
    del width, height
    cmd = [str(ffmpeg), "-hide_banner", "-loglevel", "error", "-i", str(path)]
    if vf:
        cmd.extend(["-vf", vf])
    cmd.extend(["-f", "rawvideo", "-pix_fmt", pix_fmt, "-"])
    # Disk-backed anonymous temp file avoids 64 KB OS pipe stderr deadlocks on long clips.
    err_file = tempfile.TemporaryFile()
    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=err_file)
    except Exception:
        err_file.close()
        raise
    proc._err_file = err_file  # type: ignore[attr-defined]
    return proc


def _reap_proc_with_err(proc: subprocess.Popen, *, timeout_s: float = 45.0) -> tuple[int, str]:
    if proc.stdin:
        try:
            proc.stdin.close()
        except OSError:
            pass
    if proc.stdout:
        try:
            proc.stdout.close()
        except OSError:
            pass
    try:
        rc = proc.wait(timeout=timeout_s)
    except subprocess.TimeoutExpired:
        proc.kill()
        rc = proc.wait()
    err_text = ""
    err_file = getattr(proc, "_err_file", None)
    if err_file is not None:
        try:
            err_file.seek(0)
            err_text = err_file.read().decode(errors="replace")
        except OSError:
            err_text = ""
        finally:
            try:
                err_file.close()
            except OSError:
                pass
    elif proc.stderr:
        try:
            err_text = proc.stderr.read().decode(errors="replace")
        except OSError:
            err_text = ""
        finally:
            try:
                proc.stderr.close()
            except OSError:
                pass
    return rc, err_text


def _read_exact(stream, size: int) -> bytes | None:
    chunks = []
    remaining = size
    while remaining > 0:
        part = stream.read(remaining)
        if not part:
            return None if not chunks else b"".join(chunks)
        chunks.append(part)
        remaining -= len(part)
    return b"".join(chunks)


def ensure_analysis_cache(
    rgb_path: Path,
    rgb_sha256: str,
    frame_count: int,
    width: int,
    height: int,
    fps_value: float,
    config: dict,
    cache_root: Path,
    *,
    target_fps: float | None = None,
    ffmpeg: str = "ffmpeg",
) -> tuple[dict, dict[str, np.ndarray], bool]:
    effective_fps = float(target_fps) if target_fps is not None else float(fps_value)
    stride = max(1, int(config.get("frame_stride_60fps", 2))) if effective_fps >= 50.0 else 1
    key = _analysis_cache_key(rgb_sha256, config, stride, target_fps=target_fps)
    cache_dir = cache_root / key
    meta_path = cache_dir / "analysis_meta.json"
    npz_path = cache_dir / "analysis_frames.npz"
    if meta_path.is_file() and npz_path.is_file():
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        if (meta.get("rgb_sha256") == rgb_sha256
                and meta.get("width") == width and meta.get("height") == height
                and (target_fps is not None or meta.get("frame_count") == frame_count)):
            with np.load(str(npz_path)) as loaded:
                arrays = {name: loaded[name] for name in loaded.files}
            return meta, arrays, True

    cache_root.mkdir(parents=True, exist_ok=True)
    detector, embedder, attributes = Detector(config), Embedder(config), Attributes(config)
    try:
        analysis = analyze(str(rgb_path), config, detector, embedder, attributes)
    except RuntimeError as exc:
        if not str(exc).startswith(("FACESWAP_NO_FACE_FOUND", "FACESWAP_ATTRIBUTES_UNAVAILABLE")):
            raise
        analysis = None

    expected_frames = (
        max(1, int(round((frame_count / max(1.0, fps_value)) * effective_fps)))
        if target_fps is not None and abs(fps_value - effective_fps) > 0.5
        else frame_count
    )

    if analysis is None:
        # Hands/product-only clip: count exact 30fps frames cleanly and pass through without crashing
        frame_bytes = width * height * 3
        fps_vf = f"fps={effective_fps:.6g}" if (target_fps is not None and abs(fps_value - effective_fps) > 0.5) else None
        proc = _ffmpeg_reader(rgb_path, width, height, pix_fmt="bgr24", vf=fps_vf, ffmpeg=ffmpeg)
        frames_read = 0
        try:
            while True:
                raw = _read_exact(proc.stdout, frame_bytes)
                if raw is None:
                    break
                if len(raw) != frame_bytes:
                    raise RuntimeError(f"FACESWAP_RGB_SHORT_READ:{frames_read}/{expected_frames}")
                frames_read += 1
        finally:
            rc, err = _reap_proc_with_err(proc, timeout_s=45.0)
            if rc:
                raise RuntimeError("FACESWAP_RGB_DECODE_FAILED:" + err[-400:])
        if frames_read <= 0:
            raise RuntimeError(f"FACESWAP_RGB_FRAME_MISMATCH:{frames_read}/{expected_frames}")
        num_keyframes = (frames_read + stride - 1) // stride
        meta = {
            "schema": "faceswap.analysis_cache.v2" if target_fps is not None else "faceswap.analysis_cache.v1",
            "cache_key": key,
            "rgb_sha256": rgb_sha256,
            "source_frame_count": frame_count,
            "frame_count": frames_read,
            "num_keyframes": num_keyframes,
            "stride": stride,
            "target_fps": effective_fps,
            "width": width,
            "height": height,
            "gender": "female",
            "age_bucket": "20-29",
            "age_group": "20s",
            "multi_host_detected": False,
            "cluster_count": 0,
            "no_face_passthrough": True,
            "second_gender": None,
            "second_age_group": None,
        }
        arrays = {
            "refs": np.zeros((0, 512), dtype=np.float32),
            "has_face": np.zeros((num_keyframes, 0), dtype=bool),
            "kps": np.zeros((num_keyframes, 0, 5, 2), dtype=np.float32),
            "inv_matrix": np.zeros((num_keyframes, 0, 2, 3), dtype=np.float32),
            "weight": np.zeros((num_keyframes, 0), dtype=np.float32),
            "base_mask_u8": np.zeros((num_keyframes, 0, 256, 256), dtype=np.uint8),
            "occluded": np.zeros((num_keyframes, 0), dtype=np.uint8),
            "profile": np.zeros((num_keyframes, 0), dtype=np.uint8),
        }
        with tempfile.TemporaryDirectory(prefix="." + key + ".", dir=cache_root) as staging:
            sdir = Path(staging)
            np.savez(str(sdir / "analysis_frames.npz"), **arrays)
            (sdir / "analysis_meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
            if cache_dir.exists():
                shutil.rmtree(cache_dir, ignore_errors=True)
            sdir.rename(cache_dir)
        return meta, arrays, False

    occluder, parser = Occluder(config), RegionParser(config)
    refs = [analysis["reference_embedding"].astype(np.float32)]
    second = analysis.get("second")
    if second is not None:
        refs.append(second["embedding"].astype(np.float32))
    num_targets = len(refs)
    capacity = expected_frames + 16
    num_keyframes_cap = (capacity + stride - 1) // stride

    has_face = np.zeros((num_keyframes_cap, num_targets), dtype=bool)
    kps_arr = np.zeros((num_keyframes_cap, num_targets, 5, 2), dtype=np.float32)
    inv_mat_arr = np.zeros((num_keyframes_cap, num_targets, 2, 3), dtype=np.float32)
    weight_arr = np.zeros((num_keyframes_cap, num_targets), dtype=np.float32)
    base_mask_arr = np.zeros((num_keyframes_cap, num_targets, 256, 256), dtype=np.uint8)
    occluded_arr = np.zeros((num_keyframes_cap, num_targets), dtype=np.uint8)
    profile_arr = np.zeros((num_keyframes_cap, num_targets), dtype=np.uint8)

    inner = box_mask(256, float(config["mask_blur"]))
    frame_bytes = width * height * 3
    fps_vf = f"fps={effective_fps:.6g}" if (target_fps is not None and abs(fps_value - effective_fps) > 0.5) else None
    proc = _ffmpeg_reader(rgb_path, width, height, pix_fmt="bgr24", vf=fps_vf, ffmpeg=ffmpeg)
    last_boxes: dict[int, np.ndarray] = {}
    smoothed: dict[int, np.ndarray] = {}

    from core import warp_face  # noqa: E402

    frames_read = 0
    try:
        while True:
            raw = _read_exact(proc.stdout, frame_bytes)
            if raw is None:
                break
            if len(raw) != frame_bytes:
                raise RuntimeError(f"FACESWAP_RGB_SHORT_READ:{frames_read}/{expected_frames}")
            i = frames_read
            frames_read += 1
            if i % stride != 0:
                continue
            k_idx = i // stride
            if k_idx >= len(has_face):
                grow = max(64, len(has_face) // 4)
                has_face = np.concatenate([has_face, np.zeros((grow, num_targets), dtype=bool)], axis=0)
                kps_arr = np.concatenate([kps_arr, np.zeros((grow, num_targets, 5, 2), dtype=np.float32)], axis=0)
                inv_mat_arr = np.concatenate([inv_mat_arr, np.zeros((grow, num_targets, 2, 3), dtype=np.float32)], axis=0)
                weight_arr = np.concatenate([weight_arr, np.zeros((grow, num_targets), dtype=np.float32)], axis=0)
                base_mask_arr = np.concatenate([base_mask_arr, np.zeros((grow, num_targets, 256, 256), dtype=np.uint8)], axis=0)
                occluded_arr = np.concatenate([occluded_arr, np.zeros((grow, num_targets), dtype=np.uint8)], axis=0)
                profile_arr = np.concatenate([profile_arr, np.zeros((grow, num_targets), dtype=np.uint8)], axis=0)
            frame = np.frombuffer(raw, dtype=np.uint8).reshape((height, width, 3))
            faces = detector(frame) or []
            for t_idx, reference in enumerate(refs):
                chosen, best = None, float(config["reference_similarity"])
                for face in faces:
                    face.embedding = face.embedding if face.embedding is not None else embedder(frame, face.kps)
                    sim = float(np.dot(face.embedding, reference))
                    if sim >= best:
                        chosen, best = face, sim
                if chosen is None and t_idx in last_boxes:
                    for face in faces:
                        if iou(face.bbox, last_boxes[t_idx]) > 0.45:
                            face.embedding = face.embedding if face.embedding is not None else embedder(frame, face.kps)
                            if float(np.dot(face.embedding, reference)) >= 0.22:
                                chosen = face
                                break
                if chosen is None:
                    continue
                last_boxes[t_idx] = chosen.bbox
                prev = smoothed.get(t_idx)
                if prev is not None and np.abs(prev - chosen.kps).mean() < 6:
                    chosen.kps = (prev * 0.35 + chosen.kps * 0.65).astype(np.float32)
                smoothed[t_idx] = chosen.kps.copy()

                crop, matrix = warp_face(frame, chosen.kps, "arcface_128", 256)
                occlusion = occluder(crop)
                region = cv2.GaussianBlur(parser(crop), (15, 15), 0)
                base = np.clip(inner * region * occlusion, 0, 1)
                footprint = float((inner * region).sum()) or 1.0
                visible = float(base.sum()) / footprint
                w_angle = fade_by_angle(chosen.yaw, float(config["yaw_fade_start_deg"]), float(config["yaw_fade_end_deg"]))
                w_vis = fade_by_visibility(visible, float(config["occlusion_full_visible"]), float(config["occlusion_skip_visible"]))
                w = w_angle * w_vis
                if w < 1.0:
                    if chosen.yaw > float(config["yaw_fade_start_deg"]):
                        profile_arr[k_idx, t_idx] = 1
                    else:
                        occluded_arr[k_idx, t_idx] = 1
                if w <= 0.0:
                    continue
                has_face[k_idx, t_idx] = True
                kps_arr[k_idx, t_idx] = chosen.kps
                inv_mat_arr[k_idx, t_idx] = cv2.invertAffineTransform(matrix).astype(np.float32)
                weight_arr[k_idx, t_idx] = float(w)
                base_mask_arr[k_idx, t_idx] = np.clip(np.rint(base * 255.0), 0, 255).astype(np.uint8)
    finally:
        rc, err = _reap_proc_with_err(proc, timeout_s=45.0)
        if rc:
            raise RuntimeError("FACESWAP_RGB_DECODE_FAILED:" + err[-400:])
    if frames_read <= 0 or (target_fps is None and frames_read != frame_count):
        raise RuntimeError(f"FACESWAP_RGB_FRAME_MISMATCH:{frames_read}/{expected_frames}")

    num_keyframes = (frames_read + stride - 1) // stride
    meta = {
        "schema": "faceswap.analysis_cache.v2" if target_fps is not None else "faceswap.analysis_cache.v1",
        "cache_key": key,
        "rgb_sha256": rgb_sha256,
        "source_frame_count": frame_count,
        "frame_count": frames_read,
        "num_keyframes": num_keyframes,
        "stride": stride,
        "target_fps": effective_fps,
        "width": width,
        "height": height,
        "gender": analysis["gender"],
        "age_bucket": analysis["age_bucket"],
        "age_group": analysis["age_group"],
        "multi_host_detected": analysis["multi_host_detected"],
        "cluster_count": analysis["cluster_count"],
        "second_gender": second["gender"] if second else None,
        "second_age_group": second["age_group"] if second else None,
    }
    arrays = {
        "refs": np.stack(refs).astype(np.float32),
        "has_face": has_face[:num_keyframes],
        "kps": kps_arr[:num_keyframes],
        "inv_matrix": inv_mat_arr[:num_keyframes],
        "weight": weight_arr[:num_keyframes],
        "base_mask_u8": base_mask_arr[:num_keyframes],
        "occluded": occluded_arr[:num_keyframes],
        "profile": profile_arr[:num_keyframes],
    }

    with tempfile.TemporaryDirectory(prefix="." + key + ".", dir=cache_root) as staging:
        sdir = Path(staging)
        np.savez(str(sdir / "analysis_frames.npz"), **arrays)
        (sdir / "analysis_meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
        if cache_dir.exists():
            shutil.rmtree(cache_dir, ignore_errors=True)
        sdir.rename(cache_dir)
    return meta, arrays, False


def _fg30_cache_key(rgb_sha256: str, alpha_sha256: str, width: int, height: int, target_fps: float) -> str:
    raw = f"fg30.v1:{rgb_sha256}:{alpha_sha256}:{width}x{height}:{round(float(target_fps), 3)}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


def _prune_fg30_cache(fg_root: Path, keep_key: str, max_entries: int) -> None:
    if max_entries < 1 or not fg_root.is_dir():
        return
    dirs = []
    for item in fg_root.iterdir():
        if not item.is_dir() or item.name.startswith(".") or item.name == keep_key:
            continue
        meta_file = item / "meta.json"
        try:
            ts = meta_file.stat().st_mtime if meta_file.is_file() else item.stat().st_mtime
            dirs.append((ts, item))
        except OSError:
            continue
    dirs.sort(key=lambda pair: pair[0], reverse=True)
    for _, old_dir in dirs[max(0, max_entries - 1):]:
        shutil.rmtree(old_dir, ignore_errors=True)


def ensure_fg30_cache(
    rgb_path: Path,
    rgb_sha256: str,
    alpha_path: Path,
    alpha_sha256: str,
    width: int,
    height: int,
    target_fps: float,
    cache_root: Path,
    *,
    max_entries: int = 4,
    ffmpeg: str = "ffmpeg",
) -> tuple[Path, Path, bool]:
    """Transcode multi-GB 60fps 16-bit FFV1 RGB+Alpha once per person into fast 30fps streams."""
    fg_root = cache_root / "fg30_cache"
    fg_root.mkdir(parents=True, exist_ok=True)
    key = _fg30_cache_key(rgb_sha256, alpha_sha256, width, height, target_fps)
    cache_dir = fg_root / key
    rgb_cached = cache_dir / "rgb_30fps.mp4"
    alpha_cached = cache_dir / "alpha_30fps.mkv"
    meta_path = cache_dir / "meta.json"
    lock_path = fg_root / f".{key}.lock"
    with lock_path.open("a+", encoding="utf-8") as lock_handle:
        fcntl.flock(lock_handle.fileno(), fcntl.LOCK_EX)
        try:
            if rgb_cached.is_file() and alpha_cached.is_file() and meta_path.is_file():
                try:
                    os.utime(meta_path, None)
                except OSError:
                    pass
                return rgb_cached, alpha_cached, True

            with tempfile.TemporaryDirectory(prefix=f".{key}.", dir=fg_root) as staging:
                sdir = Path(staging)
                tmp_rgb = sdir / "rgb_30fps.mp4"
                tmp_alpha = sdir / "alpha_30fps.mkv"
                rgb_cmd = [
                    str(ffmpeg), "-hide_banner", "-loglevel", "error", "-y", "-threads", "0",
                    "-i", str(rgb_path), "-an", "-vf", f"fps={target_fps:.6g}",
                    "-c:v", "libx264", "-preset", "ultrafast", "-crf", "10", "-pix_fmt", "yuv420p",
                    str(tmp_rgb),
                ]
                alpha_cmd = [
                    str(ffmpeg), "-hide_banner", "-loglevel", "error", "-y", "-threads", "0",
                    "-i", str(alpha_path), "-an",
                    "-vf", f"fps={target_fps:.6g},scale=in_range=full:out_range=full,format=gray",
                    "-c:v", "ffv1", "-level", "1", "-pix_fmt", "gray",
                    str(tmp_alpha),
                ]
                p_rgb_err = tempfile.TemporaryFile()
                p_alpha_err = tempfile.TemporaryFile()
                p_rgb = None
                p_alpha = None
                try:
                    p_rgb = subprocess.Popen(rgb_cmd, stdout=subprocess.DEVNULL, stderr=p_rgb_err)
                    p_rgb._err_file = p_rgb_err  # type: ignore[attr-defined]
                    p_alpha = subprocess.Popen(alpha_cmd, stdout=subprocess.DEVNULL, stderr=p_alpha_err)
                    p_alpha._err_file = p_alpha_err  # type: ignore[attr-defined]
                    rc_rgb, rgb_err = _reap_proc_with_err(p_rgb, timeout_s=600.0)
                    p_rgb = None
                    rc_alpha, alpha_err = _reap_proc_with_err(p_alpha, timeout_s=600.0)
                    p_alpha = None
                finally:
                    for leftover in (p_rgb, p_alpha):
                        if leftover is not None:
                            leftover.kill()
                            _reap_proc_with_err(leftover, timeout_s=5.0)
                    for ef in (p_rgb_err, p_alpha_err):
                        if not ef.closed:
                            ef.close()
                if rc_rgb or not tmp_rgb.is_file() or tmp_rgb.stat().st_size == 0:
                    raise RuntimeError("FACESWAP_FG30_RGB_CACHE_FAILED:" + rgb_err[-400:])
                if rc_alpha or not tmp_alpha.is_file() or tmp_alpha.stat().st_size == 0:
                    raise RuntimeError("FACESWAP_FG30_ALPHA_CACHE_FAILED:" + alpha_err[-400:])
                (sdir / "meta.json").write_text(json.dumps({
                    "schema": "faceswap.fg30_cache.v1",
                    "rgb_sha256": rgb_sha256,
                    "alpha_sha256": alpha_sha256,
                    "width": width,
                    "height": height,
                    "target_fps": target_fps,
                    "created_at": round(time.time(), 3),
                }, indent=2), encoding="utf-8")
                if cache_dir.exists():
                    shutil.rmtree(cache_dir, ignore_errors=True)
                sdir.rename(cache_dir)
            _prune_fg30_cache(fg_root, key, max_entries=max_entries)
            return rgb_cached, alpha_cached, False
        finally:
            fcntl.flock(lock_handle.fileno(), fcntl.LOCK_UN)


def resolve_target_faces(
    request: dict,
    meta: dict,
    refs: np.ndarray,
    config: dict,
    work_dir: Path,
    *,
    cache_root: Path | None = None,
) -> list[dict]:
    plan = request["face_plan"]
    mode = plan["mode"]
    out_face_png = work_dir / "target_face.png"
    out_face_npy = work_dir / "target_embedding.npy"

    if mode == "library":
        face_path = Path(plan["face_path"]).resolve(strict=True)
        emb_path = Path(plan["embedding_path"]).resolve(strict=True)
        if _sha256_file(face_path) != plan["face_sha256"] or _sha256_file(emb_path) != plan["embedding_sha256"]:
            raise RuntimeError("FACE_LIBRARY_HASH_MISMATCH")
        emb = np.load(str(emb_path)).astype(np.float32).reshape(-1)
        emb = emb / (np.linalg.norm(emb) or 1.0)
        shutil.copyfile(face_path, out_face_png)
        np.save(str(out_face_npy), emb)
        resolved = [{"role": "primary", "face_source": "library", "face_id": plan["face_id"],
                     "face_name": plan.get("face_name") or plan["face_id"],
                     "embedding": emb, "path": str(out_face_png), "sha256": _sha256_file(out_face_png)}]
        if len(refs) > 1:
            resolved.append({**resolved[0], "role": "second"})
        return resolved

    # mode == "auto_new": reuse distinct auto_face_pool entries (~5ms) or synthesize & cache new face(s), never reusing the manual Face Library.
    exclude = []
    for item in plan.get("exclude_embedding_paths") or []:
        p = Path(item)
        if p.is_file():
            exclude.append(np.load(str(p)).astype(np.float32).reshape(-1))
    base_seed = int(plan["seed"])
    ordinal = int(request.get("ordinal") or 1)
    country = str(plan.get("country") or request.get("country") or "")
    style_prompt = str(plan.get("style_prompt") or "")
    pool_enabled = bool(config.get("auto_face_pool_enabled", True)) and not style_prompt.strip()
    max_host = float(config.get("max_host_similarity", 0.35))
    dedup_sim = float(config.get("library_dedup_similarity", 0.55))
    claim_scope = hashlib.sha256(
        f"{request.get('task_id')}:{request.get('rgb_sha256')}:{plan.get('selection_version')}".encode("utf-8")
    ).hexdigest()[:20]

    specs = [("primary", meta["gender"], meta["age_group"], refs[0], base_seed)]
    if len(refs) > 1 and meta.get("second_gender"):
        specs.append(("second", meta["second_gender"], meta.get("second_age_group") or meta["age_group"], refs[1], base_seed + 1009))

    models_bundle = None
    tmp = Path(tempfile.mkdtemp(prefix="auto-face-"))
    try:
        resolved = []
        for idx, (role, gender, grp, host_emb, s_val) in enumerate(specs):
            claim_tag = f"ord_{ordinal:02d}_{role}_{base_seed}"
            gen = None
            full_exclude = list(exclude)
            if cache_root is not None:
                gen, full_exclude = claim_or_pick_pooled_face(
                    cache_root,
                    claim_scope=claim_scope,
                    claim_tag=claim_tag,
                    country=country,
                    gender=gender,
                    age_group_val=grp,
                    seed=s_val,
                    host_embedding=host_emb,
                    base_exclude=exclude,
                    max_host_similarity=max_host,
                    dedup_similarity=dedup_sim,
                    allow_pool=pool_enabled,
                )
            if gen is None:
                if models_bundle is None:
                    models_bundle = (Detector(config), Embedder(config), Attributes(config))
                detector, embedder, attributes = models_bundle
                try:
                    gen = synthesize(
                        config, country, gender, grp, s_val, tmp / role,
                        detector, embedder, attributes,
                        host_embedding=host_emb, exclude_embeddings=full_exclude, style_prompt=style_prompt,
                        mflux_lock_path=(cache_root / "mflux_synth.lock") if cache_root is not None else None,
                    )
                    gen["pool_hit"] = False
                    if cache_root is not None:
                        commit_synthesized_face_claim(
                            cache_root,
                            claim_scope=claim_scope,
                            claim_tag=claim_tag,
                            country=country,
                            gender=gender,
                            age_group_val=grp,
                            candidate=gen,
                            save_pool=pool_enabled,
                        )
                except RuntimeError:
                    if cache_root is not None and pool_enabled:
                        gen = pick_emergency_fallback_face(
                            cache_root,
                            claim_scope=claim_scope,
                            claim_tag=claim_tag,
                            gender=gender,
                            seed=s_val,
                            host_embedding=host_emb,
                            base_exclude=exclude,
                            max_host_similarity=max_host,
                        )
                    if gen is None:
                        raise
            exclude.append(gen["embedding"])
            if idx == 0:
                shutil.copyfile(gen["path"], out_face_png)
                np.save(str(out_face_npy), gen["embedding"])
                face_sha = _sha256_file(out_face_png)
                face_saved_path = str(out_face_png)
            else:
                sec_path = work_dir / "target_face_second.png"
                shutil.copyfile(gen["path"], sec_path)
                face_sha = _sha256_file(sec_path)
                face_saved_path = str(sec_path)
            resolved.append({
                "role": role, "face_source": "auto_new", "face_id": None, "face_name": None,
                "pool_hit": bool(gen.get("pool_hit")),
                "gender": gender, "age_group": grp, "seed": gen["seed"], "attempts": gen["attempts"],
                "prompt": gen["prompt"], "max_similarity": gen["max_similarity"],
                "embedding": gen["embedding"], "path": face_saved_path, "sha256": face_sha,
            })
        return resolved
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def render_swapped_background(request: dict, config: dict) -> dict:
    started = time.monotonic()
    rgb_path = Path(request["rgb_path"]).resolve(strict=True)
    alpha_path = Path(request["alpha_path"]).resolve(strict=True)
    bg_path = Path(request["background_path"]).resolve(strict=True)
    output_path = Path(request["output_path"]).resolve()
    work_dir = Path(request["work_dir"]).resolve()
    cache_root = Path(request["cache_root"]).resolve()
    work_dir.mkdir(parents=True, exist_ok=True)
    output_path.parent.mkdir(parents=True, exist_ok=True)

    source_width = int(request["source_width"])
    source_height = int(request["source_height"])
    width = int(request["width"])
    height = int(request["height"])
    source_frame_count = int(request["frame_count"])
    source_rate = Fraction(str(request["fps_rational"]))
    source_fps = float(source_rate)
    crf = int(request.get("crf", config.get("crf", 18)))

    dedup_v2 = bool(request.get("dedup_v2", True))
    target_fps = float(request.get("target_fps", TARGET_FPS)) if dedup_v2 else source_fps
    render_rate = Fraction(int(round(target_fps)), 1) if dedup_v2 else source_rate
    downsample_fps = dedup_v2 and abs(source_fps - target_fps) > 0.5

    fg_rgb_path = rgb_path
    fg_alpha_path = alpha_path
    fg30_cache_hit = False
    use_fg30_cache = downsample_fps and bool(config.get("fg30_cache_enabled", True))
    if use_fg30_cache:
        fg_rgb_path, fg_alpha_path, fg30_cache_hit = ensure_fg30_cache(
            rgb_path, request["rgb_sha256"], alpha_path, request["alpha_sha256"],
            source_width, source_height, target_fps, cache_root,
            max_entries=int(config.get("fg30_cache_max_entries", 4)),
        )

    meta, arrays, cache_hit = ensure_analysis_cache(
        fg_rgb_path if use_fg30_cache else rgb_path,
        request["rgb_sha256"],
        source_frame_count,
        source_width,
        source_height,
        target_fps if use_fg30_cache else source_fps,
        config,
        cache_root,
        target_fps=target_fps if dedup_v2 else None,
    )
    frame_count = int(meta["frame_count"])
    no_face = bool(meta.get("no_face_passthrough")) or len(arrays["refs"]) == 0
    targets = [] if no_face else resolve_target_faces(request, meta, arrays["refs"], config, work_dir, cache_root=cache_root)
    embeddings = [t["embedding"] for t in targets]

    bg_raw = cv2.imread(str(bg_path), cv2.IMREAD_COLOR)
    if bg_raw is None or bg_raw.size == 0:
        raise RuntimeError("FACESWAP_BACKGROUND_UNREADABLE")

    variation_plan = build_variation_plan(
        request,
        frame_count=frame_count,
        fps=float(render_rate),
        source_width=source_width,
        source_height=source_height,
        width=width,
        height=height,
    )
    variation_renderer = VideoVariationRenderer(
        variation_plan,
        source_width=source_width,
        source_height=source_height,
        width=width,
        height=height,
        frame_count=frame_count,
        bg_bgr=bg_raw,
    )

    swapper = None if no_face else Swapper(config)
    enhancer = (Enhancer(config) if (not no_face and config.get("enhancer_enabled")) else None)
    enhancer_blend = float(config.get("enhancer_blend", 0.55))
    color_strength = float(config.get("color_match_strength", 0.65))

    stride = int(meta["stride"])
    has_face = arrays["has_face"]
    kps_arr = arrays["kps"]
    inv_mat_arr = arrays["inv_matrix"]
    weight_arr = arrays["weight"]
    base_mask_arr = arrays["base_mask_u8"]
    occluded_arr = arrays["occluded"]
    profile_arr = arrays["profile"]

    if use_fg30_cache:
        rgb_vf = None
        alpha_vf = None
    else:
        rgb_vf = f"fps={target_fps:.6g}" if downsample_fps else None
        alpha_vf = (
            f"fps={target_fps:.6g},scale=in_range=full:out_range=full,format=gray"
            if downsample_fps
            else "scale=in_range=full:out_range=full,format=gray"
        )
    rgb_proc = _ffmpeg_reader(fg_rgb_path, source_width, source_height, pix_fmt="bgr24", vf=rgb_vf)
    alpha_proc = _ffmpeg_reader(fg_alpha_path, source_width, source_height, pix_fmt="gray", vf=alpha_vf)

    pass1_output = (work_dir / "visual_30fps.mp4") if dedup_v2 else output_path
    use_vt = _supports_videotoolbox()
    enc_cmd = _build_encode_cmd(width, height, render_rate, frame_count, crf, pass1_output, use_videotoolbox=use_vt)
    enc_err_file = tempfile.TemporaryFile()
    try:
        enc_proc = subprocess.Popen(enc_cmd, stdin=subprocess.PIPE, stderr=enc_err_file)
    except Exception:
        enc_err_file.close()
        _reap_proc_with_err(rgb_proc, timeout_s=5.0)
        _reap_proc_with_err(alpha_proc, timeout_s=5.0)
        raise
    enc_proc._err_file = enc_err_file  # type: ignore[attr-defined]

    rgb_bytes = source_width * source_height * 3
    alpha_bytes = source_width * source_height
    stats = {"total": frame_count, "swapped": 0, "occluded_faded": 0, "profile_faded": 0, "no_match": 0}
    last_patches: dict[int, tuple] = {}
    rendered_frames = 0

    try:
        for i in range(frame_count):
            raw_rgb = _read_exact(rgb_proc.stdout, rgb_bytes)
            raw_alpha = _read_exact(alpha_proc.stdout, alpha_bytes)
            if raw_rgb is None or raw_alpha is None:
                break
            if len(raw_rgb) != rgb_bytes:
                raise RuntimeError(f"FACESWAP_COMPOSE_RGB_SHORT_READ:{i}/{frame_count}")
            if len(raw_alpha) != alpha_bytes:
                raise RuntimeError(f"FACESWAP_COMPOSE_ALPHA_SHORT_READ:{i}/{frame_count}")

            fg = np.frombuffer(raw_rgb, dtype=np.uint8).reshape((source_height, source_width, 3)).copy()
            alpha = np.frombuffer(raw_alpha, dtype=np.uint8).reshape((source_height, source_width))

            k_idx = min(i // stride, len(has_face) - 1)
            is_keyframe = (i % stride == 0)
            frame_swapped = False
            if is_keyframe:
                last_patches.clear()
                for t_idx, target_emb in enumerate(embeddings):
                    if not has_face[k_idx, t_idx]:
                        stats["no_match"] += 1
                        continue
                    if occluded_arr[k_idx, t_idx]:
                        stats["occluded_faded"] += 1
                    elif profile_arr[k_idx, t_idx]:
                        stats["profile_faded"] += 1
                    kps = kps_arr[k_idx, t_idx]
                    inv_m = inv_mat_arr[k_idx, t_idx]
                    w = float(weight_arr[k_idx, t_idx])
                    base = base_mask_arr[k_idx, t_idx].astype(np.float32) / 255.0

                    crop, swapped, _, _ = swapper(fg, kps, target_emb)
                    swapped = lab_match(swapped, crop, base, strength=color_strength)
                    bounds = _face_roi_bounds(inv_m, source_width, source_height)
                    if bounds is None:
                        continue
                    roi_size = (bounds[2] - bounds[0], bounds[3] - bounds[1])
                    inv_roi = _roi_matrix(inv_m, bounds)
                    mask_roi = cv2.warpAffine(base * w, inv_roi, roi_size, flags=cv2.INTER_LINEAR)
                    patch_roi = cv2.warpAffine(swapped, inv_roi, roi_size, flags=cv2.INTER_LINEAR)
                    m3_roi = mask_roi[..., None]
                    _blend_roi(fg, patch_roi, m3_roi, bounds)
                    if enhancer is not None and mask_roi.max() > 0:
                        ref_crop, enhanced, e_matrix = enhancer(fg, kps)
                        mixed = cv2.addWeighted(ref_crop, 1.0 - enhancer_blend, enhanced, enhancer_blend, 0)
                        e_inv_roi = _roi_matrix(cv2.invertAffineTransform(e_matrix), bounds)
                        back_roi = cv2.warpAffine(mixed, e_inv_roi, roi_size, flags=cv2.INTER_LINEAR)
                        _blend_roi(fg, back_roi, m3_roi, bounds)
                    last_patches[t_idx] = (bounds, patch_roi, m3_roi)
                    frame_swapped = True
            else:
                for t_idx in range(len(embeddings)):
                    cached_patch = last_patches.get(t_idx)
                    if cached_patch is None:
                        stats["no_match"] += 1
                        continue
                    bounds, patch_roi, m3_roi = cached_patch
                    _blend_roi(fg, patch_roi, m3_roi, bounds)
                    frame_swapped = True

            if frame_swapped:
                stats["swapped"] += 1

            bg_u16 = variation_renderer.render_background(i).astype(np.uint16)
            fg, alpha = variation_renderer.apply_foreground(fg, alpha, frame_idx=i)
            a3 = alpha[..., None].astype(np.uint16)
            comp = ((bg_u16 * (255 - a3) + fg.astype(np.uint16) * a3 + 127) // 255).astype(np.uint8)
            comp = variation_renderer.apply_composite(comp, i)
            enc_proc.stdin.write(np.ascontiguousarray(comp).tobytes())
            rendered_frames += 1
    finally:
        for p in (rgb_proc, alpha_proc):
            _reap_proc_with_err(p, timeout_s=30.0)
        enc_rc, enc_err = _reap_proc_with_err(enc_proc, timeout_s=120.0)
        if enc_rc:
            raise RuntimeError("FACESWAP_COMPOSE_ENCODE_FAILED:" + enc_err[-800:])

    if rendered_frames <= 0:
        raise RuntimeError("FACESWAP_COMPOSE_ZERO_FRAMES")
    stats["total"] = rendered_frames

    audio_receipt: dict | None = None
    if dedup_v2:
        audio_src_raw = request.get("audio_source_path")
        audio_source = Path(audio_src_raw).resolve() if audio_src_raw and Path(audio_src_raw).is_file() else None
        if audio_source is None and bool(request.get("has_source_audio")):
            audio_source = rgb_path
        expected_dur = float(variation_plan["timeline"]["expected_duration_s"])
        audio_path: Path | None = None
        subtitle_path: Path | None = None
        if audio_source is not None:
            audio_receipt = reconstruct_audio_and_subtitles(
                audio_source=audio_source,
                work_dir=work_dir,
                cache_root=cache_root,
                request=request,
                detected_gender=meta.get("gender"),
                target_duration_s=expected_dur,
                width=width,
                height=height,
                seed=int(variation_plan["seed"]),
            )
            audio_path = Path(audio_receipt["audio_path"]) if audio_receipt.get("audio_path") else None
            subtitle_path = Path(audio_receipt["subtitle_path"]) if audio_receipt.get("subtitle_path") else None

        reconstruct_timeline_and_finalize(
            visual_path=pass1_output,
            audio_path=audio_path,
            subtitle_path=subtitle_path,
            output_path=output_path,
            variation_plan=variation_plan,
            use_videotoolbox=use_vt,
        )
        for temp_artifact in (pass1_output, audio_path, subtitle_path):
            if temp_artifact is not None and temp_artifact != output_path:
                try:
                    temp_artifact.unlink()
                except OSError:
                    pass

    coverage = round(stats["swapped"] / max(1, rendered_frames), 4)
    primary_target = targets[0] if targets else {
        "face_source": "no_face_passthrough",
        "face_id": None,
        "face_name": None,
        "path": None,
        "sha256": None,
    }
    receipt = {
        "schema": "faceswap.stream_compose.v2" if dedup_v2 else "faceswap.stream_compose.v1",
        "status": "READY",
        "task_id": request.get("task_id"),
        "prompt_id": request.get("prompt_id"),
        "ordinal": request.get("ordinal"),
        "analysis_cache_key": meta["cache_key"],
        "analysis_cache_hit": cache_hit,
        "fg30_cache_hit": fg30_cache_hit,
        "compute_lane": config.get("compute_lane", "gpu"),
        "face_source": primary_target["face_source"],
        "face_pool_hit": bool(primary_target.get("pool_hit")),
        "face_id": primary_target.get("face_id"),
        "face_name": primary_target.get("face_name"),
        "target_face_path": primary_target["path"],
        "target_face_sha256": primary_target["sha256"],
        "target_embedding_path": str(work_dir / "target_embedding.npy") if (work_dir / "target_embedding.npy").is_file() else None,
        "detected_gender": meta["gender"],
        "detected_age_bucket": meta["age_bucket"],
        "multi_host_detected": meta["multi_host_detected"],
        "swap_coverage_ratio": coverage,
        "stats": stats,
        "faces": [{k: v for k, v in t.items() if k != "embedding"} for t in targets],
        "video_variations": variation_plan,
        "audio_reconstruction": audio_receipt,
        "timeline_reconstructed": dedup_v2,
        "config": {
            "swapper_model": config["swapper_model"],
            "swap_passes": int(config["swap_passes"]),
            "enhancer_enabled": bool(config["enhancer_enabled"]),
            "enhancer_blend": float(config["enhancer_blend"]),
            "frame_stride": stride,
            "target_fps": target_fps,
            "color_match_strength": color_strength,
            "max_host_similarity": float(config["max_host_similarity"]),
        },
        "elapsed_s": round(time.monotonic() - started, 1),
    }
    receipt_path = work_dir / "faceswap_receipt.json"
    receipt_path.write_text(json.dumps(receipt, ensure_ascii=False, indent=2), encoding="utf-8")
    receipt["receipt_path"] = str(receipt_path)
    receipt["receipt_sha256"] = _sha256_file(receipt_path)
    return receipt


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--request", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    request = json.loads(args.request.read_text(encoding="utf-8"))
    try:
        config = load_config(overrides=request.get("overrides"))
        if not config["enabled"]:
            raise RuntimeError("FACESWAP_DISABLED")
        absent = missing(config)
        if absent:
            raise RuntimeError("FACESWAP_MODELS_MISSING:" + ",".join(absent))
        receipt = render_swapped_background(request, config)
    except Exception as exc:
        receipt = {
            "schema": "faceswap.stream_compose.v1",
            "status": "FAILED",
            "error_code": str(exc).split(":", 1)[0] or type(exc).__name__,
            "message": str(exc)[:800],
            "task_id": request.get("task_id"),
        }
    args.output.write_text(json.dumps(receipt, ensure_ascii=False, indent=2), encoding="utf-8")
    return 0 if receipt.get("status") == "READY" else 2


if __name__ == "__main__":
    sys.exit(main())
