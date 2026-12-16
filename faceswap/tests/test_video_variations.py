import sys
import unittest
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from video_variations import (  # noqa: E402
    NON_EMPTY_COMBOS,
    TIMED_FX_TYPES,
    VideoVariationRenderer,
    build_variation_plan,
)


class VideoVariationTests(unittest.TestCase):
    def test_always_selects_at_least_one_variation_and_covers_all_combos(self):
        seen_combos = set()
        seen_fx = set()
        seen_dirs = set()
        seen_mirrors = set()
        for ordinal in range(1, 121):
            req = {
                "task_id": "tsk-demo",
                "prompt_id": f"prm-{ordinal:03d}",
                "ordinal": ordinal,
                "background_sha256": f"{ordinal:064x}",
                "rgb_sha256": "a" * 64,
                "output_path": f"/tmp/out_{ordinal}.mp4",
            }
            plan = build_variation_plan(
                req, frame_count=900, fps=60.0,
                source_width=1080, source_height=1920, width=1080, height=1920,
            )
            enabled = tuple(plan["enabled_modules"])
            self.assertGreaterEqual(len(enabled), 2)
            self.assertLessEqual(len(enabled), 4)
            self.assertIn("person_transform", enabled)
            self.assertIn("letter_watermark", enabled)
            self.assertIsNotNone(plan["person_transform"])
            self.assertIsNotNone(plan["letter_watermark"])
            pt = plan["person_transform"]
            self.assertGreaterEqual(pt["shrink_ratio"], 0.05)
            self.assertLessEqual(pt["shrink_ratio"], 0.15)
            self.assertAlmostEqual(pt["scale"], 1.0 - pt["shrink_ratio"], places=4)
            self.assertGreaterEqual(abs(pt["offset_x_px"]), 5)
            self.assertLessEqual(abs(pt["offset_x_px"]), 10)
            self.assertGreaterEqual(abs(pt["offset_y_px"]), 5)
            self.assertLessEqual(abs(pt["offset_y_px"]), 10)
            self.assertEqual(pt["scope"], "foreground_only")
            seen_mirrors.add(bool(pt["mirror"]))
            seen_combos.add(enabled)
            if plan["person_tilt"] is not None:
                angle = plan["person_tilt"]["angle_deg"]
                self.assertGreaterEqual(abs(angle), 2.8)
                self.assertLessEqual(abs(angle), 3.2)
                self.assertEqual(plan["person_tilt"]["scope"], "foreground_only")
                seen_dirs.add(plan["person_tilt"]["direction"])
            if plan["timed_fx"] is not None:
                fx = plan["timed_fx"]
                self.assertIn(fx["effect"], TIMED_FX_TYPES)
                self.assertGreaterEqual(fx["duration_s"], 2.0)
                self.assertLessEqual(fx["duration_s"], 4.51)
                self.assertLess(fx["start_frame"], fx["end_frame"])
                seen_fx.add(fx["effect"])
            if plan["letter_watermark"] is not None:
                wm = plan["letter_watermark"]
                self.assertAlmostEqual(wm["opacity"], 0.02)
                self.assertTrue(wm["continuous"])
                segs = wm["segments"]
                self.assertGreaterEqual(len(segs), 2)
                self.assertEqual(segs[0]["start_frame"], 0)
                self.assertEqual(segs[-1]["end_frame"], 900)
                prev_zones = None
                for idx, seg in enumerate(segs):
                    self.assertGreaterEqual(seg["duration_s"], 2.95)
                    self.assertLessEqual(seg["duration_s"], 6.05)
                    self.assertGreaterEqual(len(seg["patches"]), 2)
                    self.assertLessEqual(len(seg["patches"]), 3)
                    cur_zones = {p["zone_index"] for p in seg["patches"]}
                    if prev_zones is not None:
                        self.assertTrue(cur_zones.isdisjoint(prev_zones))
                    if idx + 1 < len(segs):
                        self.assertEqual(seg["end_frame"], segs[idx + 1]["start_frame"])
                    prev_zones = cur_zones

        self.assertEqual(seen_combos, {c for c, _ in NON_EMPTY_COMBOS})
        self.assertEqual(seen_fx, set(TIMED_FX_TYPES))
        self.assertEqual(seen_dirs, {"left", "right"})
        self.assertEqual(seen_mirrors, {True, False})

    def test_person_transform_shrinks_mirrors_and_offsets_foreground_only(self):
        w, h = 240, 420
        plan = {
            "schema": "video_variations.v1",
            "seed": 99,
            "enabled_modules": ["person_transform"],
            "person_transform": {
                "shrink_ratio": 0.10,
                "scale": 0.90,
                "mirror": True,
                "offset_x_px": 8,
                "offset_y_px": -6,
                "anchor_ratio": [0.5, 1.0],
                "scope": "foreground_only",
            },
            "person_tilt": None,
            "timed_fx": None,
            "letter_watermark": None,
        }
        fg = np.zeros((h, w, 3), dtype=np.uint8)
        alpha = np.zeros((h, w), dtype=np.uint8)
        # Asymmetric left-side patch so horizontal mirror moves it to the right side
        fg[100:260, 40:90] = (20, 180, 220)
        alpha[100:260, 40:90] = 255
        renderer = VideoVariationRenderer(plan, source_width=w, source_height=h, width=w, height=h)
        out_fg, out_alpha = renderer.apply_foreground(fg, alpha)
        # Shrunk area should be roughly 0.9^2 = 0.81 of original
        area_ratio = float(np.count_nonzero(out_alpha > 127)) / float(np.count_nonzero(alpha > 127))
        self.assertGreater(area_ratio, 0.72)
        self.assertLess(area_ratio, 0.90)
        # Mirrored patch must now be on the right half (x > w/2), with left side transparent
        self.assertEqual(int(out_alpha[150:220, 40:80].max()), 0)
        self.assertGreater(int(out_alpha[:, w // 2:].max()), 200)

    def test_person_tilt_moves_foreground_only_and_leaves_background_level(self):
        plan = {
            "schema": "video_variations.v1",
            "seed": 42,
            "enabled_modules": ["person_tilt"],
            "person_tilt": {
                "direction": "left",
                "angle_deg": 3.0,
                "pivot_ratio": [0.5, 0.85],
                "scale": 1.035,
                "scope": "foreground_only",
            },
            "timed_fx": None,
            "letter_watermark": None,
        }
        w, h = 240, 420
        bg = np.full((h, w, 3), (40, 80, 120), dtype=np.uint8)
        fg = np.zeros((h, w, 3), dtype=np.uint8)
        alpha = np.zeros((h, w), dtype=np.uint8)
        # Vertical centered person silhouette
        fg[80:380, 95:145] = (200, 180, 160)
        alpha[80:380, 95:145] = 255

        renderer = VideoVariationRenderer(plan, source_width=w, source_height=h, width=w, height=h, bg_bgr=bg)
        tilted_fg, tilted_alpha = renderer.apply_foreground(fg, alpha)
        self.assertFalse(np.array_equal(tilted_alpha, alpha))
        # Background blended with tilted foreground keeps corners 100% original background
        a3 = tilted_alpha[..., None].astype(np.uint16)
        comp = ((bg.astype(np.uint16) * (255 - a3) + tilted_fg.astype(np.uint16) * a3 + 127) // 255).astype(np.uint8)
        self.assertTrue(np.array_equal(comp[0:20, 0:20], bg[0:20, 0:20]))
        self.assertTrue(np.array_equal(comp[0:20, w - 20:w], bg[0:20, w - 20:w]))

    def test_all_six_timed_fx_only_modify_active_window(self):
        w, h = 270, 480
        base = np.full((h, w, 3), (110, 125, 140), dtype=np.uint8)
        base[100:380, 70:200] = (150, 140, 130)

        for fx_name in TIMED_FX_TYPES:
            params = {}
            if fx_name == "subtle_light_leak":
                params = {"corner": "top_left", "hue": "amber"}
            elif fx_name == "soft_tone_shift":
                params = {"tone": "warm_amber"}
            elif fx_name == "sparkle_bokeh":
                params = {"orbs": [{"x": 0.1, "y": 0.3, "r_ratio": 0.03, "drift_y": -0.02, "phase": 0.5}]}
            plan = {
                "schema": "video_variations.v1",
                "seed": 123,
                "enabled_modules": ["timed_fx"],
                "person_tilt": None,
                "timed_fx": {
                    "effect": fx_name,
                    "start_s": 1.0,
                    "end_s": 3.0,
                    "duration_s": 2.0,
                    "start_frame": 30,
                    "end_frame": 90,
                    "fade_frames": 6,
                    "params": params,
                },
                "letter_watermark": None,
            }
            renderer = VideoVariationRenderer(plan, source_width=w, source_height=h, width=w, height=h)
            outside_before = renderer.apply_composite(base, 10)
            outside_after = renderer.apply_composite(base, 100)
            inside = renderer.apply_composite(base, 60)
            self.assertTrue(np.array_equal(outside_before, base), f"{fx_name} leaked before window")
            self.assertTrue(np.array_equal(outside_after, base), f"{fx_name} leaked after window")
            self.assertFalse(np.array_equal(inside, base), f"{fx_name} had no effect inside window")
            self.assertEqual(inside.shape, base.shape)
            self.assertEqual(inside.dtype, np.uint8)

    def test_letter_watermark_applies_subtle_2_percent_delta_on_dark_and_bright_bg(self):
        w, h = 540, 960
        plan = {
            "schema": "video_variations.v1",
            "seed": 7,
            "enabled_modules": ["letter_watermark"],
            "person_tilt": None,
            "timed_fx": None,
            "letter_watermark": {
                "opacity": 0.02,
                "patches": [
                    {"text": "K7M9QX", "x_ratio": 0.2, "y_ratio": 0.12, "angle_deg": -8.0, "scale_factor": 1.0},
                    {"text": "R4T8PL", "x_ratio": 0.8, "y_ratio": 0.88, "angle_deg": 10.0, "scale_factor": 1.0},
                ],
            },
        }
        for bg_val in (30, 235):
            bg = np.full((h, w, 3), bg_val, dtype=np.uint8)
            renderer = VideoVariationRenderer(plan, source_width=w, source_height=h, width=w, height=h, bg_bgr=bg)
            out = renderer.apply_composite(bg, 0)
            diff = np.abs(out.astype(np.int16) - bg.astype(np.int16))
            self.assertGreater(int((diff > 0).sum()), 100)
            # 2% opacity should remain subtle (<= 6/255 delta)
            self.assertLessEqual(int(diff.max()), 6)

    def test_rotating_watermark_switches_positions_every_3_to_6_seconds_without_gaps(self):
        w, h = 540, 960
        frame_count, fps = 900, 60.0  # 15 seconds
        # Force a plan containing letter_watermark by picking a matching seed/ordinal
        wm_plan = None
        for ordinal in range(1, 30):
            candidate = build_variation_plan(
                {"task_id": "rot", "prompt_id": f"p-{ordinal}", "ordinal": ordinal, "background_sha256": f"{ordinal:064x}"},
                frame_count=frame_count, fps=fps, source_width=w, source_height=h, width=w, height=h,
            )
            if candidate["letter_watermark"] is not None:
                wm_plan = {**candidate, "person_tilt": None, "timed_fx": None}
                break
        self.assertIsNotNone(wm_plan)
        segs = wm_plan["letter_watermark"]["segments"]
        self.assertEqual(segs[0]["start_frame"], 0)
        self.assertEqual(segs[-1]["end_frame"], frame_count)

        bg = np.full((h, w, 3), 120, dtype=np.uint8)
        renderer = VideoVariationRenderer(wm_plan, source_width=w, source_height=h, width=w, height=h, bg_bgr=bg)

        seg_masks = []
        for seg in segs:
            mid = (seg["start_frame"] + seg["end_frame"]) // 2
            for f_idx in (seg["start_frame"], mid, seg["end_frame"] - 1):
                out = renderer.apply_composite(bg, f_idx)
                diff = np.abs(out.astype(np.int16) - bg.astype(np.int16))
                self.assertGreater(int((diff > 0).sum()), 100, f"missing watermark at frame {f_idx}")
                self.assertLessEqual(int(diff.max()), 6)
            seg_masks.append((np.abs(renderer.apply_composite(bg, mid).astype(np.int16) - bg.astype(np.int16)) > 0)[..., 0])

        for i in range(len(seg_masks) - 1):
            # Adjacent segments must not keep the watermark in the exact same pixels
            overlap = int(np.logical_and(seg_masks[i], seg_masks[i + 1]).sum())
            area = int(seg_masks[i].sum())
            self.assertLess(overlap, area * 0.25, "adjacent watermark segments did not rotate positions")

    def test_short_video_clamps_timed_fx_safely(self):
        plan = build_variation_plan(
            {"task_id": "t", "prompt_id": "p", "ordinal": 2, "background_sha256": "b" * 64},
            frame_count=15, fps=30.0, source_width=320, source_height=480, width=320, height=480,
        )
        self.assertGreaterEqual(len(plan["enabled_modules"]), 1)
        if plan["timed_fx"] is not None:
            self.assertGreaterEqual(plan["timed_fx"]["start_frame"], 0)
            self.assertLessEqual(plan["timed_fx"]["end_frame"], 15)
            self.assertLess(plan["timed_fx"]["start_frame"], plan["timed_fx"]["end_frame"])


if __name__ == "__main__":
    unittest.main()
