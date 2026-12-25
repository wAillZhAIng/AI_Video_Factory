import sys
import unittest
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from analyzer import cluster_faces, score_clusters  # noqa: E402
from config import load_config  # noqa: E402
from core import (age_group, estimate_yaw, fade_by_angle, fade_by_visibility, iou, lab_match, box_mask)  # noqa: E402
from face_synthesizer import build_prompt, nationality, passes_similarity  # noqa: E402
from stream_compose import _analysis_cache_key  # noqa: E402


def unit(*values):
    v = np.array(values, dtype=np.float32)
    return v / np.linalg.norm(v)


class LogicTests(unittest.TestCase):
    def test_yaw_is_small_for_frontal_and_large_for_profile(self):
        frontal = np.array([[30, 40], [70, 40], [50, 60], [35, 80], [65, 80]], np.float32)
        profile = np.array([[30, 40], [70, 40], [74, 60], [40, 80], [68, 80]], np.float32)
        self.assertLess(estimate_yaw(frontal), 5)
        self.assertGreater(estimate_yaw(profile), 50)

    def test_angle_fade_is_linear_between_start_and_end(self):
        self.assertEqual(fade_by_angle(40, 50, 65), 1.0)
        self.assertAlmostEqual(fade_by_angle(57.5, 50, 65), .5)
        self.assertEqual(fade_by_angle(70, 50, 65), 0.0)

    def test_visibility_fade_skips_heavily_covered_face(self):
        self.assertEqual(fade_by_visibility(.6, .5, .32), 1.0)
        self.assertEqual(fade_by_visibility(.30, .5, .32), 0.0)
        self.assertAlmostEqual(fade_by_visibility(.41, .5, .32), .5)

    def test_primary_speaker_is_the_frequent_large_central_face(self):
        host, bystander = unit(1, 0, 0, .1), unit(0, 1, 0, .1)
        observations = []
        for frame in range(10):
            observations.append({"frame": frame, "embedding": host, "area": .12, "center": .9})
            if frame < 3:
                observations.append({"frame": frame, "embedding": bystander, "area": .02, "center": .2})
        ranked = score_clusters(cluster_faces(observations, .45), 10)
        self.assertEqual(len(ranked), 2)
        self.assertGreater(float(np.dot(ranked[0]["centroid"], host)), .99)
        self.assertGreater(ranked[0]["score"], ranked[1]["score"] * 2)

    def test_iou(self):
        self.assertAlmostEqual(iou(np.array([0, 0, 10, 10.]), np.array([0, 0, 10, 10.])), 1.0)
        self.assertEqual(iou(np.array([0, 0, 1, 1.]), np.array([5, 5, 6, 6.])), 0.0)

    def test_age_group_buckets(self):
        self.assertEqual(age_group("20-29"), "20s")
        self.assertEqual(age_group("30-39"), "30s")
        self.assertEqual(age_group("60-69"), "40s+")

    def test_country_gender_prompt_selection(self):
        self.assertEqual(nationality("美国"), "American")
        self.assertEqual(nationality("jp"), "Japanese")
        self.assertEqual(nationality("Atlantis"), "")
        prompt = build_prompt("德国", "female", "30s")
        self.assertIn("German woman", prompt)
        self.assertIn("no glasses", prompt)
        self.assertIn("German man", build_prompt("DE", "male", "20s"))

    def test_lab_match_moves_colour_toward_reference_on_visible_pixels_only(self):
        source = np.full((64, 64, 3), (90, 100, 150), np.uint8)
        reference = np.full((64, 64, 3), (120, 140, 200), np.uint8)
        weight = np.ones((64, 64), np.float32)
        out = lab_match(source, reference, weight)
        self.assertLess(abs(int(out.mean()) - int(reference.mean())), abs(int(source.mean()) - int(reference.mean())))
        self.assertTrue(np.array_equal(lab_match(source, reference, np.zeros((64, 64), np.float32)), source))

    def test_box_mask_keeps_face_interior_opaque_and_fades_borders(self):
        for blur in (0.12, 0.28):
            m = box_mask(256, blur)
            self.assertGreaterEqual(m[128, 128], .99)
            self.assertGreaterEqual(m[int(.40 * 256), int(.36 * 256)], .99)
            self.assertGreaterEqual(m[int(.72 * 256), 128], .99)
            self.assertLess(m[0, 0], 0.3)

    def test_config_validation(self):
        cfg = load_config(overrides={"multi_host_mode": "swap_top_two"})
        self.assertEqual(cfg["multi_host_mode"], "swap_top_two")
        self.assertEqual(cfg["swap_passes"], 2)
        self.assertFalse(cfg["enhancer_enabled"])
        self.assertEqual(cfg["frame_stride_60fps"], 2)
        with self.assertRaises(ValueError):
            load_config(overrides={"multi_host_mode": "everyone"})
        with self.assertRaises(ValueError):
            load_config(overrides={"enhancer_blend": 2})
        with self.assertRaises(ValueError):
            load_config(overrides={"frame_stride_60fps": 3})

    def test_diversity_and_lab_strength(self):
        p1 = build_prompt("MX", "female", "20s", variant_idx=0)
        p2 = build_prompt("MX", "female", "20s", variant_idx=1)
        self.assertNotEqual(p1, p2)
        host = unit(1, 0, 0, 0)
        close = unit(0.95, 0.2, 0, 0)
        far = unit(0, 1, 0, 0)
        ok_close, _ = passes_similarity(close, host_embedding=host, max_host_similarity=0.35)
        ok_far, _ = passes_similarity(far, host_embedding=host, exclude_embeddings=[unit(0, 0, 1, 0)], max_host_similarity=0.35, dedup_similarity=0.55)
        self.assertFalse(ok_close)
        self.assertTrue(ok_far)
        src = np.full((32, 32, 3), (80, 90, 120), np.uint8)
        ref = np.full((32, 32, 3), (140, 160, 200), np.uint8)
        w = np.ones((32, 32), np.float32)
        self.assertTrue(np.array_equal(lab_match(src, ref, w, strength=0.0), src))
        half = lab_match(src, ref, w, strength=0.5)
        full = lab_match(src, ref, w, strength=1.0)
        self.assertGreater(int(full.mean()), int(half.mean()))
        self.assertGreater(int(half.mean()), int(src.mean()))

    def test_analysis_cache_key_changes_with_stride(self):
        cfg = load_config()
        k1 = _analysis_cache_key("a" * 64, cfg, 1)
        k2 = _analysis_cache_key("a" * 64, cfg, 2)
        self.assertNotEqual(k1, k2)

    def test_mflux_default_size_is_512(self):
        self.assertEqual(load_config("/nonexistent/config.yaml")["mflux_size"], 512)

    def test_roi_blend_matches_full_frame_blend(self):
        import cv2
        from stream_compose import _blend_roi, _face_roi_bounds, _roi_matrix

        rng = np.random.default_rng(7)
        w, h = 400, 600
        fg = rng.integers(0, 255, (h, w, 3), dtype=np.uint8)
        swapped = rng.integers(0, 255, (256, 256, 3), dtype=np.uint8)
        base = box_mask(256, 0.12)
        matrix = np.array([[0.62, 0.05, 100.0], [-0.05, 0.62, 180.0]], np.float32)
        full_mask = cv2.warpAffine(base * 0.9, matrix, (w, h), flags=cv2.INTER_LINEAR)
        full_patch = cv2.warpAffine(swapped, matrix, (w, h), flags=cv2.INTER_LINEAR)
        m3 = full_mask[..., None]
        expected = np.clip(fg * (1.0 - m3) + full_patch * m3, 0, 255).astype(np.uint8)

        bounds = _face_roi_bounds(matrix, w, h)
        self.assertIsNotNone(bounds)
        size = (bounds[2] - bounds[0], bounds[3] - bounds[1])
        shifted = _roi_matrix(matrix, bounds)
        roi_mask = cv2.warpAffine(base * 0.9, shifted, size, flags=cv2.INTER_LINEAR)
        roi_patch = cv2.warpAffine(swapped, shifted, size, flags=cv2.INTER_LINEAR)
        out = fg.copy()
        _blend_roi(out, roi_patch, roi_mask[..., None], bounds)
        self.assertLessEqual(int(np.abs(out.astype(int) - expected.astype(int)).max()), 1)
        self.assertIsNone(_face_roi_bounds(np.array([[1, 0, 5000.0], [0, 1, 5000.0]], np.float32), w, h))

    def test_encode_cmd_videotoolbox_and_software_fallback(self):
        from fractions import Fraction
        from stream_compose import _build_encode_cmd

        hw = _build_encode_cmd(1080, 1920, Fraction(60, 1), 3416, 18, "out.mp4", use_videotoolbox=True)
        self.assertIn("h264_videotoolbox", hw)
        self.assertEqual(hw[hw.index("-q:v") + 1], "68")
        self.assertEqual(hw[hw.index("-bf") + 1], "0")
        self.assertIn("yuv420p", hw)
        sw = _build_encode_cmd(1080, 1920, Fraction(60, 1), 3416, 18, "out.mp4", use_videotoolbox=False)
        self.assertIn("libx264", sw)
        self.assertNotIn("h264_videotoolbox", sw)

    def test_synthesize_uses_relaxed_fallback_when_strict_yaw_fails(self):
        import tempfile
        from types import SimpleNamespace
        from unittest import mock
        import cv2
        import face_synthesizer as fs

        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            cfg = {"face_retries": 6, "max_host_similarity": 0.35, "library_dedup_similarity": 0.55}

            def fake_gen(_cfg, _prompt, _seed, out_path):
                img = np.zeros((128, 128, 3), dtype=np.uint8)
                cv2.rectangle(img, (20, 20), (100, 100), (200, 200, 200), 2)
                cv2.line(img, (20, 20), (100, 100), (255, 255, 255), 1)
                cv2.imwrite(str(out_path), img)

            # yaw=15.0 fails strict (12.0) but passes relaxed (20.0)
            face = SimpleNamespace(yaw=15.0, bbox=(10, 10, 110, 110), kps=np.zeros((5, 2), dtype=np.float32))
            detector = lambda _img: [face]
            attributes = lambda _img, _kps: ("female", "20-29")
            embedder = lambda _img, _kps: unit(0, 1, 0, 0)

            with mock.patch.object(fs, "generate_image", side_effect=fake_gen):
                result = fs.synthesize(
                    cfg, "MX", "female", "20s", 100, work,
                    detector, embedder, attributes,
                    host_embedding=unit(1, 0, 0, 0),
                )
            self.assertEqual(result["attempts"], 5)
            self.assertTrue(Path(result["path"]).is_file())

    def test_auto_face_pool_claims_distinct_faces_and_rejects_host_similarity(self):
        import tempfile
        import cv2
        from face_synthesizer import claim_or_pick_pooled_face, country_code, save_to_face_pool

        self.assertEqual(country_code("墨西哥"), "MX")
        self.assertEqual(country_code("Mexican"), "MX")
        self.assertEqual(country_code("US"), "US")

        with tempfile.TemporaryDirectory() as tmp:
            cache_root = Path(tmp)
            rng = np.random.default_rng(123)
            host_vec = rng.normal(size=512).astype(np.float32)
            host_vec /= np.linalg.norm(host_vec)

            # Seed 1 face too similar to host + 5 orthogonal faces
            close_img = cache_root / "close.png"
            img_arr = np.full((64, 64, 3), 120, dtype=np.uint8)
            cv2.imwrite(str(close_img), img_arr)
            save_to_face_pool(
                cache_root, country="墨西哥", gender="female", age_group_val="20s",
                face_path=close_img, embedding=host_vec, seed=1,
            )
            ortho = np.eye(512, dtype=np.float32)
            for idx in range(5):
                f_path = cache_root / f"face_{idx}.png"
                img = np.full((64, 64, 3), 40 + idx * 30, dtype=np.uint8)
                cv2.imwrite(str(f_path), img)
                # Ensure orthogonal to host_vec via Gram-Schmidt
                v = ortho[idx] - float(np.dot(ortho[idx], host_vec)) * host_vec
                v = (v / np.linalg.norm(v)).astype(np.float32)
                save_to_face_pool(
                    cache_root, country="MX", gender="female", age_group_val="20s",
                    face_path=f_path, embedding=v, seed=100 + idx,
                )

            picked_ids = []
            for ordinal in range(1, 6):
                hit, _ = claim_or_pick_pooled_face(
                    cache_root, claim_scope="task_person_g1", claim_tag=f"ord_{ordinal:02d}_primary",
                    country="MX", gender="female", age_group_val="20s", seed=1000 + ordinal,
                    host_embedding=host_vec, base_exclude=[], max_host_similarity=0.35, dedup_similarity=0.55,
                )
                self.assertIsNotNone(hit)
                self.assertTrue(hit["pool_hit"])
                self.assertEqual(hit["attempts"], 0)
                picked_ids.append(hit["pool_entry_id"])
            self.assertEqual(len(set(picked_ids)), 5)

            # 6th ordinal has exhausted all 5 non-host faces -> returns None cleanly so mflux synthesizes a fresh 6th face
            miss, excl = claim_or_pick_pooled_face(
                cache_root, claim_scope="task_person_g1", claim_tag="ord_06_primary",
                country="MX", gender="female", age_group_val="20s", seed=1006,
                host_embedding=host_vec, base_exclude=[], max_host_similarity=0.35, dedup_similarity=0.55,
            )
            self.assertIsNone(miss)
            self.assertEqual(len(excl), 5)

            # Emergency fallback picks a valid non-host face rather than letting cold mflux failure crash compose
            from face_synthesizer import pick_emergency_fallback_face
            em = pick_emergency_fallback_face(
                cache_root, claim_scope="task_person_g1", claim_tag="ord_06_primary",
                gender="female", seed=1006, host_embedding=host_vec, base_exclude=[], max_host_similarity=0.35,
            )
            self.assertIsNotNone(em)
            self.assertTrue(em["pool_hit"])

    def test_compute_lane_config_validation(self):
        self.assertEqual(load_config(overrides={"compute_lane": "ane"})["compute_lane"], "ane")
        self.assertEqual(load_config(overrides={"compute_lane": "gpu"})["compute_lane"], "gpu")
        with self.assertRaises(ValueError):
            load_config(overrides={"compute_lane": "tpu"})


if __name__ == "__main__":
    unittest.main()
