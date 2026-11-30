from __future__ import annotations

import hashlib
import json
import logging
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from src.cleanup import cleanup_run_artifacts
from src.country_archive import archive_download, bind_context, country_folder, match_context, reconcile_archives, write_archive_manifest, write_videofusion_inbox_manifest
from src.excel_input import KeywordSpec
from src.pipeline import Pipeline
from src.tiktok_search import SearchHit
from src.vidbee_handoff import VidBeeTask, VidBeeTaskLookup


def _spec(country="美国", keyword="Product", images=(), context_id="abc123"):
    hashes = sorted({hashlib.sha256(path.read_bytes()).hexdigest() for path in images})
    fingerprint = hashlib.sha256("\n".join(hashes).encode()).hexdigest()[:16] if hashes else ""
    return KeywordSpec(keyword, tuple(images), fingerprint, country=country, source_row=2, source_document="https://docs.qq.com/sheet/test", context_id=context_id)


class CountryArchiveTest(unittest.TestCase):
    def test_hardlink_idempotency_manifest_and_original_preserved(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            downloads = root / "downloads"
            downloads.mkdir()
            source = downloads / "VidBee original.mp4"
            source.write_bytes(b"original media")
            row = {"video_id": "123", "keyword": "Product", "download_path": str(source), "decision": "manual_review", "ai_origin": "uncertain"}
            orphans = reconcile_archives([row], [_spec()], downloads)
            archived = downloads / "美国" / "123__abc123.mp4"
            self.assertEqual(row["download_path"], str(archived))
            self.assertEqual(row["original_source_video"], str(source))
            self.assertTrue(os.path.samefile(source, archived))
            self.assertEqual(orphans, [])
            self.assertEqual(row["decision"], "manual_review")
            write_archive_manifest([row], orphans, downloads, root)
            before = (root / "archive_manifest.json").read_bytes()
            orphans = reconcile_archives([row], [_spec()], downloads)
            write_archive_manifest([row], orphans, downloads, root)
            self.assertEqual(before, (root / "archive_manifest.json").read_bytes())
            self.assertEqual(len(list(downloads.rglob("*.mp4"))), 2)
            entry = json.loads(before)["entries"][0]
            self.assertEqual(entry["country"], "美国")
            self.assertEqual(entry["source_video"], str(archived))
            self.assertEqual(entry["source_row"], 2)

    def test_existing_archive_survives_when_legacy_vidbee_master_is_gone(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            downloads = root / "downloads"
            downloads.mkdir()
            archived = downloads / "美国" / "123__abc123.mp4"
            archived.parent.mkdir()
            archived.write_bytes(b"archived media")
            row = {
                "video_id": "123", "keyword": "Product", "country": "美国", "context_id": "abc123",
                "original_source_video": str(downloads / "gone VidBee master.mp4"),
                "download_path": str(archived), "archive_status": "classified", "decision": "manual_review",
            }

            archive_download(row, downloads)

            self.assertEqual(row["archive_status"], "classified")
            self.assertEqual(row["download_path"], str(archived))
            self.assertEqual(row["original_source_video"], str(archived))
            self.assertTrue(archived.is_file())

    def test_same_keyword_country_contexts_remain_separate(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pipeline = Pipeline(root)
            hit = SearchHit("https://www.tiktok.com/@x/video/123", "123")
            us = pipeline._base_row(_spec(), hit)
            br = pipeline._base_row(_spec("巴西", context_id="def456"), hit)
            self.assertNotEqual(us["checkpoint_key"], br["checkpoint_key"])
            self.assertEqual(match_context({"keyword": "Product"}, [_spec(), _spec("巴西", context_id="def456")])[1], "ambiguous_keyword")

    def test_legacy_reference_match_uses_content_not_filename(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            old = root / "old-row-2.png"
            new = root / "new-hash.png"
            old.write_bytes(b"same image")
            new.write_bytes(b"same image")
            spec = _spec(images=[new])
            row = {"keyword": "Product", "reference_images": str(old), "reference_image_fingerprint": "old-path-hash"}
            self.assertEqual(match_context(row, [spec]), (spec, "unique_keyword_and_reference"))
            old.unlink()
            self.assertEqual(match_context(row, [spec]), (spec, "legacy_reference_unverified"))
            self.assertEqual(match_context({"keyword": "Product"}, [spec]), (spec, "legacy_reference_unverified"))

    def test_missing_legacy_images_archive_by_unique_keyword_without_claiming_screened(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            downloads = root / "downloads"
            downloads.mkdir()
            current = root / "current.png"
            current.write_bytes(b"new reference")
            source = downloads / "VidBee original.mp4"
            source.write_bytes(b"media")
            row = {"video_id": "123", "keyword": "Product", "reference_images": str(root / "missing-old.png"), "reference_image_fingerprint": "old-fingerprint", "download_path": str(source), "decision": "manual_review", "reason": "semantic_uncertain"}
            spec = _spec("巴西", images=[current])
            reconcile_archives([row], [spec], downloads)
            self.assertEqual(row["country"], "巴西")
            self.assertEqual(row["archive_status"], "classified")
            self.assertTrue(row["requires_rescreening"])
            self.assertEqual(row["screening_reference_fingerprint"], "old-fingerprint")
            self.assertEqual(row["decision"], "manual_review")
            self.assertEqual(row["reference_images"], str(current))
            self.assertTrue(os.path.samefile(source, Path(row["download_path"])))
            self.assertEqual(match_context({"keyword": "Product", "reference_images": str(root / "missing-old.png")}, [spec, _spec("美国", context_id="def456")])[1], "ambiguous_keyword")

    def test_orphan_is_not_guessed_and_can_be_classified_later(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            downloads = root / "downloads"
            downloads.mkdir()
            source = downloads / "Product USA by seller.mp4"
            source.write_bytes(b"media")
            orphans = reconcile_archives([], [_spec()], downloads)
            self.assertEqual(len(orphans), 1)
            self.assertEqual(orphans[0]["archive_status"], "unclassified")
            self.assertIn("未分类", orphans[0]["download_path"])
            write_archive_manifest([], orphans, downloads, root)
            row = {"video_id": "123", "keyword": "Product", "download_path": str(source), "decision": "manual_review"}
            self.assertEqual(reconcile_archives([row], [_spec()], downloads), [])
            self.assertEqual(row["archive_status"], "classified")
            self.assertEqual(list((downloads / "未分类").glob("*.mp4")), [])
            self.assertTrue(source.is_file())

    def test_added_reference_allows_country_archive_but_requires_rescreening(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            downloads = root / "downloads"
            downloads.mkdir()
            old = root / "old.png"
            extra = root / "extra.png"
            old.write_bytes(b"same product old photo")
            extra.write_bytes(b"same product new photo")
            spec = _spec(images=[old, extra])
            row = {"keyword": "Product", "video_id": "123", "reference_images": str(old), "decision": "accepted", "screening_config_fingerprint": "previous"}
            reconcile_archives([row], [spec], downloads)
            self.assertEqual(row["country"], "美国")
            self.assertEqual(row["decision"], "accepted")
            self.assertTrue(row["requires_rescreening"])
            self.assertEqual(row["screening_config_fingerprint"], "")
            self.assertNotEqual(row["screening_reference_fingerprint"], row["reference_image_fingerprint"])
            self.assertEqual(row["reference_images"], f"{old}|{extra}")

    def test_country_sanitization_and_path_containment(self):
        self.assertEqual(country_folder("美国"), "美国")
        self.assertNotEqual(country_folder("../美国"), country_folder("美国"))
        self.assertNotIn("/", country_folder("../美国"))
        self.assertNotEqual(country_folder("US"), country_folder("us"))
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "outside.mp4"
            source.write_bytes(b"media")
            downloads = root / "downloads"
            downloads.mkdir()
            row = {"download_path": str(source)}
            archive_download(row, downloads)
            self.assertEqual(row["archive_reason"], "source_outside_downloads")
            self.assertEqual(list(downloads.iterdir()), [])
            self.assertTrue(source.is_file())

    def test_reference_edit_rebinds_only_same_document_country_keyword_and_requires_rescreen(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            downloads = root / "downloads"
            downloads.mkdir()
            old, new = root / "old.png", root / "new.png"
            old.write_bytes(b"old product reference")
            new.write_bytes(b"corrected product reference")
            source = downloads / "original.mp4"
            source.write_bytes(b"keep this video")
            previous = _spec(images=[old], context_id="old-context")
            current = _spec(images=[new], context_id="new-context")
            row = {"video_id": "123", "keyword": "Product", "download_path": str(source),
                   "decision": "accepted", "screening_config_fingerprint": "old-config"}
            bind_context(row, previous)
            self.assertEqual(match_context(row, [current]), (current, "updated_document_references"))
            reconcile_archives([row], [current], downloads)
            self.assertEqual(row["context_id"], "new-context")
            self.assertTrue(row["requires_rescreening"])
            self.assertEqual(row["screening_reference_fingerprint"], previous.reference_fingerprint)
            self.assertEqual(row["screening_config_fingerprint"], "")
            self.assertEqual(row["reference_images"], str(new))
            self.assertTrue(os.path.samefile(source, row["download_path"]))

    def test_reference_edit_never_guesses_country_document_or_ambiguous_keyword(self):
        row = {"keyword": "Product", "country": "美国", "context_id": "old-context",
               "source_document": "https://docs.qq.com/sheet/test"}
        other_document = KeywordSpec("Product", (), "", country="美国", source_document="https://docs.qq.com/sheet/another", context_id="new-context")
        for specs in ([_spec("巴西")], [other_document], [_spec(context_id="a"), _spec(context_id="b")], []):
            self.assertEqual(match_context(row, specs), (None, "context_not_in_document"))

    def test_matching_context_never_masks_stale_screening_fingerprint(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            current = root / "new.png"
            current.write_bytes(b"current product image")
            spec = _spec(images=[current])
            row = {"video_id": "123", "keyword": "Product", "decision": "accepted", "requires_rescreening": False}
            bind_context(row, spec)
            row.update(screening_reference_fingerprint="old-screened-reference", screening_config_fingerprint="previous-config")
            reconcile_archives([row], [spec], root)
            self.assertTrue(row["requires_rescreening"])
            self.assertEqual(row["screening_config_fingerprint"], "")
            self.assertEqual(row["screening_reference_fingerprint"], "old-screened-reference")
            reconcile_archives([row], [spec], root)
            self.assertEqual(row["screening_reference_fingerprint"], "old-screened-reference")

    def test_matching_context_with_reference_error_is_not_classified(self):
        spec = KeywordSpec("Product", (), "", image_error="missing embedded image", context_id="abc123")
        self.assertEqual(match_context({"context_id": "abc123"}, [spec]), (None, "reference_image_error"))

    def test_vidbee_active_partial_and_archived_master_are_not_deleted(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pipeline = Pipeline(root)
            pipeline.config["download_strategy"] = "vidbee_handoff"
            source = pipeline.config["downloads_dir"] / "master.mp4"
            source.write_bytes(b"original media")
            partial = pipeline.config["downloads_dir"] / "active.mp4.part"
            partial.write_bytes(b"downloading")
            row = {"video_id": "123", "keyword": "Product", "download_path": str(source), "decision": "rejected"}
            reconcile_archives([row], [_spec()], pipeline.config["downloads_dir"])
            cleanup_run_artifacts([row], pipeline.config, (), logging.getLogger("archive-test"))
            self.assertTrue(source.is_file())
            self.assertTrue(Path(row["download_path"]).is_file())
            self.assertEqual(row["archive_status"], "classified")
            self.assertTrue(partial.is_file())

    def test_vidbee_path_recovery_does_not_queue_or_analyze(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pipeline = Pipeline(root)
            source = pipeline.config["downloads_dir"] / "VidBee downloaded.mp4"
            source.write_bytes(b"media")
            row = {"video_id": "123", "vidbee_task_id": "task-id", "decision": "manual_review", "reason": "vidbee_download_pending"}
            pipeline.rows = [row]
            task = VidBeeTask("task-id", "completed", str(source))
            with patch.object(pipeline.vidbee, "lookup_task", return_value=VidBeeTaskLookup(True, "ok", task)), patch.object(pipeline.vidbee, "queue_download") as queue, patch("src.pipeline.analyze_contact_sheet") as analyze, patch("src.pipeline.probe_video_quality", return_value={"width": 1080, "height": 1920, "video_bitrate": 1000}):
                pipeline._refresh_vidbee_paths()
            self.assertEqual(row["download_path"], str(source))
            self.assertEqual(row["decision"], "manual_review")
            self.assertEqual(row["vidbee_task_status"], "completed")
            queue.assert_not_called()
            analyze.assert_not_called()

    def test_archive_only_never_searches_or_changes_screening_decision(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            pipeline = Pipeline(root)
            source = pipeline.config["downloads_dir"] / "original.mp4"
            source.write_bytes(b"media")
            row = {"video_id": "123", "checkpoint_key": "product:123", "keyword": "Product", "decision": "manual_review", "reason": "semantic_uncertain", "download_path": str(source)}
            with patch.object(pipeline, "_load_checkpoint", return_value={row["checkpoint_key"]: row}), patch("src.pipeline.BrowserClient") as browser, patch.object(pipeline, "_read_keyword_specs", return_value=[_spec()]), patch("src.pipeline.search_keyword") as search, patch("src.pipeline.analyze_contact_sheet") as analyze:
                self.assertEqual(pipeline.run(archive_only=True), 0)
            search.assert_not_called()
            analyze.assert_not_called()
            browser.return_value.connect.return_value.ensure_tiktok_search_login.assert_not_called()
            manifest = json.loads((root / "output" / "archive_manifest.json").read_text())
            self.assertEqual(manifest["entries"][0]["country"], "美国")
            self.assertEqual(manifest["entries"][0]["decision"], "manual_review")

    def test_videofusion_inbox_requires_verified_source_and_accepts_project_product_images(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            downloads = root / "downloads"
            products = root / "products"
            output = root / "output"
            downloads.mkdir()
            products.mkdir()
            output.mkdir()
            reference = products / "product.jpg"
            reference.write_bytes(b"product image")

            def row(name, **changes):
                source = downloads / name
                source.write_bytes(name.encode())
                return {
                    "decision": "accepted", "archive_status": "classified",
                    "download_path": str(source), "download_source_type": "creator_original",
                    "download_authorization_reference": "permission-123",
                    "download_watermark_attestation": "creator_original_clean",
                    "download_source_sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
                    "reference_images": str(reference), "country": "墨西哥", "keyword": "Producto",
                    "context_id": "ctx-1", "video_id": name, "url": "https://www.tiktok.com/@creator/video/1",
                } | changes

            valid = row("valid.mp4")
            pending = row("pending.mp4", decision="manual_review")
            unauthorized = row("unauthorized.mp4", download_authorization_reference="")
            unverified = row("unverified.mp4", download_watermark_attestation="unverified")
            mismatched = row("mismatched.mp4", download_source_sha256="0" * 64)

            write_videofusion_inbox_manifest([valid, pending, unauthorized, unverified, mismatched], downloads, output)

            manifest = json.loads((output / "videofusion_inbox.json").read_text(encoding="utf-8"))
            self.assertEqual(manifest["schema"], "tiktok-auto.videofusion-inbox.v1")
            self.assertEqual(len(manifest["entries"]), 1)
            self.assertEqual(manifest["entries"][0]["source_video"], str((downloads / "valid.mp4").resolve()))
            self.assertEqual(manifest["entries"][0]["reference_images"][0]["path"], str(reference.resolve()))


if __name__ == "__main__":
    unittest.main()
