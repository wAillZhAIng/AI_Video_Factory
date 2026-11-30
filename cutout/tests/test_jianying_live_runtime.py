"""Live entrypoint contract for the Jianying UI matting provider."""
from __future__ import annotations

import hashlib
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import ModuleType
from unittest.mock import patch

SERVER_ROOT = Path(__file__).resolve().parents[1] / "server"
sys.path.insert(0, str(SERVER_ROOT))
import main
from matting_queue import MattingQueue


class JianyingLiveRuntimeTests(unittest.TestCase):
    def test_queue_readiness_defers_app_and_export_checks_to_the_job(self):
        module = ModuleType("jianying_ui_matting")
        module.run_jianying_fine_ui = lambda *_a, **_k: None
        module.PRODUCTION_CAPABILITIES = {
            "export_profile": {"verified": False, "ultra_clear": False,
                               "resolution": None, "frame_rate": None},
            "alpha": {"verified": True, "source": "jianying_pixel_mask"},
        }
        with patch.object(main.sys, "platform", "darwin"), \
             patch.object(main.shutil, "which", return_value="/usr/bin/osascript"), \
             patch.object(main.subprocess, "run", side_effect=AssertionError("must not probe the app process")), \
             patch.dict(sys.modules, {"jianying_ui_matting": module}):
            contract = main._jianying_engine_contract()

        self.assertTrue(contract["ready"])
        self.assertTrue(contract["execution_ready"])
        self.assertIsNone(contract["app_accessible"])
        self.assertEqual(contract["app_accessibility_probe"], "deferred_to_job_execution")
        self.assertFalse(contract["export_profile_ready"])
        self.assertTrue(contract["alpha_source_ready"])
        self.assertEqual(contract["parity_status"], "unverified")
        self.assertFalse(contract["fallback_allowed"])

    def test_queue_readiness_still_requires_a_real_alpha_path(self):
        module = ModuleType("jianying_ui_matting")
        module.run_jianying_fine_ui = lambda *_a, **_k: None
        module.PRODUCTION_CAPABILITIES = {
            "alpha": {"verified": False, "source": None},
        }
        with patch.object(main.sys, "platform", "darwin"), \
             patch.object(main.shutil, "which", return_value="/usr/bin/osascript"), \
             patch.dict(sys.modules, {"jianying_ui_matting": module}):
            contract = main._jianying_engine_contract()

        self.assertFalse(contract["execution_ready"])
        self.assertFalse(contract["alpha_source_ready"])

    def test_verified_capabilities_enable_rpa_without_a_live_process_probe(self):
        module = ModuleType("jianying_ui_matting")
        module.run_jianying_fine_ui = lambda *_a, **_k: None
        module.PRODUCTION_CAPABILITIES = {
            "export_profile": {"verified": True, "ultra_clear": True,
                               "resolution": "1080P", "frame_rate": 60},
            "alpha": {"verified": True, "source": "jianying_pixel_mask"},
        }
        with patch.object(main.sys, "platform", "darwin"), \
             patch.object(main.shutil, "which", return_value="/usr/bin/osascript"), \
             patch.object(main.subprocess, "run", side_effect=AssertionError("must not probe the app process")), \
             patch.dict(sys.modules, {"jianying_ui_matting": module}):
            contract = main._jianying_engine_contract()

        self.assertTrue(contract["ready"])
        self.assertTrue(contract["execution_ready"])
        self.assertFalse(contract["production_safe"])
        self.assertFalse(contract["review_required"])
        self.assertTrue(contract["automatic_handoff_after_alpha_quality_gate"])

    def test_health_root_contract_uses_the_embedded_workbench_paths(self):
        roots = main.service_roots()
        workbench = Path(__file__).resolve().parents[2]
        self.assertEqual(roots["data_root"], str((workbench / ".runtime" / "cutout").resolve()))
        self.assertEqual(roots["approved_root"], str((workbench / ".runtime" / "approved").resolve()))
        self.assertEqual(roots["matting_mode"], "jianying-fine")

    def test_health_response_advertises_the_canonical_roots(self):
        with patch.object(main, "cutout_engine_status", return_value={"id": "jianying-ui-rpa"}):
            payload = main.health_payload()
        self.assertEqual(payload["data_root"], main.service_roots()["data_root"])
        self.assertEqual(payload["approved_root"], main.service_roots()["approved_root"])
        self.assertEqual(payload["matting_mode"], "jianying-fine")
        self.assertEqual(payload["engine"]["id"], "jianying-ui-rpa")

    def test_only_jianying_fine_options_are_accepted(self):
        self.assertEqual(main.validate_matting_options(None)["mode"], "jianying-fine")
        self.assertEqual(main.validate_matting_options({"mode": "jianying-fine"})["mode"], "jianying-fine")
        for unsupported in ({"mode": "retired-engine-a"}, {"mode": "retired-engine-b"},
                            {"mode": "jianying-fine", "feather": 1}):
            with self.subTest(unsupported=unsupported), self.assertRaises(main.RequestError):
                main.validate_matting_options(unsupported)

    def test_unverified_original_cannot_enter_the_jianying_queue(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            media_id = "a" * 32
            job_store = {}
            queue = MattingQueue(root / "matting-queue.json", lambda *_args: None,
                                 job_store, threading.RLock())
            try:
                with self.assertRaisesRegex(ValueError, "MATTE_QUEUE_VERIFIED_HANDOFF_REQUIRED"):
                    queue.enqueue(media_id, {"mode": "jianying-fine"})
                self.assertEqual(queue.get(), [])
            finally:
                queue.shutdown()
                if queue.worker:
                    queue.worker.join(2)


if __name__ == "__main__":
    unittest.main()
