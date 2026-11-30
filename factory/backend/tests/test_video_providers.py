import io
import json
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

from app.integrations.legacy import video_worker
from app.integrations.production_contracts import ProductionContext


class VideoProviderTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name).resolve()
        source, image = self.root / "source.mp4", self.root / "product.png"
        source.write_bytes(b"source fixture")
        image.write_bytes(b"image fixture")
        self.context = dict(task_id="task-unit", project_id="project-unit", country="MX", keyword="body",
                            product_id="product-unit", context_id="context-unit", product_images=[str(image)],
                            source_document="manual", source_row=0, video_id="123", source_video=str(source))

    def prompt_modules(self, sync_status="verified"):
        jobs = [dict(id=f"BG{index:02d}", scene=f"scene {index}", prompt=f"prompt {index}",
                     negative_prompt=f"negative {index}") for index in range(1, 21)]
        return {"prompts": types.SimpleNamespace(prepare_prompts=lambda entry, directory, config, retry: {"jobs": jobs, "method": "fixture"}),
                "tencent_sync": types.SimpleNamespace(read_synced_prompts=lambda *args: {},
                     sync_prompts=lambda entry, prompts, directory, config: {"status": sync_status})}

    def test_context_requires_country_and_maintains_source_identity(self):
        context = ProductionContext.model_validate(self.context)
        self.assertEqual(context.country, "MX")
        with self.assertRaises(ValueError):
            ProductionContext.model_validate({**self.context, "country": ""})

    def test_context_preserves_authorized_external_request_limits(self):
        payload = ProductionContext.model_validate({**self.context,
            "external_budget_required": True, "external_budget_root": str(self.root)}).model_dump()
        self.assertTrue(payload["external_budget_required"])
        self.assertEqual(payload["external_budget_root"], str(self.root))

    def test_twenty_prompt_records_are_independent_and_keep_lineage(self):
        with patch.dict(sys.modules, self.prompt_modules()):
            result = video_worker.prompt_stage("prompt", self.context, self.root, {"tencent_sync_enabled": True})
        self.assertEqual(result["status"], "READY")
        self.assertEqual(len(result["prompts"]), 20)
        self.assertEqual(len({row["path"] for row in result["prompts"]}), 20)
        for row in result["prompts"]:
            self.assertTrue(Path(row["path"]).is_file())
            self.assertEqual(row["context_id"], self.context["context_id"])
            self.assertEqual(row["country"], "MX")

    def test_sync_failure_preserves_all_prompt_records(self):
        with patch.dict(sys.modules, self.prompt_modules("pending")):
            result = video_worker.prompt_stage("prompt", self.context, self.root, {"tencent_sync_enabled": True})
        self.assertEqual(result["status"], "WAITING_REVIEW")
        self.assertEqual(result["error_code"], "TENCENT_SYNC_UNCONFIRMED")
        self.assertEqual(len(result["prompts"]), 20)
        self.assertTrue(all(Path(row["path"]).is_file() for row in result["prompts"]))

    def test_sync_only_cannot_generate_a_paid_prompt(self):
        with patch.dict(sys.modules, self.prompt_modules()):
            with self.assertRaisesRegex(ValueError, "PROMPTS_NOT_READY"):
                video_worker.prompt_stage("prompt_sync", self.context, self.root, {"tencent_sync_enabled": True})

    def test_prompt_identity_separates_country_and_content(self):
        entry = video_worker.entry_for(self.context)
        before = video_worker.cache_identity(entry, {})
        self.assertNotEqual(before, video_worker.cache_identity({**entry, "country": "FR"}, {}))
        Path(entry["reference_images"][0]).write_bytes(b"changed")
        self.assertNotEqual(before, video_worker.cache_identity(entry, {}))

    def test_secrets_are_redacted_across_separate_writes(self):
        stream = io.StringIO()
        with patch.object(video_worker, "SECRET_VALUES", ["very-sensitive-key"]):
            redacted = video_worker.RedactedStream(stream)
            redacted.write("response very-sensitive-")
            redacted.flush()
            self.assertEqual(stream.getvalue(), "")
            redacted.write("key\n")
            self.assertEqual(stream.getvalue(), "response [REDACTED]\n")

    def test_numeric_limits_and_credential_options_do_not_corrupt_hashes(self):
        config = {"prompt_max_chars": 1234,
                  "prompt_api_key_env": "VIDEO_AUTO_PROMPT_API_KEY", "prompt_api_key": "test-private-key"}
        original = "abc1234def" + "1" * 54
        common = types.SimpleNamespace(load_config=lambda path: config)
        with patch.dict(sys.modules, {"common": common}), patch.object(video_worker, "SECRET_VALUES", []), patch.dict("os.environ", {}, clear=True), patch.object(sys, "path", list(sys.path)):
            video_worker.load_legacy(self.root)
            self.assertEqual(video_worker.safe(original), original)
            self.assertEqual(video_worker.safe("response test-private-key"), "response [REDACTED]")
            self.assertEqual(video_worker.SECRET_VALUES, ["test-private-key"])

    def test_studio_prompt_overrides_legacy_inline_key_and_redacts_worker_output(self):
        secret = "managed-prompt-fixture-key"
        config = {"prompt_api_key": "old-private-key", "prompt_api_base_url": "https://old.example/v1",
                  "prompt_api_key_env": "VIDEO_AUTO_PROMPT_API_KEY", "prompt_api_model": "old-model"}
        overrides = {"prompt_api_key": "", "prompt_api_base_url": "https://new.example/v1",
                     "prompt_api_key_env": "STUDIO_PROMPT_API_KEY", "prompt_api_model": "new-model"}
        environment = {"STUDIO_BACKGROUND_MODEL_OVERRIDES": json.dumps(overrides), "STUDIO_PROMPT_API_KEY": secret}
        common = types.SimpleNamespace(load_config=lambda _path: dict(config))
        with patch.dict(sys.modules, {"common": common}), patch.object(video_worker, "SECRET_VALUES", []), patch.dict(
            "os.environ", environment, clear=True
        ), patch.object(sys, "path", list(sys.path)):
            loaded = video_worker.load_legacy(self.root)
            self.assertEqual({key: loaded[key] for key in overrides}, overrides)
            self.assertTrue(loaded["_studio_prompt_api"])
            self.assertEqual(video_worker.safe(secret), "[REDACTED]")

    def test_readonly_source_files_are_unchanged(self):
        source = Path(self.context["source_video"])
        before = source.read_bytes()
        with patch.dict(sys.modules, self.prompt_modules()):
            video_worker.prompt_stage("prompt", self.context, self.root / "factory", {})
        self.assertEqual(source.read_bytes(), before)

    def background_modules(self):
        def prepare(entry, job, directory, media, config):
            if job["id"] == "BG01":
                raise RuntimeError("fixture background failure")
            image = directory / "background.png"
            image.write_bytes(b"fixture image")
            return image, {"image_sha256": video_worker.digest(image), "execution_id": job["id"]}
        return {"chatgpt_rpa": types.SimpleNamespace(prepare_background_image=prepare,
                    require_rpa=lambda config: None, image_dimensions=lambda path: (1080, 1920)),
                "common": types.SimpleNamespace(probe=lambda path: {"width": 1080, "height": 1920})}

    def test_failed_background_does_not_prevent_other_prompt_output(self):
        config = {"output_dir": str(self.root / "rpa"), "_factory_storage_root": str(self.root),
                  "rpa_app_id": "fixture", "rpa_chatgpt_url": "fixture"}
        context = {**self.context, "job": {"id": "BG01", "prompt": "room", "negative_prompt": "people"}}
        with patch.dict(sys.modules, self.background_modules()):
            with self.assertRaisesRegex(RuntimeError, "fixture background failure"):
                video_worker.background_stage(context, self.root, config)
            context["job"] = {"id": "BG02", "prompt": "garden", "negative_prompt": "people"}
            result = video_worker.background_stage(context, self.root, config)
        self.assertEqual(result["status"], "READY")
        asset = result["assets"][0]
        self.assertEqual(asset["prompt_id"], "BG02")
        self.assertTrue(Path(asset["path"]).is_relative_to(self.root / "rpa" / "backgrounds"))
        self.assertFalse((self.root / "legacy_output").exists())
        self.assertEqual(asset["sha256"], video_worker.digest(Path(asset["path"])))

    def test_background_prompt_ids_cannot_escape_job_directory(self):
        with patch.dict(sys.modules, self.background_modules()):
            with self.assertRaisesRegex(ValueError, "one_saved_prompt_pair"):
                video_worker.background_stage({**self.context, "job": {"id": "../BG02", "prompt": "x", "negative_prompt": "x"}}, self.root, {})

    def test_prompt_readiness_does_not_probe_retired_executors_or_equate_config_with_full_production(self):
        config_path = self.root / "config.yaml"
        config_path.write_text("prompt_backend: local_templates\n", encoding="utf-8")
        modules = {"chatgpt_rpa": types.SimpleNamespace(require_rpa=lambda config: self.root / "queue"),
                   "prompts": types.SimpleNamespace(_vision_configuration=lambda config: None)}
        with patch.dict(sys.modules, modules):
            result = video_worker.readiness({"_factory_config_path": str(config_path), "prompt_backend": "local_templates"})
        checks = {item["name"]: item for item in result["metadata"]["checks"]}
        self.assertTrue(checks["Configuration"]["ok"])
        self.assertNotIn("ComfyUI", checks)
        self.assertNotIn("Person Asset", checks)
        self.assertEqual(checks["RPA"]["desktop_loop"], "UNKNOWN")
        self.assertEqual(result["status"], "NOT_CONNECTED")
        self.assertEqual(result["metadata"]["paid_requests"], 0)

    def test_retired_person_and_compose_stages_fail_closed_without_loading_an_executor(self):
        for stage in ("person", "cutout", "compose"):
            with self.subTest(stage=stage):
                result = video_worker.execute_stage(stage, self.context, self.root, {}, self.root / stage)
                self.assertEqual(result["status"], "NOT_CONNECTED")
                self.assertEqual(result["error_code"], "VIDEOFUSION_JIANYING_QUEUE_REQUIRED")
                self.assertEqual(result["assets"], [])
                self.assertFalse(result["metadata"]["submitted"])
                self.assertTrue(result["metadata"]["retired_execution"])


if __name__ == "__main__":
    unittest.main()
