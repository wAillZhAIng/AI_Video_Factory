from __future__ import annotations

import logging
import os
import tempfile
import time
import unittest
from pathlib import Path

from src.cleanup import cleanup_run_artifacts


class CleanupArtifactsTest(unittest.TestCase):
    def _config(self, root: Path, **overrides) -> dict[str, object]:
        config: dict[str, object] = {
            "cleanup_enabled": True,
            "cleanup_rejected_artifacts": True,
            "cleanup_partial_files": True,
            "cleanup_tencent_docs_export": True,
            "debug_retention_days": 7,
            "downloads_dir": root / "downloads",
            "data_dir": root / "data",
            "tencent_docs_cache_path": root / "data" / "tencent_docs_keywords.xlsx",
        }
        config.update(overrides)
        return config

    @staticmethod
    def _write(path: Path, payload: bytes = b"content") -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(payload)
        return path

    def test_removes_rejected_artifacts_and_preserves_terminal_review_assets(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            downloads = root / "downloads"
            data = root / "data"
            rejected_video = self._write(downloads / "rejected.mp4")
            rejected_json = self._write(downloads / "rejected.json")
            rejected_analysis = self._write(downloads / "rejected.analysis.json")
            rejected_sheet = self._write(data / "samples" / "rejected" / "contact_sheet.jpg")
            rejected_frame = self._write(rejected_sheet.parent / "frame-001.jpg")
            rejected_preview = self._write(data / "product_previews" / "rejected" / "preview-01.jpg")
            accepted_video = self._write(downloads / "accepted.mp4")
            accepted_sheet = self._write(data / "samples" / "accepted" / "contact_sheet.jpg")
            accepted_preview = self._write(data / "product_previews" / "accepted" / "preview-01.jpg")
            review_video = self._write(downloads / "review.mp4")
            review_sheet = self._write(data / "samples" / "review" / "contact_sheet.jpg")
            review_preview = self._write(data / "product_previews" / "review" / "preview-01.jpg")

            rows = [
                {
                    "decision": "rejected",
                    "download_path": str(rejected_video),
                    "contact_sheet": str(rejected_sheet),
                    "preview_frames": str(rejected_preview),
                },
                {
                    "decision": "accepted",
                    "download_path": str(accepted_video),
                    "contact_sheet": str(accepted_sheet),
                    "preview_frames": str(accepted_preview),
                },
                {
                    "decision": "manual_review",
                    "download_path": str(review_video),
                    "contact_sheet": str(review_sheet),
                    "preview_frames": str(review_preview),
                },
            ]

            changed = cleanup_run_artifacts(rows, self._config(root), (), logging.getLogger("test_cleanup"))

            self.assertTrue(changed)
            self.assertFalse(rejected_video.exists())
            self.assertFalse(rejected_json.exists())
            self.assertFalse(rejected_analysis.exists())
            self.assertFalse(rejected_sheet.exists())
            self.assertFalse(rejected_frame.exists())
            self.assertFalse(rejected_preview.exists())
            self.assertEqual(rows[0]["download_path"], "")
            self.assertEqual(rows[0]["contact_sheet"], "")
            self.assertEqual(rows[0]["preview_frames"], "")
            self.assertTrue(accepted_video.exists())
            self.assertTrue(accepted_sheet.exists())
            self.assertTrue(accepted_preview.exists())
            self.assertTrue(review_video.exists())
            self.assertTrue(review_sheet.exists())
            self.assertTrue(review_preview.exists())

    def test_optional_caches_are_removed_only_when_enabled_and_reference_images_are_protected(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            data = root / "data"
            export = self._write(data / "tencent_docs_keywords.xlsx")
            browser_export = self._write(data / "产品链接.xlsx")
            reference = self._write(data / "product_references" / "reference.png")
            partial_download = self._write(root / "downloads" / "download.part")
            partial_data = self._write(data / "samples" / "frame.crdownload")
            old_debug = self._write(data / "debug" / "old.json")
            recent_debug = self._write(data / "debug" / "recent.json")
            old_time = time.time() - 8 * 24 * 60 * 60
            os.utime(old_debug, (old_time, old_time))

            cleanup_run_artifacts([], self._config(root), (reference,), logging.getLogger("test_cleanup"))

            self.assertFalse(export.exists())
            self.assertFalse(browser_export.exists())
            self.assertFalse(partial_download.exists())
            self.assertFalse(partial_data.exists())
            self.assertFalse(old_debug.exists())
            self.assertTrue(recent_debug.exists())
            self.assertTrue(reference.exists())

    def test_disabled_or_unsafe_cleanup_does_not_delete_files(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            outside = self._write(root / "outside.mp4")
            rejected = self._write(root / "downloads" / "rejected.mp4")
            rows = [{"decision": "rejected", "download_path": str(rejected), "contact_sheet": str(outside), "preview_frames": ""}]

            changed = cleanup_run_artifacts(rows, self._config(root, cleanup_enabled=False), (), logging.getLogger("test_cleanup"))

            self.assertFalse(changed)
            self.assertTrue(rejected.exists())
            self.assertTrue(outside.exists())
            self.assertEqual(rows[0]["download_path"], str(rejected))

            changed = cleanup_run_artifacts(rows, self._config(root), (), logging.getLogger("test_cleanup"))

            self.assertTrue(changed)
            self.assertFalse(rejected.exists())
            self.assertTrue(outside.exists())
            self.assertEqual(rows[0]["contact_sheet"], str(outside))

    def test_rejected_artifact_cleanup_can_be_disabled_independently(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            rejected = self._write(root / "downloads" / "rejected.mp4")
            rows = [{"decision": "rejected", "download_path": str(rejected), "contact_sheet": "", "preview_frames": ""}]

            changed = cleanup_run_artifacts(rows, self._config(root, cleanup_rejected_artifacts=False), (), logging.getLogger("test_cleanup"))

            self.assertFalse(changed)
            self.assertTrue(rejected.exists())
            self.assertEqual(rows[0]["download_path"], str(rejected))

    def test_rejected_classified_archive_is_retained_for_video_auto(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            archive = self._write(root / "downloads" / "美国" / "123__context.mp4")
            source = self._write(root / "downloads" / "vidbee-master.mp4")
            rows = [{
                "decision": "rejected",
                "archive_status": "classified",
                "download_path": str(archive),
                "original_source_video": str(source),
                "contact_sheet": "",
                "preview_frames": "",
            }]

            changed = cleanup_run_artifacts(rows, self._config(root), (), logging.getLogger("test_cleanup"))

            self.assertFalse(changed)
            self.assertTrue(archive.exists())
            self.assertEqual(rows[0]["download_path"], str(archive))


if __name__ == "__main__":
    unittest.main()
