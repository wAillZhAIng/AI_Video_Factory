"""Jianying-only HTTP/service contracts without launching desktop automation."""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock, patch

SERVER_ROOT = Path(__file__).resolve().parents[1] / "server"
sys.path.insert(0, str(SERVER_ROOT))
import main


class JianyingRpaServerContractTests(unittest.TestCase):
    def test_engine_contract_is_jianying_only_and_automatic_after_alpha_gate(self):
        module = ModuleType("jianying_ui_matting")
        module.run_jianying_fine_ui = lambda *_args, **_kwargs: None
        module.PRODUCTION_CAPABILITIES = {
            "export_profile": {"verified": True, "ultra_clear": True,
                               "resolution": "1080P", "frame_rate": "60fps"},
            "alpha": {"verified": True, "source": "jianying_pixel_mask"},
        }
        with patch.object(main.sys, "platform", "darwin"), \
             patch.object(main.shutil, "which", return_value="/usr/bin/osascript"), \
             patch.dict(sys.modules, {"jianying_ui_matting": module}):
            status = main.cutout_engine_status()

        self.assertEqual(status["id"], "jianying-ui-rpa")
        self.assertTrue(status["execution_ready"])
        self.assertFalse(status["production_safe"])
        self.assertFalse(status["review_required"])
        self.assertTrue(status["automatic_handoff_after_alpha_quality_gate"])
        self.assertFalse(status["fallback_allowed"])
        self.assertEqual(status["automatic_matting_mode"], "jianying-fine")

    def test_other_matting_modes_are_rejected_before_any_worker_is_selected(self):
        self.assertEqual(main.validate_matting_options(None)["mode"], "jianying-fine")
        for mode in ("retired-engine-a", "retired-engine-b", "retired-engine-c"):
            with self.subTest(mode=mode), self.assertRaises(main.RequestError):
                main.validate_matting_options({"mode": mode})

    def test_health_calls_the_desktop_path_explicitly_not_the_retired_local_model(self):
        with patch.object(main, "cutout_engine_status", return_value={"execution_ready": True}):
            payload = main.health_payload()
        self.assertFalse(payload["capabilities"]["local_ai"])
        self.assertTrue(payload["capabilities"]["jianying_fine"])

    def test_canonical_queue_never_starts_a_legacy_repair_worker(self):
        with patch.object(main, "MattingQueue") as queue_type:
            main.create_matting_queue()
        self.assertEqual(set(queue_type.call_args.kwargs), {"run_export"})
        self.assertIs(queue_type.call_args.kwargs["run_export"], main.export_reviewed_person)

    def test_managed_launcher_flag_is_accepted_without_enabling_an_alternate_mode(self):
        args = main.parse_args(["--port", "8865", "--cutout-only", "--parent-pipe"])
        self.assertEqual(args.port, 8865)
        self.assertTrue(args.cutout_only)
        self.assertTrue(args.parent_pipe)

    def test_factory_submission_receipt_is_idempotent_and_source_bound(self):
        media_id, handoff_id = "a" * 32, "b" * 64
        source_sha, entry_sha = "c" * 64, "d" * 64
        entry = {
            "handoff_id": handoff_id,
            "source_sha256": source_sha,
            "source_entry_sha256": entry_sha,
        }
        queue_entry = {"id": "e" * 32, "job_id": "f" * 32}
        queue = Mock(enqueue=Mock(return_value=(queue_entry, False)))
        with tempfile.TemporaryDirectory() as directory:
            media_root = Path(directory)
            (media_root / media_id).write_bytes(b"verified-original")
            item = {
                "id": media_id, "type": "video", "handoff_id": handoff_id,
                "sha256": source_sha, "source_sha256": source_sha,
            }
            with patch.object(main, "MEDIA", media_root), \
                 patch.object(main, "media", {media_id: item}), \
                 patch.object(main, "handoff_active_media", {media_id}), \
                 patch.object(main, "handoff_store", SimpleNamespace(entry_for=lambda value: entry if value == handoff_id else None)), \
                 patch.object(main, "matting_queue", queue), \
                 patch.object(main, "sync_handoff_media"), \
                 patch.object(main, "cutout_engine_status", return_value={"execution_ready": True}):
                receipt = main._submit_automatic_matting({
                    "id": media_id, "handoff_id": handoff_id, "automated_handoff": True,
                })

        self.assertEqual(receipt, {
            "id": "e" * 32, "queue_entry_id": "e" * 32, "job_id": "f" * 32,
            "handoff_id": handoff_id, "automated_handoff": True, "created": False,
        })
        queue.enqueue.assert_called_once_with(
            media_id, {"mode": "jianying-fine"}, handoff_id=handoff_id,
            source_sha256=source_sha, source_entry_sha256=entry_sha,
        )

    def test_complete_pixel_mask_statistics_drive_the_automatic_alpha_gate(self):
        source_sha = "a" * 64
        timing = {
            "alpha_source": "jianying_pixel_mask",
            "timeline_source_sha256": source_sha,
            "pixel_mask_evidence": {
                "mask_frames": 12,
                "mask_sha256": "b" * 64,
                "source_sha256": source_sha,
                "mask_width": 256,
                "mask_height": 448,
                "mask_fps": 30,
                "mean_foreground_coverage": 0.41,
                "transparent_frames": 0,
                "opaque_frames": 0,
            },
        }
        timing["quality_report"] = main._pixel_mask_quality_report(timing)
        gate = main.alpha_quality_gate(timing)
        self.assertEqual(gate["status"], "passed")
        self.assertTrue(gate["passed"])
        self.assertEqual(gate["frames"], 12)


if __name__ == "__main__":
    unittest.main()
