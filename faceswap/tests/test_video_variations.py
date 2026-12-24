import sys
import tempfile
import unittest
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from audio_reconstructor import (  # noqa: E402
    _parse_json_scripts,
    _resolve_country_code,
    _select_voice,
    build_tiktok_ass_subtitles,
)
from bgm_synthesizer import STYLES as BGM_STYLES, synthesize_procedural_bgm  # noqa: E402
from video_variations import (  # noqa: E402
    SCHEMA_VERSION,
    TARGET_FPS,
    VideoVariationRenderer,
    build_timeline_plan,
    build_variation_plan,
    normalize_output_dimensions,
)


class VideoVariationV2Tests(unittest.TestCase):
    def test_plan_always_enables_tier_b_modules_and_varies_across_ordinals(self):
        seen_mirrors = set()
        seen_transitions = set()
        seen_durations = set()
        for ordinal in range(1, 31):
            req = {
                "task_id": "tsk-demo",
                "prompt_id": f"prm-{ordinal:03d}",
                "ordinal": ordinal,
                "background_sha256": f"{ordinal:064x}",
                "rgb_sha256": "a" * 64,
                "output_path": f"/tmp/out_{ordinal}.mp4",
            }
            plan = build_variation_plan(
                req, frame_count=1200, fps=30.0,
                source_width=1080, source_height=1926, width=1080, height=1920,
            )
            self.assertEqual(plan["schema"], SCHEMA_VERSION)
            self.assertEqual(
                set(plan["enabled_modules"]),
                {"dynamic_background", "person_composition", "global_color_grade", "timeline_reconstruction"},
            )
            # Legacy useless modules must be gone
            self.assertNotIn("letter_watermark", plan)
            self.assertNotIn("timed_fx", plan)
            self.assertNotIn("person_tilt", plan)
            self.assertEqual(plan["export"]["width"], 1080)
            self.assertEqual(plan["export"]["height"], 1920)
            self.assertEqual(plan["export"]["fps"], TARGET_FPS)
            self.assertEqual(plan["export"]["audio_codec"], "aac")
            self.assertTrue(plan["export"]["strip_metadata"])

            tl = plan["timeline"]
            self.assertEqual(tl["mode"], "hook_and_piecewise_speed")
            self.assertIsNotNone(tl["hook"])
            self.assertEqual(len(tl["segments"]), 3)
            seen_mirrors.add(bool(plan["person_composition"]["mirror"]))
            seen_transitions.add(tl["hook"]["transition"])
            seen_durations.add(round(tl["expected_duration_s"], 1))

        self.assertEqual(seen_mirrors, {True, False})
        self.assertGreaterEqual(len(seen_transitions), 3)
        self.assertGreaterEqual(len(seen_durations), 8)

    def test_dynamic_background_produces_continuous_interframe_motion(self):
        w, h = 270, 480
        # Non-uniform background with gradient + checkerboard so zoom/pan produces measurable pixel deltas
        yy, xx = np.mgrid[0:h, 0:w]
        bg = np.stack([(xx * 255 // w), (yy * 255 // h), ((xx ^ yy) % 256)], axis=-1).astype(np.uint8)
        plan = build_variation_plan(
            {"task_id": "t", "prompt_id": "p1", "ordinal": 1, "background_sha256": "1" * 64},
            frame_count=300, fps=30.0, source_width=w, source_height=h, width=w, height=h,
        )
        renderer = VideoVariationRenderer(
            plan, source_width=w, source_height=h, width=w, height=h, frame_count=300, bg_bgr=bg,
        )
        f0 = renderer.render_background(0)
        f150 = renderer.render_background(150)
        f299 = renderer.render_background(299)
        self.assertEqual(f0.shape, (h, w, 3))
        self.assertFalse(np.array_equal(f0, f150))
        self.assertFalse(np.array_equal(f150, f299))

    def test_person_composition_mirror_and_ambient_fusion_and_composite_lut(self):
        w, h = 240, 426
        out_w, out_h = 240, 426
        plan = build_variation_plan(
            {"task_id": "t", "prompt_id": "p2", "ordinal": 2, "background_sha256": "2" * 64},
            frame_count=120, fps=30.0, source_width=w, source_height=h, width=270, height=480,
        )
        plan["person_composition"]["mirror"] = True
        bg = np.full((h, w, 3), (60, 120, 210), dtype=np.uint8)
        fg = np.zeros((h, w, 3), dtype=np.uint8)
        alpha = np.zeros((h, w), dtype=np.uint8)
        fg[100:260, 30:80] = (180, 140, 100)
        alpha[100:260, 30:80] = 255

        renderer = VideoVariationRenderer(
            plan, source_width=w, source_height=h, width=270, height=480, frame_count=120, bg_bgr=bg,
        )
        w_fg, w_alpha = renderer.apply_foreground(fg, alpha, frame_idx=30)
        # Mirrored silhouette moves to the right half
        self.assertEqual(int(w_alpha[150:220, 30:65].max()), 0)
        self.assertGreater(int(w_alpha[:, w // 2:].max()), 200)

        comp = renderer.apply_composite(bg, 30)
        self.assertEqual(comp.shape, (480, 270, 3))
        self.assertEqual(comp.dtype, np.uint8)

    def test_normalize_output_dimensions_removes_odd_aspect_ratios(self):
        self.assertEqual(normalize_output_dimensions(1080, 1926, 1080), (1080, 1920))
        self.assertEqual(normalize_output_dimensions(720, 1280, 1080), (1080, 1920))
        self.assertEqual(normalize_output_dimensions(1920, 1080, 1080), (1920, 1080))

    def test_short_video_timeline_plan_clamps_safely(self):
        tl = build_timeline_plan(4.0, seed=42)
        self.assertEqual(tl["mode"], "short_speed_only")
        self.assertIsNone(tl["hook"])
        self.assertGreater(tl["expected_duration_s"], 1.0)

    def test_audio_reconstructor_helpers_and_ass_generation(self):
        self.assertEqual(_resolve_country_code("墨西哥", "es"), "MX")
        self.assertEqual(_resolve_country_code("", "es"), "MX")
        v1, lang = _select_voice("MX", "female", seed=10, ordinal=1)
        v2, _ = _select_voice("MX", "female", seed=10, ordinal=2)
        self.assertEqual(lang, "es-MX")
        self.assertNotEqual(v1, v2)

        parsed = _parse_json_scripts('```json\n{"scripts": ["Hola amigos, mira esto increíble para tu día.", "Descubre por qué todos están hablando de esto."]}\n```')
        self.assertEqual(len(parsed), 2)

        with tempfile.TemporaryDirectory() as tmp:
            ass_path = Path(tmp) / "caps.ass"
            build_tiktok_ass_subtitles(
                "Hola amigos mira esta calidad increíble",
                [
                    {"start": 0.1, "end": 0.4, "text": "Hola"},
                    {"start": 0.45, "end": 0.8, "text": "amigos"},
                    {"start": 0.85, "end": 1.2, "text": "mira"},
                    {"start": 1.25, "end": 1.7, "text": "esta"},
                    {"start": 1.75, "end": 2.3, "text": "calidad"},
                ],
                width=1080,
                height=1920,
                time_scale=1.0,
                max_duration_s=10.0,
                seed=7,
                out_ass=ass_path,
            )
            text = ass_path.read_text(encoding="utf-8")
            self.assertIn("Dialogue: 0,", text)
            self.assertIn("PlayResX: 1080", text)
            self.assertIn("PlayResY: 1920", text)

    def test_procedural_bgm_synthesizer_produces_unique_stereo_tracks_per_seed(self):
        import wave

        with tempfile.TemporaryDirectory() as tmp:
            p1 = Path(tmp) / "bgm1.wav"
            p2 = Path(tmp) / "bgm2.wav"
            m1 = synthesize_procedural_bgm(p1, duration_s=4.0, seed=101, style="lofi_rhodes")
            m2 = synthesize_procedural_bgm(p2, duration_s=4.0, seed=202, style="upbeat_pluck")
            self.assertIn(m1["style"], BGM_STYLES)
            self.assertIn(m2["style"], BGM_STYLES)
            self.assertTrue(p1.is_file() and p2.is_file())
            with wave.open(str(p1), "rb") as w1, wave.open(str(p2), "rb") as w2:
                self.assertEqual(w1.getnchannels(), 2)
                self.assertEqual(w1.getframerate(), 48000)
                b1 = w1.readframes(w1.getnframes())
                b2 = w2.readframes(w2.getnframes())
                self.assertNotEqual(b1, b2)
                arr = np.frombuffer(b1, dtype="<i2")
                self.assertGreater(float(np.abs(arr).max()), 1500.0)


if __name__ == "__main__":
    unittest.main()
