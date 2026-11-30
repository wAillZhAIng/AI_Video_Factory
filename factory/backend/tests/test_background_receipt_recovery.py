"""Local helper/media recovery regression, never ChatGPT or production execution."""
import importlib.util
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from app.config import Settings
from app.integrations.legacy import video_worker


class BackgroundReceiptRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name).resolve()
        legacy_root = Settings().legacy_video_auto_root
        for filename in ("common.py", "shadowbot_chatgpt.py", "chatgpt_rpa.py"):
            if not (legacy_root / filename).is_file():
                self.skipTest("Existing legacy helper unavailable; not production-verified")
        if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
            self.skipTest("Existing local FFmpeg unavailable")
        def load(name, filename):
            spec = importlib.util.spec_from_file_location(name, legacy_root / filename)
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            return module
        self.common = load("isolated_legacy_common", "common.py")
        self.shadowbot = load("isolated_legacy_shadowbot", "shadowbot_chatgpt.py")
        with patch.dict(sys.modules, {"common": self.common, "shadowbot_chatgpt": self.shadowbot}):
            self.rpa = load("isolated_legacy_rpa", "chatgpt_rpa.py")
        self.modules = {"common": self.common, "chatgpt_rpa": self.rpa}
        source, image = self.root / "source.mp4", self.root / "product.png"
        self.ffmpeg("-f", "lavfi", "-i", "color=c=blue:s=32x48:r=2", "-t", "1",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", str(source))
        self.ffmpeg("-f", "lavfi", "-i", "color=c=white:s=32x48:r=1", "-frames:v", "1", str(image))
        self.context = {"task_id": "unit-receipt-task", "project_id": "unit-project", "country": "MX",
            "keyword": "explicit fixture keyword", "product_id": "unit-product", "context_id": "unit-context",
            "product_images": [str(image)], "source_document": "manual", "source_row": 0,
            "video_id": "local_fixture", "source_video": str(source),
            "job": {"id": "BG01", "prompt": "isolated empty room", "negative_prompt": "people"},
            "external_budget_required": False, "external_budget_root": str(self.root)}
        self.output = self.root / "rpa"
        self.queue = self.output / "rpa_queue"
        self.queue.mkdir(parents=True)
        self.config = {"_factory_storage_root": str(self.root), "output_dir": str(self.output),
            "rpa_queue_dir": str(self.queue), "rpa_app_id": "isolated-app",
            "rpa_chatgpt_url": "https://chatgpt.com/c/12345678-1234-1234-1234-123456789abc",
            "rpa_manual_wait_s": 0}
        # Queue only inside this disposable fixture; no desktop consumer or API runs.
        with patch.dict(sys.modules, self.modules), self.assertRaisesRegex(RuntimeError, "rpa_desktop_wait_timeout"):
            video_worker.background_stage(self.context, self.root / "run-initial", self.config)
        self.request_path = next(self.output.glob("backgrounds/*/*/BG01/background_image_request.json"))
        self.directory = self.request_path.parent
        self.request = json.loads(self.request_path.read_text())
        self.execution_id = self.request["execution_id"]
        self.ticket = self.queue / (self.execution_id + ".json")
        self.request_bytes, self.ticket_bytes = self.request_path.read_bytes(), self.ticket.read_bytes()
        self.state_path = self.directory / "background_image.json"
        state = json.loads(self.state_path.read_text())
        state.update(status="failed", error="fixture pre-navigation LoadCompleted")
        self.state_path.write_text(json.dumps(state))
        self.response = {"identity": self.request["identity"], "execution_id": self.execution_id,
            "status": "failed", "error": "fixture pre-navigation LoadCompleted"}
        self.response_path = self.directory / "rpa_response.json"
        self.response_path.write_text(json.dumps(self.response))
        self.context["external_budget_required"] = True

    def ffmpeg(self, *arguments):
        subprocess.run(["ffmpeg", "-y", "-v", "error", *arguments], check=True, capture_output=True)

    def completed_receipt(self):
        image = self.directory / "Downloaded.png"
        self.ffmpeg("-f", "lavfi", "-i", "color=c=red:s=32x48:r=1", "-frames:v", "1", str(image))
        response = {**self.response, "status": "completed", "image": str(image),
            "conversation_url": self.config["rpa_chatgpt_url"], "image_sha256": video_worker.digest(image)}
        response.pop("error")
        self.response_path.write_text(json.dumps(response))
        self.config["rpa_manual_wait_s"] = 1
        return image

    def unchanged_ticket(self):
        self.assertEqual(self.request_path.read_bytes(), self.request_bytes)
        self.assertEqual(self.ticket.read_bytes(), self.ticket_bytes)
        self.assertEqual([path.name for path in self.queue.glob("*.json")], [self.ticket.name])
        self.assertEqual(json.loads(self.state_path.read_text())["execution_id"], self.execution_id)

    def test_failed_receipt_is_not_retried_or_treated_as_success(self):
        self.config["rpa_manual_wait_s"] = 1
        with patch.dict(sys.modules, self.modules), patch("app.integrations.external_budget.reserve") as reserve:
            with self.assertRaisesRegex(RuntimeError, "pre-navigation LoadCompleted"):
                video_worker.background_stage(self.context, self.root / "run-readback", self.config)
        reserve.assert_not_called()
        self.unchanged_ticket()
        self.assertFalse((self.directory / "background.png").exists())

    def test_same_completed_receipt_recovers_failed_state_then_reuses_verified_image(self):
        self.completed_receipt()
        with patch.dict(sys.modules, self.modules), patch("app.integrations.external_budget.reserve") as reserve:
            result = video_worker.background_stage(self.context, self.root / "run-receipt", self.config)
            cached = video_worker.background_stage(self.context, self.root / "run-cached", self.config)
        reserve.assert_not_called()
        self.assertEqual(result["status"], "READY")
        self.assertEqual(result["metadata"]["execution_id"], self.execution_id)
        self.assertEqual(cached["assets"], result["assets"])
        asset = result["assets"][0]
        image = Path(asset["path"])
        self.assertTrue(image.is_file())
        self.assertEqual(asset["sha256"], video_worker.digest(image))
        self.assertEqual(self.rpa.image_dimensions(image), (32, 48))
        self.assertEqual(json.loads(self.state_path.read_text())["status"], "completed")
        self.unchanged_ticket()

    def test_wrong_completed_receipt_identity_does_not_ingest_or_requeue(self):
        self.completed_receipt()
        response = json.loads(self.response_path.read_text())
        response["execution_id"] = "wrong-execution"
        self.response_path.write_text(json.dumps(response))
        with patch.dict(sys.modules, self.modules), patch("app.integrations.external_budget.reserve") as reserve:
            with self.assertRaisesRegex(RuntimeError, "rpa_response_identity_mismatch"):
                video_worker.background_stage(self.context, self.root / "run-wrong", self.config)
        reserve.assert_not_called()
        self.assertFalse((self.directory / "background.png").exists())
        self.unchanged_ticket()

    def test_completed_receipt_cannot_point_outside_saved_job(self):
        self.completed_receipt()
        response = json.loads(self.response_path.read_text())
        response["image"] = self.context["product_images"][0]
        self.response_path.write_text(json.dumps(response))
        with patch.dict(sys.modules, self.modules), patch("app.integrations.external_budget.reserve") as reserve:
            with self.assertRaisesRegex(RuntimeError, "rpa_image_outside_job_or_missing"):
                video_worker.background_stage(self.context, self.root / "run-outside", self.config)
        reserve.assert_not_called()
        self.assertFalse((self.directory / "background.png").exists())
        self.unchanged_ticket()
