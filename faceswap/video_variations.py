"""Tier-B originality & anti-dedup variation engine for stream_compose (v2).

Replaces ineffective legacy surface tweaks (2% invisible letter watermarks,
short 2-4.5s partial FX, ±3° tilt, tiny ±5-10px offsets, fixed static shrink)
with deep, full-clip visual, structural, and temporal originality upgrades:
1. ``dynamic_background`` (ALWAYS ON): Subtle DoF blur + continuous Ken Burns
   zoom (1.00 <-> 1.06..1.09) + gentle organic handheld camera drift so the
   background never has zero inter-frame motion.
2. ``person_composition`` (ALWAYS ON): Random 50% horizontal mirror + gentle
   organic framing breath coupled with background parallax.
3. ``global_color_grade`` (ALWAYS ON): Ambient foreground-to-background warmth
   fusion + full-clip precomputed 256-entry RGB LUT + subtle organic sensor grain.
4. ``timeline_plan`` (ALWAYS ON): Standardized 30fps output, head/tail random
   trim, front 2.0-2.8s punched-in highlight hook with dissolve transition, and
   3-segment nonlinear micro-speed curve so duration, cadence, and first-3s
   keyframes never match the source or sibling variants.
"""
from __future__ import annotations

import hashlib
import math
import random
import subprocess
from pathlib import Path
from typing import Any

import cv2
import numpy as np

SCHEMA_VERSION = "video_variations.v2"
TARGET_FPS = 30.0


def _derive_seed(request: dict[str, Any]) -> int:
    key_parts = [
        SCHEMA_VERSION,
        str(request.get("task_id") or ""),
        str(request.get("prompt_id") or ""),
        str(request.get("ordinal") or ""),
        str(request.get("background_sha256") or ""),
        str(request.get("rgb_sha256") or ""),
        str(request.get("output_path") or ""),
    ]
    digest = hashlib.sha256("|".join(key_parts).encode("utf-8")).digest()
    return int.from_bytes(digest[:8], "big")


def normalize_output_dimensions(source_width: int, source_height: int, short_side: int = 1080) -> tuple[int, int]:
    """Normalize arbitrary/weird source dimensions (e.g. 1080x1926) to clean 9:16 or 16:9."""
    short = max(2, int(round(short_side / 2) * 2))
    long_side = max(2, int(round((short * 16 / 9) / 2) * 2))
    if source_height >= source_width:
        return short, long_side  # standard 1080x1920
    return long_side, short      # standard 1920x1080


def build_timeline_plan(duration_s: float, seed: int) -> dict[str, Any]:
    """Build deterministic head/tail trim, front 2-2.8s highlight hook, and 3-segment nonlinear speed plan."""
    rng = random.Random(seed ^ 0x71E110E2)
    dur = max(0.5, float(duration_s))

    # Very short clips (< 7.5s): skip hook & aggressive trim, keep gentle speed perturbation only
    if dur < 7.5:
        speed = round(rng.uniform(1.03, 1.08), 4)
        trim_s = round(min(0.35, dur * 0.05), 3) if dur >= 3.0 else 0.0
        trim_e = round(min(0.35, dur * 0.05), 3) if dur >= 3.0 else 0.0
        body_in = max(0.5, dur - trim_s - trim_e)
        expected_out = round(body_in / speed, 3)
        return {
            "mode": "short_speed_only",
            "target_fps": TARGET_FPS,
            "trim_start_s": trim_s,
            "trim_end_s": trim_e,
            "hook": None,
            "segments": [
                {
                    "start_s": trim_s,
                    "end_s": round(dur - trim_e, 3),
                    "speed": speed,
                }
            ],
            "expected_duration_s": expected_out,
        }

    trim_start_s = round(rng.uniform(0.55, min(1.65, dur * 0.08)), 3)
    trim_end_s = round(rng.uniform(0.45, min(1.35, dur * 0.07)), 3)
    body_start = trim_start_s
    body_end = max(body_start + 4.0, round(dur - trim_end_s, 3))
    body_span = body_end - body_start

    # Extract a punchy 2.0-2.8s highlight hook from 45%..78% of the video
    hook_dur_s = round(rng.uniform(2.0, min(2.8, body_span * 0.22)), 3)
    hook_lo = body_start + body_span * 0.42
    hook_hi = max(hook_lo + 0.1, body_start + body_span * 0.78 - hook_dur_s)
    hook_start_s = round(rng.uniform(hook_lo, hook_hi), 3)
    hook_end_s = round(min(body_end - 0.5, hook_start_s + hook_dur_s), 3)
    hook_speed = round(rng.uniform(1.04, 1.12), 4)
    hook_zoom = round(rng.uniform(1.06, 1.12), 4)
    xfade_s = round(rng.uniform(0.22, 0.34), 3)

    # 3-segment nonlinear micro-speed curve on main body
    split1 = round(body_start + body_span * rng.uniform(0.28, 0.38), 3)
    split2 = round(body_start + body_span * rng.uniform(0.62, 0.72), 3)
    speed_choices = [
        (round(rng.uniform(1.04, 1.09), 4), round(rng.uniform(0.95, 0.99), 4), round(rng.uniform(1.04, 1.09), 4)),
        (round(rng.uniform(0.96, 0.99), 4), round(rng.uniform(1.05, 1.10), 4), round(rng.uniform(1.02, 1.07), 4)),
        (round(rng.uniform(1.05, 1.10), 4), round(rng.uniform(1.02, 1.06), 4), round(rng.uniform(0.95, 0.99), 4)),
    ]
    s1, s2, s3 = rng.choice(speed_choices)
    segments = [
        {"start_s": body_start, "end_s": split1, "speed": s1},
        {"start_s": split1, "end_s": split2, "speed": s2},
        {"start_s": split2, "end_s": body_end, "speed": s3},
    ]

    hook_out_s = (hook_end_s - hook_start_s) / hook_speed
    body_out_s = sum((seg["end_s"] - seg["start_s"]) / seg["speed"] for seg in segments)
    expected_out = round(max(2.0, hook_out_s + body_out_s - xfade_s), 3)

    return {
        "mode": "hook_and_piecewise_speed",
        "target_fps": TARGET_FPS,
        "trim_start_s": trim_start_s,
        "trim_end_s": trim_end_s,
        "hook": {
            "start_s": hook_start_s,
            "end_s": hook_end_s,
            "speed": hook_speed,
            "zoom": hook_zoom,
            "xfade_s": xfade_s,
            "transition": rng.choice(("fade", "smoothleft", "smoothright", "wipeleft", "dissolve")),
        },
        "segments": segments,
        "expected_duration_s": expected_out,
    }


def build_variation_plan(
    request: dict[str, Any],
    *,
    frame_count: int,
    fps: float,
    source_width: int,
    source_height: int,
    width: int,
    height: int,
) -> dict[str, Any]:
    """Deterministically build a Tier-B full-clip variation plan for one clip."""
    seed = _derive_seed(request)
    rng = random.Random(seed)
    duration_s = frame_count / float(fps) if frame_count > 0 and fps > 0 else 1.0

    # 1. Dynamic background (Ken Burns zoom + gentle handheld drift + subtle DoF blur)
    zoom_in = rng.random() < 0.55
    zoom_peak = round(rng.uniform(1.06, 1.10), 4)
    zoom_start = 1.015 if zoom_in else zoom_peak
    zoom_end = zoom_peak if zoom_in else 1.015
    dynamic_bg = {
        "zoom_start": zoom_start,
        "zoom_end": zoom_end,
        "pan_x_ratio": round(rng.uniform(0.008, 0.016), 4),
        "pan_y_ratio": round(rng.uniform(0.006, 0.013), 4),
        "pan_cycles_x": round(rng.uniform(0.6, 1.3), 3),
        "pan_cycles_y": round(rng.uniform(0.5, 1.1), 3),
        "phase_x": round(rng.uniform(0.0, 2.0 * math.pi), 3),
        "phase_y": round(rng.uniform(0.0, 2.0 * math.pi), 3),
        "dof_blur_sigma": round(rng.uniform(0.9, 1.7), 2),
    }

    # 2. Person composition (random mirror + subtle continuous framing breath coupled to camera)
    mirror = rng.random() < 0.5
    fg_zoom_amp = round(rng.uniform(0.018, 0.036), 4)
    fg_base_scale = round(rng.uniform(0.96, 1.02), 4)
    person_comp = {
        "mirror": mirror,
        "base_scale": fg_base_scale,
        "breath_amp": fg_zoom_amp,
        "breath_cycles": round(rng.uniform(0.7, 1.4), 3),
        "parallax_factor": 0.45,
        "anchor_ratio": [0.5, 1.0],
    }

    # 3. Global color grade (ambient fg->bg fusion + full-clip LUT + light organic grain)
    temp_shift = round(rng.uniform(-0.045, 0.055), 4)  # >0 warmer, <0 cooler
    contrast = round(rng.uniform(1.01, 1.07), 4)
    brightness = round(rng.uniform(-4.0, 5.0), 2)
    saturation = round(rng.uniform(0.96, 1.09), 4)
    gamma = round(rng.uniform(0.96, 1.04), 4)
    color_grade = {
        "ambient_fusion_strength": round(rng.uniform(0.14, 0.24), 3),
        "temp_shift": temp_shift,
        "contrast": contrast,
        "brightness": brightness,
        "saturation": saturation,
        "gamma": gamma,
        "grain_sigma": round(rng.uniform(1.3, 2.2), 2),
    }

    # 4. Timeline reconstruction plan (30fps + trim + highlight hook + piecewise speed)
    timeline = build_timeline_plan(duration_s, seed)

    # 5. Clean export bitrate jitter (4.5-6.5 Mbps range matching real phone/CapCut uploads)
    target_bitrate_kbps = rng.randint(4600, 6400)

    return {
        "schema": SCHEMA_VERSION,
        "seed": seed,
        "enabled_modules": [
            "dynamic_background",
            "person_composition",
            "global_color_grade",
            "timeline_reconstruction",
        ],
        "dynamic_background": dynamic_bg,
        "person_composition": person_comp,
        "global_color_grade": color_grade,
        "timeline": timeline,
        "export": {
            "width": width,
            "height": height,
            "fps": TARGET_FPS,
            "video_bitrate_kbps": target_bitrate_kbps,
            "audio_codec": "aac",
            "audio_bitrate_kbps": 160,
            "strip_metadata": True,
        },
    }


def _cover_crop_resize(img: np.ndarray, target_w: int, target_h: int) -> np.ndarray:
    """Scale preserving aspect ratio to cover target_w x target_h, then center-crop cleanly."""
    ih, iw = img.shape[:2]
    if iw == target_w and ih == target_h:
        return img
    scale = max(target_w / float(iw), target_h / float(ih))
    nw = max(target_w, int(round(iw * scale)))
    nh = max(target_h, int(round(ih * scale)))
    resized = cv2.resize(img, (nw, nh), interpolation=cv2.INTER_LANCZOS4)
    x0 = max(0, (nw - target_w) // 2)
    y0 = max(0, (nh - target_h) // 2)
    return np.ascontiguousarray(resized[y0:y0 + target_h, x0:x0 + target_w])


class VideoVariationRenderer:
    """Fast per-frame Tier-B visual renderer: dynamic background, foreground fusion, full-clip LUT & grain."""

    def __init__(
        self,
        plan: dict[str, Any],
        *,
        source_width: int,
        source_height: int,
        width: int,
        height: int,
        frame_count: int = 1,
        bg_bgr: np.ndarray | None = None,
    ):
        self.plan = plan
        self.source_width = int(source_width)
        self.source_height = int(source_height)
        self.width = int(width)
        self.height = int(height)
        self.frame_count = max(1, int(frame_count))
        self._grain_rng = np.random.default_rng(int(plan.get("seed", 0)) ^ 0x5A17C0DE)

        self._bg_cfg = plan.get("dynamic_background") or {}
        self._fg_cfg = plan.get("person_composition") or {}
        self._grade_cfg = plan.get("global_color_grade") or {}

        # Pre-prepare oversampled slightly blurred background canvas (1.14x) so Ken Burns + drift never hit borders
        self._bg_canvas: np.ndarray | None = None
        self._bg_mean_bgr: np.ndarray | None = None
        if bg_bgr is not None and bg_bgr.size > 0:
            over_w = int(round(self.source_width * 1.14))
            over_h = int(round(self.source_height * 1.14))
            canvas = _cover_crop_resize(bg_bgr, over_w, over_h)
            sigma = float(self._bg_cfg.get("dof_blur_sigma", 1.2))
            if sigma > 0.1:
                canvas = cv2.GaussianBlur(canvas, (0, 0), sigmaX=sigma)
            self._bg_canvas = canvas
            self._bg_mean_bgr = canvas.reshape(-1, 3).mean(axis=0).astype(np.float32)

        # Precompute 3-channel 256-entry LUT for ultra-fast full-clip color grading (~0.3ms/frame!)
        self._lut_b, self._lut_g, self._lut_r = self._build_channel_luts(self._grade_cfg)
        self._saturation = float(self._grade_cfg.get("saturation", 1.0))
        self._grain_sigma = float(self._grade_cfg.get("grain_sigma", 1.6))
        self._ambient_strength = float(self._grade_cfg.get("ambient_fusion_strength", 0.18))

        # Precompute small tileable grain cache (8 frames of quarter-res grain) to avoid heavy per-frame RNG cost
        gh, gw = max(16, self.height // 2), max(16, self.width // 2)
        self._grain_bank = [
            self._grain_rng.normal(0.0, self._grain_sigma, size=(gh, gw)).astype(np.float32)
            for _ in range(12)
        ]

    @staticmethod
    def _build_channel_luts(cfg: dict[str, Any]) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        x = np.arange(256, dtype=np.float32)
        gamma = max(0.7, min(1.4, float(cfg.get("gamma", 1.0))))
        contrast = float(cfg.get("contrast", 1.0))
        brightness = float(cfg.get("brightness", 0.0))
        temp = float(cfg.get("temp_shift", 0.0))

        base = ((x / 255.0) ** (1.0 / gamma)) * 255.0
        base = (base - 128.0) * contrast + 128.0 + brightness
        # BGR channel temperature shift
        b = np.clip(np.rint(base * (1.0 - temp)), 0, 255).astype(np.uint8)
        g = np.clip(np.rint(base * (1.0 + temp * 0.15)), 0, 255).astype(np.uint8)
        r = np.clip(np.rint(base * (1.0 + temp)), 0, 255).astype(np.uint8)
        return b, g, r

    def _motion_state(self, frame_idx: int) -> tuple[float, float, float]:
        t = min(1.0, max(0.0, frame_idx / float(max(1, self.frame_count - 1))))
        z0 = float(self._bg_cfg.get("zoom_start", 1.015))
        z1 = float(self._bg_cfg.get("zoom_end", 1.075))
        zoom = z0 + (z1 - z0) * t
        px = float(self._bg_cfg.get("pan_x_ratio", 0.012)) * math.sin(
            2.0 * math.pi * float(self._bg_cfg.get("pan_cycles_x", 0.9)) * t + float(self._bg_cfg.get("phase_x", 0.0))
        )
        py = float(self._bg_cfg.get("pan_y_ratio", 0.009)) * math.cos(
            2.0 * math.pi * float(self._bg_cfg.get("pan_cycles_y", 0.7)) * t + float(self._bg_cfg.get("phase_y", 0.0))
        )
        return zoom, px, py

    def render_background(self, frame_idx: int) -> np.ndarray:
        """Render frame-specific dynamic background (Ken Burns zoom + gentle handheld drift)."""
        if self._bg_canvas is None:
            return np.zeros((self.source_height, self.source_width, 3), dtype=np.uint8)
        ch, cw = self._bg_canvas.shape[:2]
        zoom, px, py = self._motion_state(frame_idx)
        crop_w = max(2, min(cw, int(round(self.source_width / zoom))))
        crop_h = max(2, min(ch, int(round(self.source_height / zoom))))
        cx = cw * 0.5 + px * self.source_width
        cy = ch * 0.5 + py * self.source_height
        x0 = max(0, min(cw - crop_w, int(round(cx - crop_w * 0.5))))
        y0 = max(0, min(ch - crop_h, int(round(cy - crop_h * 0.5))))
        crop = self._bg_canvas[y0:y0 + crop_h, x0:x0 + crop_w]
        return cv2.resize(crop, (self.source_width, self.source_height), interpolation=cv2.INTER_LINEAR)

    def apply_foreground(self, fg: np.ndarray, alpha: np.ndarray, frame_idx: int = 0) -> tuple[np.ndarray, np.ndarray]:
        """Apply random mirror, gentle framing breath/parallax, and ambient background warmth fusion."""
        t = min(1.0, max(0.0, frame_idx / float(max(1, self.frame_count - 1))))
        _, px, py = self._motion_state(frame_idx)
        mirror = bool(self._fg_cfg.get("mirror", False))
        base_scale = float(self._fg_cfg.get("base_scale", 1.0))
        breath_amp = float(self._fg_cfg.get("breath_amp", 0.02))
        breath_cycles = float(self._fg_cfg.get("breath_cycles", 1.0))
        parallax = float(self._fg_cfg.get("parallax_factor", 0.45))

        scale = base_scale + breath_amp * (0.5 - 0.5 * math.cos(2.0 * math.pi * breath_cycles * t))
        dx = -px * self.source_width * parallax
        dy = -py * self.source_height * parallax

        ax, ay = self._fg_cfg.get("anchor_ratio", [0.5, 1.0])
        center = (self.source_width * float(ax), self.source_height * float(ay))
        m_s = np.vstack([cv2.getRotationMatrix2D(center, 0.0, scale), [0.0, 0.0, 1.0]])
        m_t = np.array([[1.0, 0.0, dx], [0.0, 1.0, dy], [0.0, 0.0, 1.0]], dtype=np.float64)
        if mirror:
            m_flip = np.array(
                [[-1.0, 0.0, float(self.source_width - 1)], [0.0, 1.0, 0.0], [0.0, 0.0, 1.0]],
                dtype=np.float64,
            )
            mat = (m_t @ m_s @ m_flip)[:2, :].astype(np.float32)
        else:
            mat = (m_t @ m_s)[:2, :].astype(np.float32)

        warped_fg = cv2.warpAffine(
            fg, mat, (self.source_width, self.source_height),
            flags=cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE,
        )
        warped_alpha = cv2.warpAffine(
            alpha, mat, (self.source_width, self.source_height),
            flags=cv2.INTER_LINEAR, borderMode=cv2.BORDER_CONSTANT, borderValue=0,
        )

        # Gentle ambient color fusion toward background tone on foreground pixels
        if self._bg_mean_bgr is not None and self._ambient_strength > 0.01:
            mask = warped_alpha > 40
            if np.any(mask):
                fg_mean = warped_fg[mask].mean(axis=0).astype(np.float32)
                delta = (self._bg_mean_bgr - fg_mean) * self._ambient_strength
                # Clamp shift to keep skin tones & product colors completely natural
                delta = np.clip(delta, -14.0, 14.0)
                warped_fg = np.clip(warped_fg.astype(np.float32) + delta, 0, 255).astype(np.uint8)

        return warped_fg, warped_alpha

    def apply_composite(self, frame: np.ndarray, frame_idx: int) -> np.ndarray:
        """Apply standardized 9:16 cover-crop, full-clip LUT color grade, and light organic sensor grain."""
        out = _cover_crop_resize(frame, self.width, self.height)

        # Fast 3-channel LUT color grading
        b, g, r = cv2.split(out)
        graded = cv2.merge((cv2.LUT(b, self._lut_b), cv2.LUT(g, self._lut_g), cv2.LUT(r, self._lut_r)))

        # Subtle saturation adjustment if away from 1.0
        if abs(self._saturation - 1.0) > 0.015:
            hsv = cv2.cvtColor(graded, cv2.COLOR_BGR2HSV).astype(np.float32)
            hsv[..., 1] = np.clip(hsv[..., 1] * self._saturation, 0, 255)
            graded = cv2.cvtColor(hsv.astype(np.uint8), cv2.COLOR_HSV2BGR)

        # Light organic sensor grain (cycles precomputed half-res tiles with random flips)
        if self._grain_sigma > 0.1 and self._grain_bank:
            tile = self._grain_bank[frame_idx % len(self._grain_bank)]
            if (frame_idx // len(self._grain_bank)) % 2 == 1:
                tile = tile[:, ::-1]
            noise = cv2.resize(tile, (self.width, self.height), interpolation=cv2.INTER_LINEAR)[..., None]
            graded = np.clip(graded.astype(np.float32) + noise, 0, 255).astype(np.uint8)

        return graded


def _probe_visual_duration(path: Path, ffprobe: str = "ffprobe") -> float:
    try:
        out = subprocess.check_output(
            [ffprobe, "-v", "error", "-show_entries", "format=duration", "-of", "default=noprint_wrappers=1:nokey=1", str(path)],
            text=True,
            timeout=20,
        ).strip()
        val = float(out)
        return val if math.isfinite(val) and val > 0.2 else 0.0
    except (OSError, ValueError, subprocess.SubprocessError):
        return 0.0


def reconstruct_timeline_and_finalize(
    *,
    visual_path: Path,
    audio_path: Path | None,
    subtitle_path: Path | None,
    output_path: Path,
    variation_plan: dict[str, Any],
    use_videotoolbox: bool = True,
    ffmpeg: str = "ffmpeg",
) -> None:
    """Pass 2: Hardware-accelerated timeline reconstruction (trim + front Hook + 3-seg speed + ASS + AAC + metadata scrub)."""
    visual_abs = visual_path.resolve()
    audio_abs = audio_path.resolve() if (audio_path is not None and audio_path.is_file()) else None
    sub_abs = subtitle_path.resolve() if (subtitle_path is not None and subtitle_path.is_file()) else None
    output_abs = output_path.resolve()

    tl = variation_plan["timeline"]
    exp = variation_plan["export"]
    width = int(exp["width"])
    height = int(exp["height"])
    fps = float(exp.get("fps", TARGET_FPS))
    bitrate_k = int(exp.get("video_bitrate_kbps", 5400))
    actual_dur = _probe_visual_duration(visual_abs)

    filters: list[str] = []
    segs = tl["segments"]
    seg_labels: list[str] = []
    for idx, seg in enumerate(segs):
        st = float(seg["start_s"])
        en = float(seg["end_s"])
        if actual_dur > 0.5:
            en = min(en, actual_dur)
            st = min(st, max(0.0, en - 0.2))
        if en <= st + 0.05:
            continue
        spd = float(seg["speed"])
        lbl = f"s{idx}"
        filters.append(
            f"[0:v]trim=start={st:.3f}:end={en:.3f},setpts=(PTS-STARTPTS)/{spd:.4f},fps={fps:.0f}[{lbl}]"
        )
        seg_labels.append(f"[{lbl}]")

    if not seg_labels:
        filters.append(f"[0:v]fps={fps:.0f}[body]")
    elif len(seg_labels) > 1:
        filters.append(f"{''.join(seg_labels)}concat=n={len(seg_labels)}:v=1:a=0[body]")
    else:
        filters.append(f"{seg_labels[0]}copy[body]")

    hook = tl.get("hook")
    if hook:
        h_st = float(hook["start_s"])
        h_en = float(hook["end_s"])
        if actual_dur > 0.5:
            h_en = min(h_en, actual_dur)
            h_st = min(h_st, max(0.0, h_en - 0.6))
        h_spd = float(hook["speed"])
        hook_frames = max(15, int(math.floor(((h_en - h_st) / h_spd) * fps)))
        hook_quant_s = hook_frames / fps
        # Guarantee xfade offset + duration is strictly < frame-quantized hook duration (prevents silent body drop!)
        xfade_s = min(float(hook["xfade_s"]), round(hook_quant_s * 0.42, 3))
        xfade_offset = max(0.12, round((hook_frames - 3) / fps - xfade_s, 3))
        h_zoom = float(hook["zoom"])
        transition = str(hook.get("transition") or "fade")
        zw = max(width, int(round(width * h_zoom / 2) * 2))
        zh = max(height, int(round(height * h_zoom / 2) * 2))
        filters.append(
            f"[0:v]trim=start={h_st:.3f}:end={h_en:.3f},setpts=(PTS-STARTPTS)/{h_spd:.4f},"
            f"scale={zw}:{zh}:flags=lanczos,crop={width}:{height},fps={fps:.0f},"
            f"trim=end_frame={hook_frames},setpts=PTS-STARTPTS,settb=1/{fps:.0f},format=yuv420p[hook]"
        )
        filters.append(f"[body]fps={fps:.0f},settb=1/{fps:.0f},format=yuv420p[bodyf]")
        filters.append(
            f"[hook][bodyf]xfade=transition={transition}:duration={xfade_s:.3f}:offset={xfade_offset:.3f}[vmain]"
        )
    else:
        filters.append("[body]format=yuv420p[vmain]")

    run_cwd: str | None = None
    if sub_abs is not None:
        # Run in subtitle directory with bare filename to avoid FFmpeg filtergraph escaping bugs on Unicode/spaces/colons
        run_cwd = str(sub_abs.parent)
        filters.append(f"[vmain]ass='{sub_abs.name}',format=yuv420p[vout]")
    else:
        filters.append("[vmain]format=yuv420p[vout]")

    graph = ";".join(filters)

    if use_videotoolbox:
        vcodec = [
            "-c:v", "h264_videotoolbox",
            "-b:v", f"{bitrate_k}k",
            "-maxrate", f"{int(bitrate_k * 1.35)}k",
            "-bufsize", f"{bitrate_k * 2}k",
            "-profile:v", "high",
            "-allow_sw", "1",
        ]
    else:
        vcodec = [
            "-c:v", "libx264", "-preset", "veryfast",
            "-b:v", f"{bitrate_k}k", "-maxrate", f"{int(bitrate_k * 1.35)}k", "-bufsize", f"{bitrate_k * 2}k",
            "-profile:v", "high",
        ]

    cmd = [ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-i", str(visual_abs)]
    if audio_abs is not None:
        cmd.extend(["-i", str(audio_abs)])
    cmd.extend(["-filter_complex", graph, "-map", "[vout]"])
    if audio_abs is not None:
        cmd.extend(["-map", "1:a:0", "-c:a", "aac", "-b:a", "160k", "-ar", "48000", "-ac", "2", "-shortest"])
    else:
        cmd.append("-an")
    cmd.extend([
        "-r", f"{fps:.0f}",
        *vcodec,
        "-pix_fmt", "yuv420p",
        "-map_metadata", "-1",
        "-map_chapters", "-1",
        "-fflags", "+bitexact",
        "-flags:v", "+bitexact",
        "-flags:a", "+bitexact",
        "-movflags", "+faststart",
        str(output_abs),
    ])
    proc = subprocess.run(cmd, cwd=run_cwd, capture_output=True, text=True, timeout=600)
    if proc.returncode != 0:
        raise RuntimeError("TIMELINE_RECONSTRUCT_FAILED:" + (proc.stderr or proc.stdout)[-800:])
