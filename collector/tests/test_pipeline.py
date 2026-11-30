from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from src.cleanup import cleanup_run_artifacts
from src.downloader import DownloadQualityError
from src.excel_input import KeywordSpec
from src.metrics import MetricSnapshot
from src.pipeline import NoKeywords, Pipeline
from src.tiktok_search import SearchHit
from src.vidbee_handoff import VidBeeHandoffResult, VidBeeTask, VidBeeTaskLookup
from src.video_analysis import decision_for


class _Browser:
    def __init__(self):
        self.page = object()
        self.closed = False

    def open(self, _url: str):
        return self.page

    def close_page(self, page) -> None:
        self.closed = page is self.page

    def check_for_verification(self, page) -> None:
        assert page is self.page

    def close(self) -> None:
        pass


class PipelineProductGateTest(unittest.TestCase):
    def _pipeline(self, root: Path) -> Pipeline:
        return Pipeline(root, root / "config.yaml")

    def _metrics(self) -> MetricSnapshot:
        return MetricSnapshot(1_200, 100_000, "test")

    def test_reference_mismatch_never_calls_download(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            reference = root / "reference.png"
            preview = root / "preview.jpg"
            reference.write_bytes(b"reference")
            preview.write_bytes(b"preview")
            pipeline = self._pipeline(root)
            browser = _Browser()
            spec = KeywordSpec("Product", (reference,), "fingerprint")
            hit = SearchHit("https://www.tiktok.com/@creator/video/123", "123")
            result = {"product_match": "fail", "reference_product_match": "fail", "reference_product_confidence": "0.990", "reference_product_match_reason": "different package", "reference_product_match_method": "vision_api"}
            with patch("src.pipeline.read_metrics", return_value=self._metrics()), patch(
                "src.pipeline.capture_product_preview_frames", return_value=[preview]
            ), patch("src.pipeline.match_product_references", return_value=result), patch("src.pipeline.download_video") as download:
                row = pipeline.process_hit(browser, spec, hit, {})

            self.assertEqual(row["decision"], "rejected")
            self.assertEqual(row["reason"], "product_reference_mismatch")
            download.assert_not_called()
            self.assertTrue(browser.closed)

    def test_reference_pass_reaches_download(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            reference = root / "reference.png"
            preview = root / "preview.jpg"
            video = root / "video.mp4"
            contact_sheet = root / "contact.jpg"
            for path in (reference, preview, video, contact_sheet):
                path.write_bytes(b"content")
            pipeline = self._pipeline(root)
            browser = _Browser()
            spec = KeywordSpec("Product", (reference,), "fingerprint")
            hit = SearchHit("https://www.tiktok.com/@creator/video/456", "456")
            result = {"product_match": "pass", "reference_product_match": "pass", "reference_product_confidence": "0.990", "reference_product_match_reason": "same package", "reference_product_match_method": "vision_api"}
            analysis = {"product_match": "uncertain", "ai_origin": "likely_real", "cutout_suitability": "pass", "analysis_method": "contact_sheet_test"}
            with patch("src.pipeline.read_metrics", return_value=self._metrics()), patch(
                "src.pipeline.capture_product_preview_frames", return_value=[preview]
            ), patch("src.pipeline.match_product_references", return_value=result), patch(
                "src.pipeline.download_video", return_value=video
            ) as download, patch(
                "src.pipeline.probe_video_quality", return_value={"width": 1080, "height": 1920, "video_bitrate": 3_000_000}
            ), patch("src.pipeline.write_download_metadata"), patch(
                "src.pipeline.make_contact_sheet", return_value=(contact_sheet, [preview])
            ), patch("src.pipeline.analyze_contact_sheet", return_value=analysis), patch("src.pipeline.save_analysis"):
                row = pipeline.process_hit(browser, spec, hit, {})

            download.assert_called_once()
            self.assertEqual(download.call_args.args[4:], (2, 1.5, 1024, 1080, 1920, 0))
            self.assertEqual(row["product_match"], "uncertain")
            self.assertEqual(row["decision"], "manual_review")

    def test_vidbee_strategy_queues_after_product_gate_without_page_download(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "config.yaml").write_text("download_strategy: vidbee_handoff\n", encoding="utf-8")
            pipeline = self._pipeline(root)
            browser = _Browser()
            hit = SearchHit("https://www.tiktok.com/@creator/video/vidbee-1", "vidbee-1")
            task = VidBeeTask("task-1", "queued")
            with patch("src.pipeline.read_metrics", return_value=self._metrics()), patch.object(
                pipeline.vidbee, "queue_download", return_value=VidBeeHandoffResult(True, "queued", task)
            ) as handoff, patch("src.pipeline.download_video") as download:
                row = pipeline.process_hit(browser, KeywordSpec("Product", (), "fingerprint"), hit, {})

            self.assertEqual(row["decision"], "manual_review")
            self.assertEqual(row["reason"], "vidbee_download_pending")
            self.assertEqual(row["vidbee_task_id"], "task-1")
            self.assertEqual(handoff.call_args.args[0:3], (hit.url, hit.video_id, pipeline.config["downloads_dir"]))
            download.assert_not_called()
            self.assertTrue(browser.closed)

    def test_vidbee_completed_task_is_verified_and_kept_out_of_accepted_without_watermark_proof(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "config.yaml").write_text("download_strategy: vidbee_handoff\n", encoding="utf-8")
            pipeline = self._pipeline(root)
            video = pipeline.config["downloads_dir"] / "vidbee-2.mp4"
            contact_sheet = root / "contact.jpg"
            preview = root / "preview.jpg"
            video.write_bytes(b"x" * 2048)
            contact_sheet.write_bytes(b"content")
            preview.write_bytes(b"content")
            browser = _Browser()
            hit = SearchHit("https://www.tiktok.com/@creator/video/vidbee-2", "vidbee-2")
            previous = pipeline._base_row(KeywordSpec("Product", (), "fingerprint"), hit)
            previous.update({"decision": "manual_review", "reason": "vidbee_download_pending", "vidbee_task_id": "task-2", "likes": 1_200, "views": 100_000})
            task = VidBeeTask("task-2", "completed", str(video), "sha256")
            analysis = {"product_match": "pass", "ai_origin": "likely_real", "cutout_suitability": "pass", "analysis_method": "contact_sheet_test"}
            with patch.object(
                pipeline.vidbee, "lookup_task", return_value=VidBeeTaskLookup(True, "ok", task)
            ), patch("src.pipeline.probe_video_quality", return_value={"width": 1080, "height": 1920, "video_bitrate": 3_000_000}), patch(
                "src.pipeline.write_download_metadata"
            ), patch("src.pipeline.make_contact_sheet", return_value=(contact_sheet, [preview])), patch(
                "src.pipeline.analyze_contact_sheet", return_value=analysis
            ), patch("src.pipeline.save_analysis"), patch("src.pipeline.read_metrics") as metrics:
                row = pipeline.process_hit(browser, KeywordSpec("Product", (), "fingerprint"), hit, {previous["checkpoint_key"]: previous})

            self.assertEqual(row["download_path"], str(video))
            self.assertEqual(row["download_width"], 1080)
            self.assertEqual(row["decision"], "manual_review")
            self.assertEqual(row["reason"], "watermark_unverified")
            metrics.assert_not_called()
            self.assertFalse(browser.closed)

    def test_final_acceptance_rule_comes_from_config(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pipeline = self._pipeline(Path(tmp))
            analysis = {"product_match": "pass", "ai_origin": "likely_real", "cutout_suitability": "pass"}

            self.assertEqual(decision_for(analysis, True, pipeline.config)[0], "accepted")
            pipeline.config["accepted_ai_origin"] = "likely_ai"
            self.assertEqual(decision_for(analysis, True, pipeline.config)[0], "rejected")

    def test_changed_screening_config_reprocesses_checkpoint(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pipeline = self._pipeline(root)
            checkpoint = {
                "product:789": {
                    "checkpoint_key": "product:789",
                    "reference_image_fingerprint": "fingerprint",
                    "screening_config_fingerprint": "old-config",
                    "reason": "all_gates_passed",
                }
            }
            browser = _Browser()
            spec = KeywordSpec("Product", (), "fingerprint")
            hit = SearchHit("https://www.tiktok.com/@creator/video/789", "789")
            with patch("src.pipeline.read_metrics", return_value=self._metrics()), patch(
                "src.pipeline.download_video", side_effect=RuntimeError("stop after proving reprocess")
            ):
                row = pipeline.process_hit(browser, spec, hit, checkpoint)

            self.assertEqual(row["reason"], "processing_error")

    def test_changed_api_key_environment_name_reprocesses_checkpoint(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config_path = root / "config.yaml"
            config_path.write_text("product_match_api_key_env: FIRST_VISION_KEY\n", encoding="utf-8")
            first = Pipeline(root, config_path)
            checkpoint = {"screening_config_fingerprint": first._screening_config_fingerprint}

            config_path.write_text("product_match_api_key_env: SECOND_VISION_KEY\n", encoding="utf-8")
            second = Pipeline(root, config_path)

            self.assertFalse(second._resume_matches_current_config(checkpoint))

    def test_changed_minimum_file_size_invalidates_checkpoint(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pipeline = self._pipeline(Path(tmp))
            checkpoint = {"screening_config_fingerprint": pipeline._screening_config_fingerprint}
            pipeline.config["download_min_file_bytes"] = 10_000_000
            pipeline._screening_config_fingerprint = pipeline._config_fingerprint()
            self.assertFalse(pipeline._resume_matches_current_config(checkpoint))

    def test_quality_rejection_marks_legacy_download_for_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pipeline = self._pipeline(root)
            video = pipeline.config["downloads_dir"] / "quality-1.mp4"
            video.write_bytes(b"legacy-media")
            browser = _Browser()
            spec = KeywordSpec("Product", (), "fingerprint")
            hit = SearchHit("https://www.tiktok.com/@creator/video/quality-1", "quality-1")
            error = DownloadQualityError("declared 720x1280", video)
            with patch("src.pipeline.read_metrics", return_value=self._metrics()), patch(
                "src.pipeline.download_video", side_effect=error
            ):
                row = pipeline.process_hit(browser, spec, hit, {})

            self.assertEqual(row["decision"], "rejected")
            self.assertEqual(row["reason"], "download_quality_below_minimum")
            self.assertEqual(row["download_path"], str(video))
            cleanup_run_artifacts([row], pipeline.config, (), None)
            self.assertFalse(video.exists())
            self.assertEqual(row["download_path"], "")

    def test_run_flushes_outputs_before_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pipeline = self._pipeline(root)
            browser = _Browser()
            with patch("src.pipeline.BrowserClient") as browser_client, patch(
                "src.pipeline.read_keyword_specs", return_value=[]
            ), patch("src.pipeline.cleanup_run_artifacts", return_value=True) as cleanup:
                browser_client.return_value.connect.return_value = browser
                with self.assertRaises(NoKeywords):
                    pipeline.run()

            cleanup.assert_called_once_with(pipeline.rows, pipeline.config, set(), pipeline.logger)
            self.assertTrue((root / "output" / "candidates.csv").exists())


class PipelineScreeningOutputTest(unittest.TestCase):
    def _pipeline(self, root: Path) -> Pipeline:
        return Pipeline(root, root / "config.yaml")

    def _screen_output(self, pipeline: Pipeline, row: dict[str, object], resumed: bool = False) -> str:
        with patch("builtins.print") as terminal:
            pipeline._print_screening_result(row, resumed=resumed)

        terminal.assert_called_once()
        self.assertTrue(terminal.call_args.kwargs.get("flush"))
        output = str(terminal.call_args.args[0])
        self.assertIn("[SCREEN]", output)
        self.assertIn(f"video_id={row['video_id']}", output)
        self.assertIn(f"decision={str(row['decision']).upper()}", output)
        self.assertIn(f"reason={row['reason']}", output)
        self.assertIn("detail=", output)
        self.assertTrue(output.split("detail=", 1)[1].strip())
        return output

    def test_metric_rejection_prints_measured_values_and_thresholds(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pipeline = self._pipeline(Path(tmp))
            row = {
                "video_id": "metric-1",
                "decision": "rejected",
                "reason": "metric_threshold",
                "likes": 900,
                "views": 99_999,
                "like_view_ratio": "0.009000",
            }

            output = self._screen_output(pipeline, row)

            self.assertIn("likes=900", output)
            self.assertIn("views=99999", output)
            self.assertIn("0.009000", output)
            self.assertIn("100000", output)
            self.assertIn("0.012", output)

    def test_product_mismatch_prints_reference_reason(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pipeline = self._pipeline(Path(tmp))
            row = {
                "video_id": "product-1",
                "decision": "rejected",
                "reason": "product_reference_mismatch",
                "likes": 2_000,
                "views": 100_000,
                "like_view_ratio": "0.020000",
                "reference_product_match_reason": "different package",
            }

            output = self._screen_output(pipeline, row)

            self.assertIn("different package", output)

    def test_final_accepted_and_manual_review_print_final_reason(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pipeline = self._pipeline(Path(tmp))
            accepted = {
                "video_id": "accepted-1",
                "decision": "accepted",
                "reason": "all_gates_passed",
                "likes": 2_000,
                "views": 100_000,
                "like_view_ratio": "0.020000",
                "product_match": "pass",
                "ai_origin": "likely_real",
                "cutout_suitability": "pass",
            }
            manual_review = {
                "video_id": "review-1",
                "decision": "manual_review",
                "reason": "semantic_uncertain",
                "likes": 2_000,
                "views": 100_000,
                "like_view_ratio": "0.020000",
                "product_match": "uncertain",
                "ai_origin": "likely_real",
                "cutout_suitability": "pass",
            }

            accepted_output = self._screen_output(pipeline, accepted)
            review_output = self._screen_output(pipeline, manual_review)

            self.assertIn("all_gates_passed", accepted_output)
            self.assertIn("semantic_uncertain", review_output)
            self.assertIn("uncertain", review_output)

    def test_resume_skip_print_marks_record_as_resumed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pipeline = self._pipeline(Path(tmp))
            row = {
                "video_id": "resume-1",
                "decision": "rejected",
                "reason": "metric_threshold",
                "likes": 900,
                "views": 99_999,
                "like_view_ratio": "0.009000",
            }

            output = self._screen_output(pipeline, row, resumed=True)

            self.assertIn("resumed=true", output)


if __name__ == "__main__":
    unittest.main()
