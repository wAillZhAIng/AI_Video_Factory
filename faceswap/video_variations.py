"""Fully automatic randomized video variation engine for stream_compose.

Always applies the continuous 3–6s rotating 2% opacity random alphanumeric
watermark across the entire clip, and randomly layers foreground-only tilt
and/or a short timed visual effect (zero manual toggles):
1. ``letter_watermark`` (ALWAYS ON): ~2% opacity random alphanumeric watermark
   patches continuously active from start to end, swapping positions every 3–6s.
2. ``person_tilt`` (random): Foreground-only ±3° tilt (background stays level).
3. ``timed_fx`` (random): Short random-duration (2.0–4.5s) smoothstep visual FX.
"""
from __future__ import annotations

import hashlib
import math
import random
import string
from typing import Any

import cv2
import numpy as np

SCHEMA_VERSION = "video_variations.v1"

# Every clip MUST carry person_transform (5–15% foreground shrink + random mirror
# + ±5–10px XY offset) and the continuous 3–6s rotating 2% opacity watermark,
# randomly combined with person_tilt and/or timed_fx.
NON_EMPTY_COMBOS: tuple[tuple[tuple[str, ...], float], ...] = (
    (("person_transform", "letter_watermark"), 1.0),
    (("person_transform", "person_tilt", "letter_watermark"), 1.5),
    (("person_transform", "timed_fx", "letter_watermark"), 1.5),
    (("person_transform", "person_tilt", "timed_fx", "letter_watermark"), 1.5),
)

TIMED_FX_TYPES: tuple[str, ...] = (
    "warm_glow",
    "soft_zoom_pulse",
    "subtle_light_leak",
    "sparkle_bokeh",
    "film_grain_vignette",
    "soft_tone_shift",
)

# Unambiguous uppercase letters + digits for random watermarks.
WATERMARK_ALPHABET = "".join(c for c in (string.ascii_uppercase + string.digits) if c not in "O0I1")

# Eight peripheral zones (x_min, x_max, y_min, y_max) avoiding the central face/chest band.
# Having >= 6+ zones lets consecutive 2–3 patch segments switch to completely disjoint zones.
WATERMARK_ZONES: tuple[tuple[float, float, float, float], ...] = (
    (0.05, 0.32, 0.05, 0.16),  # upper-left
    (0.37, 0.63, 0.04, 0.14),  # upper-center
    (0.68, 0.94, 0.05, 0.16),  # upper-right
    (0.04, 0.23, 0.36, 0.56),  # mid-left
    (0.77, 0.95, 0.36, 0.56),  # mid-right
    (0.05, 0.33, 0.82, 0.94),  # lower-left
    (0.37, 0.63, 0.84, 0.95),  # lower-center
    (0.67, 0.94, 0.82, 0.94),  # lower-right
)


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


def _smoothstep(x: float) -> float:
    x = max(0.0, min(1.0, x))
    return x * x * (3.0 - 2.0 * x)


def _window_weight(frame_idx: int, start_frame: int, end_frame: int, fade_frames: int) -> float:
    if frame_idx < start_frame or frame_idx >= end_frame:
        return 0.0
    if fade_frames <= 0:
        return 1.0
    rel_in = frame_idx - start_frame
    rel_out = (end_frame - 1) - frame_idx
    w = 1.0
    if rel_in < fade_frames:
        w = min(w, _smoothstep((rel_in + 1) / float(fade_frames + 1)))
    if rel_out < fade_frames:
        w = min(w, _smoothstep((rel_out + 1) / float(fade_frames + 1)))
    return w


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
    """Deterministically build a randomized non-empty variation plan for one clip."""
    seed = _derive_seed(request)
    rng = random.Random(seed)

    combos = [c for c, _ in NON_EMPTY_COMBOS]
    weights = [w for _, w in NON_EMPTY_COMBOS]
    chosen = list(rng.choices(combos, weights=weights, k=1)[0])
    chosen_set = set(chosen)

    plan: dict[str, Any] = {
        "schema": SCHEMA_VERSION,
        "seed": seed,
        "enabled_modules": chosen,
        "person_transform": None,
        "person_tilt": None,
        "timed_fx": None,
        "letter_watermark": None,
    }

    if "person_transform" in chosen_set:
        shrink_ratio = round(rng.uniform(0.05, 0.15), 4)
        scale = round(1.0 - shrink_ratio, 4)
        mirror = rng.random() < 0.5
        offset_x_px = rng.choice((-1, 1)) * rng.randint(5, 10)
        offset_y_px = rng.choice((-1, 1)) * rng.randint(5, 10)
        plan["person_transform"] = {
            "shrink_ratio": shrink_ratio,
            "scale": scale,
            "mirror": mirror,
            "offset_x_px": offset_x_px,
            "offset_y_px": offset_y_px,
            "anchor_ratio": [0.5, 1.0],
            "scope": "foreground_only",
        }

    if "person_tilt" in chosen_set:
        direction = rng.choice(("left", "right"))
        # OpenCV getRotationMatrix2D uses positive angles for CCW (person tilts left).
        magnitude = round(rng.uniform(2.8, 3.2), 2)
        angle_deg = magnitude if direction == "left" else -magnitude
        plan["person_tilt"] = {
            "direction": direction,
            "angle_deg": angle_deg,
            "pivot_ratio": [0.5, 0.85],
            "scale": 1.035,
            "scope": "foreground_only",
        }

    if "timed_fx" in chosen_set and frame_count > 0 and fps > 0:
        total_s = frame_count / float(fps)
        if total_s >= 5.5:
            duration_s = round(rng.uniform(2.0, 4.5), 2)
            margin_s = 0.5
        elif total_s >= 2.0:
            duration_s = round(rng.uniform(max(1.0, total_s * 0.3), min(3.5, total_s * 0.6)), 2)
            margin_s = min(0.3, total_s * 0.1)
        else:
            duration_s = round(max(0.25, total_s * 0.6), 2)
            margin_s = max(0.0, (total_s - duration_s) * 0.25)

        max_start_s = max(margin_s, total_s - margin_s - duration_s)
        start_s = round(rng.uniform(margin_s, max_start_s), 2) if max_start_s > margin_s else round(margin_s, 2)
        end_s = round(min(total_s, start_s + duration_s), 2)
        start_frame = max(0, min(frame_count - 1, int(round(start_s * fps))))
        end_frame = max(start_frame + 1, min(frame_count, int(round(end_s * fps))))
        fade_s = round(min(0.35, max(0.1, (end_s - start_s) * 0.2)), 2)
        fade_frames = max(1, int(round(fade_s * fps)))
        fx_type = rng.choice(TIMED_FX_TYPES)

        fx_params: dict[str, Any] = {}
        if fx_type == "subtle_light_leak":
            fx_params["corner"] = rng.choice(("top_left", "top_right", "bottom_left", "bottom_right"))
            fx_params["hue"] = rng.choice(("amber", "rose", "champagne"))
        elif fx_type == "soft_tone_shift":
            fx_params["tone"] = rng.choice(("warm_amber", "crisp_cool"))
        elif fx_type == "sparkle_bokeh":
            orb_count = rng.randint(10, 14)
            orbs = []
            for _ in range(orb_count):
                # Keep bokeh particles in outer bands away from central face/product.
                side = rng.choice(("left", "right", "top", "bottom"))
                if side == "left":
                    ox, oy = rng.uniform(0.03, 0.24), rng.uniform(0.08, 0.92)
                elif side == "right":
                    ox, oy = rng.uniform(0.76, 0.97), rng.uniform(0.08, 0.92)
                elif side == "top":
                    ox, oy = rng.uniform(0.06, 0.94), rng.uniform(0.03, 0.16)
                else:
                    ox, oy = rng.uniform(0.06, 0.94), rng.uniform(0.84, 0.97)
                orbs.append({
                    "x": round(ox, 4),
                    "y": round(oy, 4),
                    "r_ratio": round(rng.uniform(0.010, 0.026), 4),
                    "drift_y": round(rng.uniform(-0.045, -0.015), 4),
                    "phase": round(rng.uniform(0.0, 2.0 * math.pi), 3),
                })
            fx_params["orbs"] = orbs

        plan["timed_fx"] = {
            "effect": fx_type,
            "start_s": start_s,
            "end_s": end_s,
            "duration_s": round(end_s - start_s, 2),
            "start_frame": start_frame,
            "end_frame": end_frame,
            "fade_frames": fade_frames,
            "params": fx_params,
        }

    if "letter_watermark" in chosen_set and frame_count > 0 and fps > 0:
        patch_count = rng.randint(2, 3)
        tokens = [
            "".join(rng.choice(WATERMARK_ALPHABET) for _ in range(rng.randint(4, 7)))
            for _ in range(patch_count)
        ]
        total_s = frame_count / float(fps)
        segments: list[dict[str, Any]] = []
        cur_s = 0.0
        cur_frame = 0
        prev_zone_indices: set[int] = set()
        all_zone_indices = list(range(len(WATERMARK_ZONES)))

        while cur_frame < frame_count:
            remaining_s = max(0.0, total_s - cur_s)
            if total_s < 3.0 or remaining_s <= 6.0:
                end_s = round(total_s, 3)
                end_frame = frame_count
            elif remaining_s < 9.0:
                # Split remaining [6.0, 9.0) into two valid 3.0–6.0s segments.
                dur_s = rng.uniform(3.0, min(6.0, remaining_s - 3.0))
                end_s = round(cur_s + dur_s, 3)
                end_frame = min(frame_count - 1, max(cur_frame + 1, int(round(end_s * fps))))
            else:
                dur_s = rng.uniform(3.0, 6.0)
                end_s = round(cur_s + dur_s, 3)
                end_frame = min(frame_count - 1, max(cur_frame + 1, int(round(end_s * fps))))

            candidate_zones = [idx for idx in all_zone_indices if idx not in prev_zone_indices]
            if len(candidate_zones) < patch_count:
                candidate_zones = all_zone_indices
            chosen_zones = rng.sample(candidate_zones, k=patch_count)
            prev_zone_indices = set(chosen_zones)

            seg_patches = []
            for text, z_idx in zip(tokens, chosen_zones):
                x0, x1, y0, y1 = WATERMARK_ZONES[z_idx]
                seg_patches.append({
                    "text": text,
                    "zone_index": z_idx,
                    "x_ratio": round(rng.uniform(x0, x1), 4),
                    "y_ratio": round(rng.uniform(y0, y1), 4),
                    "angle_deg": round(rng.uniform(-15.0, 15.0), 1),
                    "scale_factor": round(rng.uniform(0.85, 1.2), 2),
                })

            actual_start_s = round(cur_frame / float(fps), 3)
            actual_end_s = round(end_frame / float(fps), 3)
            segments.append({
                "start_s": actual_start_s,
                "end_s": actual_end_s,
                "duration_s": round(actual_end_s - actual_start_s, 3),
                "start_frame": cur_frame,
                "end_frame": end_frame,
                "patches": seg_patches,
            })
            cur_frame = end_frame
            cur_s = end_frame / float(fps)

        plan["letter_watermark"] = {
            "opacity": 0.02,
            "switch_interval_s": [3.0, 6.0],
            "continuous": True,
            "segments": segments,
        }

    return plan


class VideoVariationRenderer:
    """Precomputes lightweight per-clip variation assets and applies them per frame."""

    def __init__(
        self,
        plan: dict[str, Any],
        *,
        source_width: int,
        source_height: int,
        width: int,
        height: int,
        bg_bgr: np.ndarray | None = None,
    ):
        self.plan = plan
        self.source_width = int(source_width)
        self.source_height = int(source_height)
        self.width = int(width)
        self.height = int(height)
        self._grain_rng = np.random.default_rng(int(plan.get("seed", 0)) ^ 0x5A17C0DE)

        self._fg_matrix: np.ndarray | None = None
        transform_cfg = plan.get("person_transform")
        tilt_cfg = plan.get("person_tilt")
        if transform_cfg or tilt_cfg:
            if transform_cfg:
                ax, ay = transform_cfg.get("anchor_ratio", [0.5, 1.0])
                center = (self.source_width * float(ax), self.source_height * float(ay))
                scale = float(transform_cfg.get("scale", 1.0))
                angle_deg = float(tilt_cfg["angle_deg"]) if tilt_cfg else 0.0
                mirror = bool(transform_cfg.get("mirror", False))
                dx = float(transform_cfg.get("offset_x_px", 0.0))
                dy = float(transform_cfg.get("offset_y_px", 0.0))
            else:
                px, py = tilt_cfg.get("pivot_ratio", [0.5, 0.85])
                center = (self.source_width * float(px), self.source_height * float(py))
                scale = float(tilt_cfg.get("scale", 1.035))
                angle_deg = float(tilt_cfg["angle_deg"])
                mirror = False
                dx, dy = 0.0, 0.0

            m_rs = np.vstack([
                cv2.getRotationMatrix2D(center, angle_deg, scale),
                [0.0, 0.0, 1.0],
            ])
            m_t = np.array([[1.0, 0.0, dx], [0.0, 1.0, dy], [0.0, 0.0, 1.0]], dtype=np.float64)
            if mirror:
                m_flip = np.array(
                    [[-1.0, 0.0, float(self.source_width - 1)], [0.0, 1.0, 0.0], [0.0, 0.0, 1.0]],
                    dtype=np.float64,
                )
                combined = m_t @ m_rs @ m_flip
            else:
                combined = m_t @ m_rs
            self._fg_matrix = combined[:2, :].astype(np.float32)

        self._fx_cfg = plan.get("timed_fx")
        self._vignette_f32: np.ndarray | None = None
        self._leak_grad_f32: np.ndarray | None = None
        self._leak_color_f32: np.ndarray | None = None
        if self._fx_cfg:
            fx_type = self._fx_cfg["effect"]
            if fx_type == "film_grain_vignette":
                self._vignette_f32 = self._build_vignette(self.width, self.height)
            elif fx_type == "subtle_light_leak":
                params = self._fx_cfg.get("params") or {}
                self._leak_grad_f32, self._leak_color_f32 = self._build_light_leak(
                    self.width, self.height, params.get("corner", "top_left"), params.get("hue", "amber")
                )

        self._wm_segments: list[tuple[int, int, list[tuple[int, int, int, int, np.ndarray, np.ndarray]]]] = []
        wm_cfg = plan.get("letter_watermark")
        if wm_cfg:
            bg_ref = None
            if bg_bgr is not None and bg_bgr.size > 0:
                bg_ref = (
                    cv2.resize(bg_bgr, (self.width, self.height), interpolation=cv2.INTER_AREA)
                    if (bg_bgr.shape[1], bg_bgr.shape[0]) != (self.width, self.height)
                    else bg_bgr
                )
            opacity = float(wm_cfg.get("opacity", 0.02))
            segments = wm_cfg.get("segments")
            if segments:
                for seg in segments:
                    rois = self._build_watermark_rois(seg.get("patches") or [], opacity, self.width, self.height, bg_ref)
                    if rois:
                        self._wm_segments.append((int(seg["start_frame"]), int(seg["end_frame"]), rois))
            elif wm_cfg.get("patches"):
                rois = self._build_watermark_rois(wm_cfg["patches"], opacity, self.width, self.height, bg_ref)
                if rois:
                    self._wm_segments.append((0, 1 << 60, rois))

    @staticmethod
    def _build_vignette(width: int, height: int) -> np.ndarray:
        yy, xx = np.ogrid[:height, :width]
        cx, cy = width * 0.5, height * 0.5
        nx = (xx - cx) / max(1.0, cx)
        ny = (yy - cy) / max(1.0, cy)
        r2 = np.clip((nx * nx + ny * ny) * 0.5, 0.0, 1.0).astype(np.float32)
        # Corner darkening mask in [0.0, 0.16]
        return (r2 * 0.16)[..., None]

    @staticmethod
    def _build_light_leak(width: int, height: int, corner: str, hue: str) -> tuple[np.ndarray, np.ndarray]:
        yy, xx = np.ogrid[:height, :width]
        cx = 0.0 if "left" in corner else float(width - 1)
        cy = 0.0 if "top" in corner else float(height - 1)
        diag = math.hypot(width, height) or 1.0
        dist = np.sqrt((xx - cx) ** 2 + (yy - cy) ** 2).astype(np.float32) / diag
        grad = np.clip(1.0 - dist * 1.9, 0.0, 1.0)
        grad = (grad * grad * 0.18)[..., None].astype(np.float32)
        # BGR colors
        palette = {
            "amber": np.array([120.0, 195.0, 255.0], dtype=np.float32),
            "rose": np.array([185.0, 160.0, 255.0], dtype=np.float32),
            "champagne": np.array([175.0, 225.0, 255.0], dtype=np.float32),
        }
        return grad, palette.get(hue, palette["amber"])

    @staticmethod
    def _build_watermark_rois(
        patches: list[dict[str, Any]],
        opacity: float,
        width: int,
        height: int,
        bg_ref: np.ndarray | None,
    ) -> list[tuple[int, int, int, int, np.ndarray, np.ndarray]]:
        short_side = min(width, height)
        base_scale = max(0.35, short_side / 1080.0)
        rois: list[tuple[int, int, int, int, np.ndarray, np.ndarray]] = []

        for patch in patches:
            text = str(patch["text"])
            font_scale = max(0.35, base_scale * float(patch.get("scale_factor", 1.0)))
            thickness = max(1, int(round(2.4 * base_scale)))
            (tw, th), baseline = cv2.getTextSize(text, cv2.FONT_HERSHEY_DUPLEX, font_scale, thickness)
            pad = max(8, int(round(max(tw, th) * 0.35)))
            cw, ch = tw + pad * 2, th + baseline + pad * 2
            canvas = np.zeros((ch, cw), dtype=np.uint8)
            cv2.putText(
                canvas, text, (pad, pad + th), cv2.FONT_HERSHEY_DUPLEX,
                font_scale, 255, thickness, lineType=cv2.LINE_AA,
            )
            angle = float(patch.get("angle_deg", 0.0))
            if abs(angle) > 0.1:
                rot_m = cv2.getRotationMatrix2D((cw * 0.5, ch * 0.5), angle, 1.0)
                canvas = cv2.warpAffine(canvas, rot_m, (cw, ch), flags=cv2.INTER_LINEAR, borderValue=0)

            ys, xs = np.nonzero(canvas)
            if ys.size == 0:
                continue
            canvas = canvas[int(ys.min()):int(ys.max()) + 1, int(xs.min()):int(xs.max()) + 1]
            ph, pw = canvas.shape[:2]
            if ph >= height or pw >= width:
                continue

            cx = int(round(float(patch["x_ratio"]) * width))
            cy = int(round(float(patch["y_ratio"]) * height))
            x0 = max(0, min(width - pw, cx - pw // 2))
            y0 = max(0, min(height - ph, cy - ph // 2))
            x1, y1 = x0 + pw, y0 + ph

            # Pick white vs dark polarity against local background luma so 2% opacity
            # reliably shifts uint8 pixel values (~3-5/255) instead of rounding to 0.
            local_mean = float(bg_ref[y0:y1, x0:x1].mean()) if bg_ref is not None else 120.0
            color_val = 0.0 if local_mean > 155.0 else 255.0
            alpha_f32 = (canvas.astype(np.float32) / 255.0) * opacity
            rois.append((
                y0, y1, x0, x1,
                alpha_f32[..., None],
                np.full((1, 1, 3), color_val, dtype=np.float32),
            ))
        return rois

    def apply_foreground(self, fg: np.ndarray, alpha: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
        """Apply foreground-only transforms (shrink, mirror, XY offset, optional tilt) to RGB + Alpha."""
        if self._fg_matrix is None:
            return fg, alpha
        warped_fg = cv2.warpAffine(
            fg, self._fg_matrix, (self.source_width, self.source_height),
            flags=cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE,
        )
        warped_alpha = cv2.warpAffine(
            alpha, self._fg_matrix, (self.source_width, self.source_height),
            flags=cv2.INTER_LINEAR, borderMode=cv2.BORDER_CONSTANT, borderValue=0,
        )
        return warped_fg, warped_alpha

    def apply_composite(self, frame: np.ndarray, frame_idx: int) -> np.ndarray:
        """Apply timed FX (only inside its window) and 2% random letter watermark."""
        out = frame
        if self._fx_cfg is not None:
            w = _window_weight(
                frame_idx,
                int(self._fx_cfg["start_frame"]),
                int(self._fx_cfg["end_frame"]),
                int(self._fx_cfg["fade_frames"]),
            )
            if w > 0.0:
                out = self._apply_timed_fx(out, frame_idx, w)

        active_rois = self._watermark_rois_for_frame(frame_idx)
        if active_rois:
            if out is frame:
                out = frame.copy()
            for y0, y1, x0, x1, a3, color in active_rois:
                roi = out[y0:y1, x0:x1].astype(np.float32)
                blended = roi * (1.0 - a3) + color * a3
                out[y0:y1, x0:x1] = np.clip(np.rint(blended), 0, 255).astype(np.uint8)
        return out

    def _watermark_rois_for_frame(self, frame_idx: int) -> list[tuple[int, int, int, int, np.ndarray, np.ndarray]] | None:
        for start_f, end_f, rois in self._wm_segments:
            if start_f <= frame_idx < end_f:
                return rois
        return self._wm_segments[-1][2] if self._wm_segments else None

    def _apply_timed_fx(self, frame: np.ndarray, frame_idx: int, w: float) -> np.ndarray:
        fx_type = self._fx_cfg["effect"]
        h, wd = frame.shape[:2]

        if fx_type == "warm_glow":
            small = cv2.resize(frame, (max(8, wd // 4), max(8, h // 4)), interpolation=cv2.INTER_AREA)
            blur = cv2.GaussianBlur(small, (0, 0), sigmaX=7.0)
            bloom = cv2.resize(blur, (wd, h), interpolation=cv2.INTER_LINEAR).astype(np.float32)
            # Subtle golden tint on bloom highlights
            bloom[..., 0] *= 0.90
            bloom[..., 1] *= 1.00
            bloom[..., 2] *= 1.08
            strength = 0.18 * w
            mixed = frame.astype(np.float32) * (1.0 - strength * 0.35) + bloom * strength
            return np.clip(np.rint(mixed), 0, 255).astype(np.uint8)

        if fx_type == "soft_zoom_pulse":
            scale = 1.0 + 0.045 * w
            mat = cv2.getRotationMatrix2D((wd * 0.5, h * 0.45), 0.0, scale)
            return cv2.warpAffine(frame, mat, (wd, h), flags=cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)

        if fx_type == "subtle_light_leak" and self._leak_grad_f32 is not None and self._leak_color_f32 is not None:
            # Gentle shimmer modulation inside window
            progress = (frame_idx - int(self._fx_cfg["start_frame"])) / max(
                1.0, float(int(self._fx_cfg["end_frame"]) - int(self._fx_cfg["start_frame"]))
            )
            pulse = 0.85 + 0.15 * math.sin(progress * math.pi * 2.0)
            a = self._leak_grad_f32 * (w * pulse)
            mixed = frame.astype(np.float32) * (1.0 - a) + self._leak_color_f32 * a
            return np.clip(np.rint(mixed), 0, 255).astype(np.uint8)

        if fx_type == "sparkle_bokeh":
            overlay = frame.astype(np.float32)
            params = self._fx_cfg.get("params") or {}
            start_f = int(self._fx_cfg["start_frame"])
            span = max(1, int(self._fx_cfg["end_frame"]) - start_f)
            prog = (frame_idx - start_f) / float(span)
            short_side = min(wd, h)
            for orb in params.get("orbs") or []:
                cx = int(round(float(orb["x"]) * wd))
                cy = int(round((float(orb["y"]) + float(orb["drift_y"]) * prog) * h))
                rad = max(3, int(round(float(orb["r_ratio"]) * short_side)))
                x0, x1 = max(0, cx - rad), min(wd, cx + rad + 1)
                y0, y1 = max(0, cy - rad), min(h, cy + rad + 1)
                if x1 <= x0 or y1 <= y0:
                    continue
                twinkle = 0.55 + 0.45 * math.sin(prog * 2.0 * math.pi + float(orb["phase"]))
                strength = 0.22 * w * twinkle
                yy, xx = np.ogrid[y0:y1, x0:x1]
                r2 = ((xx - cx) ** 2 + (yy - cy) ** 2).astype(np.float32) / float(rad * rad)
                falloff = np.clip(1.0 - r2, 0.0, 1.0)
                mask = (falloff * falloff * strength)[..., None]
                # Soft warm-white bokeh orb (BGR)
                orb_color = np.array([220.0, 242.0, 255.0], dtype=np.float32)
                roi = overlay[y0:y1, x0:x1]
                overlay[y0:y1, x0:x1] = roi * (1.0 - mask) + orb_color * mask
            return np.clip(np.rint(overlay), 0, 255).astype(np.uint8)

        if fx_type == "film_grain_vignette" and self._vignette_f32 is not None:
            f32 = frame.astype(np.float32)
            # Light monochrome grain (half-res upsampled for speed and organic look)
            gh, gw = max(8, h // 2), max(8, wd // 2)
            noise_small = self._grain_rng.normal(0.0, 4.5 * w, size=(gh, gw)).astype(np.float32)
            noise = cv2.resize(noise_small, (wd, h), interpolation=cv2.INTER_LINEAR)[..., None]
            f32 = f32 * (1.0 - self._vignette_f32 * w) + noise
            return np.clip(np.rint(f32), 0, 255).astype(np.uint8)

        if fx_type == "soft_tone_shift":
            tone = (self._fx_cfg.get("params") or {}).get("tone", "warm_amber")
            f32 = frame.astype(np.float32)
            # Subtle product-safe split tone (±6%) + tiny contrast lift
            if tone == "warm_amber":
                gains = np.array([1.0 - 0.045 * w, 1.0 + 0.01 * w, 1.0 + 0.055 * w], dtype=np.float32)
            else:
                gains = np.array([1.0 + 0.055 * w, 1.0 + 0.015 * w, 1.0 - 0.04 * w], dtype=np.float32)
            f32 = (f32 - 128.0) * (1.0 + 0.035 * w) + 128.0
            f32 *= gains
            return np.clip(np.rint(f32), 0, 255).astype(np.uint8)

        return frame
