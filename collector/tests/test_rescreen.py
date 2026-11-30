from __future__ import annotations

import csv
import hashlib
import json
import os
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import Mock, patch

import run as entrypoint
from src.country_archive import _reference_fingerprint, manifest_entry
from src.excel_input import KeywordSpec
from src.pipeline import FIELDS, Pipeline
from src.tiktok_search import SearchHit


class RescreenDownloadedTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name).resolve()
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(patch.object(Pipeline, "_logger", return_value=Mock()))
        self.stack.enter_context(patch.dict(os.environ, {"RESCREEN_TEST_KEY": "unit-only-not-a-real-key"}))
        (self.root / "config.yaml").write_text("", encoding="utf-8")
        self.pipeline = Pipeline(self.root, self.root / "config.yaml")
        self.pipeline.config.update(
            download_strategy="vidbee_handoff", semantic_api_enabled=True,
            semantic_api_base_url="https://vision.invalid/v1", semantic_api_model="test-model",
            semantic_api_key_env="RESCREEN_TEST_KEY", semantic_min_confidence=0.85,
        )
        self.contact = self.root / "data" / "contact.jpg"
        self.contact.write_bytes(b"unit-contact-sheet")
        self.reference = self.root / "data" / "product.png"
        self.reference.write_bytes(b"unit-product-reference")
        self.reference_fingerprint = _reference_fingerprint(str(self.reference))
        self.quality = {"width": 1080, "height": 1920, "video_bitrate": 3_000_000}
        self.browser = self.stack.enter_context(patch("src.pipeline.BrowserClient"))
        self.search = self.stack.enter_context(patch("src.pipeline.search_keyword"))
        self.download = self.stack.enter_context(patch("src.pipeline.download_video"))
        self.queue = self.stack.enter_context(patch.object(self.pipeline.vidbee, "queue_download"))
        self.lookup = self.stack.enter_context(patch.object(self.pipeline.vidbee, "lookup_task"))
        self.cleanup = self.stack.enter_context(patch("src.pipeline.cleanup_run_artifacts"))
        self.probe = self.stack.enter_context(patch("src.pipeline.probe_video_quality", return_value=self.quality))
        self.sheet = self.stack.enter_context(patch("src.pipeline.make_contact_sheet", return_value=(self.contact, [])))
        self.analyze = self.stack.enter_context(patch("src.pipeline.analyze_contact_sheet", return_value=self.analysis()))
        self.first = self.row("123")
        self.write_rows([self.first])

    def analysis(self, product="pass", origin="likely_real", cutout="pass", status="completed"):
        values = {"product_match": product, "ai_origin": origin, "cutout_suitability": cutout}
        result = {**values, "analysis_method": "semantic_vision_api", "analysis_status": status,
                  "analysis_note": "本地测试结果", "analysis_identity": "unit-analysis-identity",
                  "analysis_report": str(self.root / "data" / "semantic" / "result.json"),
                  "contact_sheet": str(self.root / "data" / "contact.jpg")}
        for name in values:
            result[f"{name}_reason"] = "测试对比证据"
            result[f"{name}_confidence"] = 0.97
        return result

    def row(self, video_id, *, country="巴西", keyword="Product", context_id=""):
        document = "https://docs.qq.com/sheet/unit-test?tab=products"
        context = [document, country, keyword.casefold(), self.reference_fingerprint, ""]
        context_id = context_id or hashlib.sha256(json.dumps(context, ensure_ascii=False).encode()).hexdigest()[:24]
        folder = self.pipeline.config["downloads_dir"] / country
        folder.mkdir(parents=True, exist_ok=True)
        source = folder / f"{video_id}__{context_id}.mp4"
        source.write_bytes(b"source-media" * 256)
        row = {field: "" for field in FIELDS}
        row.update(country=country, keyword=keyword, context_id=context_id, source_document=document,
                   source_row="2", video_id=video_id, url=f"https://www.tiktok.com/@creator/video/{video_id}",
                   checkpoint_key=f"{context_id}:{video_id}", product_image=str(self.reference),
                   reference_images=str(self.reference), reference_image_fingerprint=self.reference_fingerprint,
                   screening_reference_fingerprint="old-reference", screening_config_fingerprint="",
                   requires_rescreening="True", likes="1200", views="100000", like_view_ratio="0.012000",
                   metric_source="verified-test-metrics", download_path=str(source), original_source_video=str(source),
                   download_width="1080", download_height="1920", download_video_bitrate="3000000",
                   download_source_type="vidbee_automation", download_watermark_attestation="verified_watermark_free",
                   vidbee_task_id=f"existing-task-{video_id}", archive_status="classified", archive_reason="document_context",
                   product_match="pass", ai_origin="uncertain", cutout_suitability="uncertain",
                   decision="manual_review", reason="semantic_uncertain", processed_at="old-time")
        return row

    def write_rows(self, rows, orphans=()):
        self.pipeline.rows = rows
        self.pipeline._write_outputs()
        path = self.pipeline.config["output_dir"] / "archive_manifest.json"
        path.write_text(json.dumps({"schema_version": 1, "downloads_dir": str(self.pipeline.config["downloads_dir"]),
                                   "entries": [manifest_entry(row) for row in rows] + list(orphans)}, ensure_ascii=False))

    def rows(self, filename="candidates.csv"):
        with (self.pipeline.config["output_dir"] / filename).open(newline="", encoding="utf-8") as handle:
            return list(csv.DictReader(handle))

    def manifest(self):
        return json.loads((self.pipeline.config["output_dir"] / "archive_manifest.json").read_text())["entries"]

    def assert_local_only(self):
        for mock in (self.browser, self.search, self.download, self.queue, self.lookup, self.cleanup):
            mock.assert_not_called()

    def is_pending(self, row):
        return str(row["requires_rescreening"]).casefold() in {"true", "yes", "1"}

    def test_default_rescreens_one_local_video_and_preserves_context(self):
        source = Path(self.first["download_path"])
        original_bytes = source.read_bytes()
        self.assertEqual(self.pipeline.rescreen_downloads(), 0)
        self.analyze.assert_called_once()
        row = self.rows()[0]
        self.assertEqual(row["decision"], "accepted")
        self.assertFalse(self.is_pending(row))
        self.assertEqual(row["screening_reference_fingerprint"], self.reference_fingerprint)
        for key in ("country", "keyword", "source_document", "source_row", "context_id", "reference_images", "video_id", "url"):
            self.assertEqual(row[key], self.first[key])
        self.assertEqual(source.read_bytes(), original_bytes)
        self.assertEqual(len(self.rows("accepted.csv")), 1)
        self.assertEqual(self.manifest()[0]["decision"], "accepted")
        self.assert_local_only()

    def test_default_limit_preserves_unselected_rows_and_orphan_manifest(self):
        second = self.row("456")
        orphan_path = self.pipeline.config["downloads_dir"] / "legacy-orphan.mp4"
        orphan_path.write_bytes(b"orphan-source")
        orphan = manifest_entry({"download_path": str(orphan_path), "decision": "manual_review",
                                 "reason": "legacy_video_requires_screening", "archive_status": "unclassified",
                                 "archive_reason": "keyword_not_in_document", "requires_rescreening": True})
        self.write_rows([self.first, second], [orphan])
        untouched = self.rows()[1]
        self.assertEqual(self.pipeline.rescreen_downloads(), 0)
        self.assertEqual(self.analyze.call_count, 1)
        self.assertEqual(self.rows()[1], untouched)
        saved_orphan = next(row for row in self.manifest() if row["source_video"] == str(orphan_path))
        self.assertEqual(saved_orphan, orphan)
        self.assertEqual(orphan_path.read_bytes(), b"orphan-source")
        self.assert_local_only()

    def test_explicit_video_id_does_not_process_other_rows(self):
        second = self.row("456")
        self.write_rows([self.first, second])
        untouched = self.rows()[0]
        self.assertEqual(self.pipeline.rescreen_downloads(video_id="456"), 0)
        self.assertEqual(self.rows()[0], untouched)
        self.assertEqual(self.rows()[1]["decision"], "accepted")
        self.analyze.assert_called_once()
        self.assert_local_only()

    def test_missing_or_ambiguous_video_id_blocks_without_model_or_mutation(self):
        alternate = self.row("123", context_id="another-context")
        self.write_rows([self.first, alternate])
        before = self.rows()
        self.assertEqual(self.pipeline.rescreen_downloads(video_id="missing"), 2)
        self.assertEqual(self.rows(), before)
        with self.assertRaisesRegex(ValueError, "multiple document contexts"):
            self.pipeline.rescreen_downloads(video_id="123")
        self.assertEqual(self.rows(), before)
        self.analyze.assert_not_called()
        self.assert_local_only()

    def test_context_id_resolves_same_video_multiple_product_contexts(self):
        alternate = self.row("123", context_id="another-context")
        self.write_rows([self.first, alternate])
        untouched = self.rows()[0]
        self.assertEqual(self.pipeline.rescreen_downloads(video_id="123", context_id="another-context"), 0)
        self.assertEqual(self.rows()[0], untouched)
        self.assertEqual(self.rows()[1]["context_id"], "another-context")
        self.assertEqual(self.rows()[1]["decision"], "accepted")
        self.assert_local_only()

    def test_limit_two_processes_only_two_saved_rows(self):
        rows = [self.first, self.row("456"), self.row("789")]
        self.write_rows(rows)
        untouched = self.rows()[2]
        self.assertEqual(self.pipeline.rescreen_downloads(limit=2), 0)
        self.assertEqual(self.analyze.call_count, 2)
        self.assertEqual(len(self.rows()), 3)
        self.assertEqual(self.rows()[2], untouched)
        self.assert_local_only()

    def test_invalid_limit_blocks_without_model(self):
        for limit in (0, -1):
            with self.subTest(limit=limit), self.assertRaisesRegex(ValueError, "limit must be"):
                self.pipeline.rescreen_downloads(limit=limit)
        self.analyze.assert_not_called()
        self.assert_local_only()

    def test_empty_checkpoint_returns_blocked_without_model(self):
        self.write_rows([])
        self.assertEqual(self.pipeline.rescreen_downloads(), 2)
        self.assertEqual(self.rows(), [])
        self.analyze.assert_not_called()
        self.assert_local_only()

    def test_metric_gate_uses_current_yaml_values_before_any_model(self):
        self.pipeline.config.update(min_views=200000, min_like_view_ratio=0.02)
        self.assertEqual(self.pipeline.rescreen_downloads(), 1)
        row = self.rows()[0]
        self.assertEqual(row["decision"], "rejected")
        self.assertEqual(row["reason"], "metric_threshold")
        self.analyze.assert_not_called()
        self.sheet.assert_not_called()
        self.assertTrue(Path(row["download_path"]).exists())
        self.assert_local_only()

    def test_stale_saved_ratio_cannot_bypass_recomputed_likes_over_views(self):
        self.first.update(likes="1199", like_view_ratio="0.999")
        self.write_rows([self.first])
        self.assertEqual(self.pipeline.rescreen_downloads(), 1)
        self.assertEqual(self.rows()[0]["reason"], "metric_threshold")
        self.analyze.assert_not_called()
        self.assert_local_only()

    def test_reference_changed_or_missing_is_not_silently_rebound(self):
        for state in ("changed", "missing"):
            with self.subTest(state=state):
                if state == "changed":
                    self.reference.write_bytes(b"different-reference")
                else:
                    self.reference.unlink()
                self.write_rows([self.first])
                self.assertIn(self.pipeline.rescreen_downloads(), (1, 2))
                row = self.rows()[0]
                self.assertNotEqual(row["decision"], "accepted")
                self.assertTrue(self.is_pending(row))
                self.assertEqual(row["reference_image_fingerprint"], self.reference_fingerprint)
        self.analyze.assert_not_called()
        self.assert_local_only()

    def test_missing_country_or_document_context_is_not_guessed(self):
        for field in ("country", "keyword", "source_document", "context_id"):
            with self.subTest(field=field):
                row = {**self.first, field: ""}
                self.write_rows([row])
                self.assertIn(self.pipeline.rescreen_downloads(video_id="123"), (1, 2))
                actual = self.rows()[0]
                self.assertEqual(actual[field], "")
                self.assertNotEqual(actual["decision"], "accepted")
        self.analyze.assert_not_called()
        self.assert_local_only()

    def test_outside_or_symlinked_source_never_reaches_model(self):
        outside = self.root / "outside.mp4"
        outside.write_bytes(b"outside-original" * 256)
        symlink = self.pipeline.config["downloads_dir"] / "outside-link.mp4"
        symlink.symlink_to(outside)
        for path in (outside, symlink):
            with self.subTest(path=path):
                self.write_rows([{**self.first, "download_path": str(path), "original_source_video": str(path)}])
                self.assertIn(self.pipeline.rescreen_downloads(video_id="123"), (1, 2))
                self.assertNotEqual(self.rows()[0]["decision"], "accepted")
        self.assertEqual(outside.read_bytes(), b"outside-original" * 256)
        self.analyze.assert_not_called()
        self.assert_local_only()

    def test_low_resolution_rejects_without_model_or_deleting_source(self):
        self.probe.return_value = {"width": 720, "height": 1280, "video_bitrate": 3_000_000}
        self.assertEqual(self.pipeline.rescreen_downloads(), 1)
        row = self.rows()[0]
        self.assertEqual(row["decision"], "rejected")
        self.assertEqual(row["reason"], "download_quality_below_minimum")
        self.assertTrue(Path(row["download_path"]).exists())
        self.analyze.assert_not_called()
        self.assert_local_only()

    def test_small_media_file_cannot_reach_model(self):
        Path(self.first["download_path"]).write_bytes(b"too-small")
        self.assertEqual(self.pipeline.rescreen_downloads(), 1)
        self.assertNotEqual(self.rows()[0]["decision"], "accepted")
        self.analyze.assert_not_called()
        self.assertTrue(Path(self.first["download_path"]).exists())
        self.assert_local_only()

    def test_new_product_fail_is_not_overridden_by_old_product_pass(self):
        self.analyze.return_value = self.analysis(product="fail")
        self.assertEqual(self.pipeline.rescreen_downloads(), 1)
        row = self.rows()[0]
        self.assertEqual(row["product_match"], "fail")
        self.assertEqual(row["decision"], "rejected")
        self.assertFalse(self.is_pending(row))
        self.assertTrue(Path(row["download_path"]).exists())
        self.assert_local_only()

    def test_ai_or_cutout_failure_rejects(self):
        for analysis in (self.analysis(origin="likely_ai"), self.analysis(cutout="fail")):
            with self.subTest(analysis=analysis):
                self.write_rows([self.first])
                self.analyze.return_value = analysis
                self.assertEqual(self.pipeline.rescreen_downloads(), 1)
                self.assertEqual(self.rows()[0]["decision"], "rejected")
        self.assert_local_only()

    def test_api_error_or_not_submitted_preserves_rescreen_flag(self):
        for status in ("not_submitted", "response_unknown", "invalid_response", "http_error"):
            with self.subTest(status=status):
                self.write_rows([self.first])
                self.analyze.return_value = self.analysis("uncertain", "uncertain", "uncertain", status)
                self.assertEqual(self.pipeline.rescreen_downloads(), 1)
                row = self.rows()[0]
                self.assertEqual(row["decision"], "manual_review")
                self.assertTrue(self.is_pending(row))
                self.assertTrue(Path(row["download_path"]).exists())
        self.assert_local_only()

    def test_unverified_vidbee_watermark_still_requires_manual_review(self):
        self.first["download_watermark_attestation"] = "unverified"
        self.write_rows([self.first])
        self.assertEqual(self.pipeline.rescreen_downloads(), 1)
        row = self.rows()[0]
        self.assertEqual(row["decision"], "manual_review")
        self.assertEqual(row["reason"], "watermark_unverified")
        self.assert_local_only()

    def test_retry_flag_is_scoped_to_selected_rescreen(self):
        self.pipeline.config["retry_semantic"] = False
        def analyze(*_args, **_kwargs):
            self.assertTrue(self.pipeline.config["retry_semantic"])
            return self.analysis()
        self.analyze.side_effect = analyze
        self.assertEqual(self.pipeline.rescreen_downloads(retry_semantic=True), 0)
        self.assertFalse(self.pipeline.config["retry_semantic"])
        self.assert_local_only()

    def test_retry_flag_is_restored_after_analysis_exception(self):
        self.pipeline.config["retry_semantic"] = False
        self.analyze.side_effect = RuntimeError("unit-analysis-failure")
        self.assertEqual(self.pipeline.rescreen_downloads(retry_semantic=True), 1)
        self.assertFalse(self.pipeline.config["retry_semantic"])
        self.assertEqual(self.rows()[0]["decision"], "manual_review")
        self.assertTrue(self.is_pending(self.rows()[0]))
        self.assertTrue(Path(self.first["download_path"]).exists())
        self.assert_local_only()

    def test_repeated_rescreen_uses_local_files_and_current_context(self):
        source = Path(self.first["download_path"])
        original = source.read_bytes()
        self.assertEqual(self.pipeline.rescreen_downloads(video_id="123"), 0)
        self.assertEqual(self.pipeline.rescreen_downloads(video_id="123"), 0)
        self.assertEqual(source.read_bytes(), original)
        self.assertEqual(len(self.rows()), 1)
        self.assertEqual(self.rows()[0]["context_id"], self.first["context_id"])
        self.assertEqual(len(self.rows("accepted.csv")), 1)
        self.assert_local_only()

    def test_process_hit_rescreens_same_reference_local_media_without_browser(self):
        previous = dict(self.first)
        previous["screening_config_fingerprint"] = self.pipeline._screening_config_fingerprint
        spec = KeywordSpec(previous["keyword"], (self.reference,), self.reference_fingerprint,
                           country=previous["country"], source_document=previous["source_document"],
                           context_id=previous["context_id"])
        hit = SearchHit(previous["url"], previous["video_id"])
        browser = Mock()
        row = self.pipeline.process_hit(browser, spec, hit, {previous["checkpoint_key"]: previous})
        self.analyze.assert_called_once()
        self.assertEqual(row["decision"], "accepted")
        self.assertFalse(self.is_pending(row))
        browser.open.assert_not_called()
        self.assert_local_only()

    def test_required_rescreen_with_missing_file_cannot_resume_skip(self):
        previous = dict(self.first)
        previous["screening_config_fingerprint"] = self.pipeline._screening_config_fingerprint
        Path(previous["download_path"]).unlink()
        self.pipeline.config["resume_on_config_change"] = False
        spec = KeywordSpec(previous["keyword"], (self.reference,), self.reference_fingerprint,
                           country=previous["country"], source_document=previous["source_document"],
                           context_id=previous["context_id"])
        hit = SearchHit(previous["url"], previous["video_id"])
        browser = Mock()
        with patch("src.pipeline.read_metrics", return_value=None):
            row = self.pipeline.process_hit(browser, spec, hit, {previous["checkpoint_key"]: previous})
        self.assertEqual(row["reason"], "source_file_missing_or_outside_downloads")
        self.assertEqual(row["decision"], "manual_review")
        self.assertTrue(self.is_pending(row))
        browser.open.assert_not_called()
        self.analyze.assert_not_called()
        self.assert_local_only()

    def test_interrupt_after_current_analysis_saves_it_and_preserves_remaining_rows(self):
        self.write_rows([self.first, self.row("456")])
        untouched = self.rows()[1]
        def interrupt(*_args, **_kwargs):
            self.pipeline._signal(None, None)
            return self.analysis()
        self.analyze.side_effect = interrupt
        self.pipeline.config["retry_semantic"] = False
        self.assertEqual(self.pipeline.rescreen_downloads(limit=2, retry_semantic=True), 130)
        self.analyze.assert_called_once()
        self.assertEqual(self.rows()[0]["decision"], "accepted")
        self.assertEqual(self.rows()[1], untouched)
        self.assertFalse(self.pipeline.config["retry_semantic"])
        self.assertTrue(Path(self.first["download_path"]).exists())
        self.assert_local_only()

    def test_cli_forwards_rescreen_arguments_without_starting_normal_pipeline(self):
        with patch("run.__file__", str(self.root / "run.py")), \
                patch("sys.argv", ["run.py", "--rescreen-downloaded", "--video-id", "123",
                                   "--context-id", "context", "--limit", "2", "--retry-semantic"]), \
                patch("run.Pipeline", return_value=self.pipeline), \
                patch.object(self.pipeline, "rescreen_downloads", return_value=0) as rescreen, \
                patch.object(self.pipeline, "run") as normal:
            self.assertEqual(entrypoint.main(), 0)
            rescreen.assert_called_once_with("123", "context", 2, True)
            normal.assert_not_called()
        self.assert_local_only()

    def test_cli_rejects_rescreen_options_without_action(self):
        with patch("sys.argv", ["run.py", "--video-id", "123"]), patch("run.Pipeline") as constructor:
            with self.assertRaises(SystemExit) as raised:
                entrypoint.main()
        self.assertEqual(raised.exception.code, 2)
        constructor.assert_not_called()
        self.assert_local_only()

    def test_cli_reports_ambiguous_context_as_blocked_exit_two(self):
        self.write_rows([self.first, self.row("123", context_id="another-context")])
        before = self.rows()
        with patch("run.__file__", str(self.root / "run.py")), \
                patch("sys.argv", ["run.py", "--rescreen-downloaded", "--video-id", "123"]), \
                patch("run.Pipeline", return_value=self.pipeline):
            self.assertEqual(entrypoint.main(), 2)
        self.assertEqual(self.rows(), before)
        self.analyze.assert_not_called()
        self.assert_local_only()


if __name__ == "__main__":
    unittest.main()
