"""Factory Prompt/RPA probes stay independent from retired cutout executors."""
import json
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from app.integrations.legacy import video_worker


class VideoWorkerScopeTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.config_path = self.root / "config.yaml"
        self.config_path.write_text("prompt_backend: local_templates\n")
        self.config = {"_factory_config_path": str(self.config_path),
            "prompt_backend": "local_templates", "rpa_chatgpt_url": "fixture-fixed-chat"}
        source, image = self.root / "source.mp4", self.root / "product.png"
        source.write_bytes(b"isolated source fixture")
        image.write_bytes(b"isolated reference fixture")
        self.context = {"task_id": "unit-task", "project_id": "unit-project", "country": "MX",
            "keyword": "explicit keyword", "product_id": "unit-product", "context_id": "unit-context",
            "product_images": [str(image)], "source_document": "local_upload", "source_row": 0,
            "video_id": "local_fixture", "source_video": str(source)}

    def modules(self):
        jobs = [{"id": f"BG{number:02d}", "scene": f"fixture {number}", "prompt": f"scene {number}",
            "negative_prompt": "fixture exclusions"} for number in range(1, 21)]
        return {"prompts": types.SimpleNamespace(_vision_configuration=Mock(),
                prepare_prompts=lambda *args, **kwargs: {"jobs": jobs, "method": "isolated-code-test"}),
            "chatgpt_rpa": types.SimpleNamespace(require_rpa=lambda config: self.root / "rpa_queue"),
            "tencent_sync": types.SimpleNamespace(read_synced_prompts=lambda *args: {},
                sync_prompts=lambda *args: {"status": "verified"})}

    def test_retired_executor_is_not_needed_for_prompt_rpa_configuration(self):
        with patch.dict(sys.modules, self.modules()):
            result = video_worker.readiness(self.config)
        checks = {row["name"]: row for row in result["metadata"]["checks"]}
        self.assertEqual(checks["Configuration"]["status"], "READY")
        self.assertEqual(checks["Configuration"]["config_sha256"], video_worker.digest(self.config_path))
        self.assertEqual(checks["RPA"]["status"], "WAITING_MANUAL")
        self.assertNotIn("ComfyUI", checks)
        self.assertNotIn("Person Asset", checks)
        self.assertEqual(result["metadata"]["paid_requests"], 0)
        self.assertFalse(result["metadata"]["business_executed"])

    def test_config_ready_cannot_hide_invalid_prompt_api_configuration(self):
        modules = self.modules()
        modules["prompts"]._vision_configuration.side_effect = ValueError("fixture invalid endpoint")
        with patch.dict(sys.modules, modules):
            result = video_worker.readiness({**self.config, "prompt_backend": "vision",
                "prompt_source": "generated", "prompt_api_key": "isolated-fixture-key"})
        checks = {row["name"]: row for row in result["metadata"]["checks"]}
        self.assertEqual(checks["AI API"]["status"], "MISSING")
        self.assertEqual(checks["Configuration"]["status"], "READY")
        self.assertEqual(result["status"], "NOT_CONNECTED")

    def test_migrated_sync_root_and_profile_rebind_without_changing_source_config(self):
        sibling=self.root/"collector"
        (sibling/"src").mkdir(parents=True)
        (sibling/"chrome-profile").mkdir()
        for name in ("src/browser.py","src/tencent_docs.py","config.yaml"):
            (sibling/name).touch()
        config={"tiktok_project_root":"/Users/factory-test-no-such-user/TikTok_Auto",
            "profile_path":"/Users/factory-test-no-such-user/TikTok_Auto/chrome-profile"}
        result=video_worker.local_sync_config(config,self.root/"video_auto")
        self.assertEqual(result["tiktok_project_root"],str(sibling))
        self.assertEqual(result["profile_path"],str(sibling/"chrome-profile"))
        self.assertIn("factory-test-no-such-user",config["tiktok_project_root"])
        custom={**config,"tiktok_project_root":"/Volumes/offline/custom"}
        self.assertEqual(video_worker.local_sync_config(custom,self.root/"video_auto"),custom)

    def test_sync_import_failure_keeps_twenty_generated_prompt_records(self):
        modules=self.modules()
        modules["tencent_sync"].sync_prompts=Mock(side_effect=ModuleNotFoundError("No module named 'src'"))
        with patch.dict(sys.modules,modules):
            result=video_worker.prompt_stage("prompt",self.context,self.root/"output",{**self.config,"tencent_sync_enabled":True})
        self.assertEqual(result["error_code"],"TENCENT_SYNC_UNCONFIRMED")
        self.assertEqual(result["status"],"WAITING_REVIEW")
        self.assertEqual(len(result["prompts"]),20)
        self.assertTrue(all(Path(p["path"]).is_file() for p in result["prompts"]))

    def test_external_sync_process_exit_leaves_recoverable_waiting_receipt(self):
        modules=self.modules()
        modules["tencent_sync"].sync_prompts=Mock(side_effect=SystemExit("simulated process exit"))
        result_path=self.root/"result.json"
        with patch.dict(sys.modules,modules),self.assertRaises(SystemExit):
            video_worker.prompt_stage("prompt",self.context,self.root/"output",{
                **self.config,"tencent_sync_enabled":True,"_factory_result_path":str(result_path)})
        receipt=json.loads(result_path.read_text())
        self.assertEqual(receipt["status"],"WAITING_REVIEW")
        self.assertEqual(receipt["error_code"],"TENCENT_SYNC_UNCONFIRMED")
        self.assertEqual(len(receipt["prompts"]),20)

    def test_prompt_stage_runs_without_a_retired_executor(self):
        with patch.dict(sys.modules, self.modules()):
            result = video_worker.execute_stage("prompt", self.context, self.root / "output", self.config)
        self.assertEqual(result["status"], "READY")
        self.assertEqual(len(result["prompts"]), 20)
        self.assertTrue(all(Path(row["path"]).is_file() for row in result["prompts"]))

    def test_load_legacy_reads_prompt_rpa_configuration_only(self):
        loader = Mock(return_value={**self.config, "prompt_source": "generated"})
        with patch.dict(sys.modules, {"common": types.SimpleNamespace(load_config=loader)}), \
                patch.object(sys, "path", list(sys.path)), patch.object(video_worker, "SECRET_VALUES", []):
            result = video_worker.load_legacy(self.root)
        loader.assert_called_once_with(self.config_path)
        self.assertEqual(result["prompt_backend"], "local_templates")

    def test_prompt_main_reads_config_and_preserves_stage_boundary(self):
        config = {**self.config, "prompt_source": "generated"}
        modules = self.modules()
        modules["common"] = types.SimpleNamespace(load_config=lambda path: config)
        context_path, result_path = self.root / "context.json", self.root / "result.json"
        context_path.write_text(json.dumps(self.context))
        arguments = ["video_worker", "--legacy-root", str(self.root), "--stage", "prompt",
            "--context", str(context_path), "--result", str(result_path), "--directory", str(self.root / "output"),
            "--factory-storage-root", str(self.root)]
        with patch.dict(sys.modules, modules), patch.object(sys, "argv", arguments), \
                patch.object(sys, "path", list(sys.path)), patch.object(video_worker, "SECRET_VALUES", []):
            exit_code = video_worker.main()
        result = json.loads(result_path.read_text())
        self.assertEqual(exit_code, 0)
        self.assertEqual(result["stage"], "prompt")
        self.assertEqual(len(result["prompts"]), 20)
