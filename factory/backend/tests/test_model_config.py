import json
from pathlib import Path
import stat
import tempfile
from types import SimpleNamespace
import unittest

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.integrations.model_config import config_path, create_model_config_router, model_environment
from app.integrations.production_readiness import ProductionReadiness


class ModelConfigTests(unittest.TestCase):
    def setUp(self):
        workspace = tempfile.TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        root = Path(workspace.name)
        self.settings = SimpleNamespace(storage_root=root / "private", legacy_tiktok_auto_root=root / "collector",
            legacy_video_auto_root=root / "background", frontend_origin="http://127.0.0.1:3100")
        self.settings.legacy_tiktok_auto_root.mkdir()
        self.settings.legacy_video_auto_root.mkdir()
        self.readiness = ProductionReadiness(self.settings, None, None, None)
        self.readiness.cached = {"status": "stale"}
        self.client = self.new_client()
        self.headers = {"Origin": self.settings.frontend_origin}

    def new_client(self):
        app = FastAPI()
        app.include_router(create_model_config_router(self.settings, self.readiness))
        client = TestClient(app)
        self.addCleanup(client.close)
        return client

    def save(self, scope, *providers, headers=None):
        return self.client.put(f"/api/model-config/{scope}", json={"providers": providers},
                               headers=self.headers if headers is None else headers)

    def test_collector_secret_persists_after_reopening_and_semantic_can_share_it(self):
        product = {"id": "product", "base_url": "https://vision.example/v1/", "model": "vision", "api_key": "product-secret-123"}
        semantic = {"id": "semantic", "base_url": "", "model": "semantic-model"}
        response = self.save("collector", product, semantic)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertNotIn(product["api_key"], response.text)
        self.assertIsNone(self.readiness.cached)
        after = self.new_client().get("/api/model-config/collector")
        self.assertEqual(after.json(), response.json())
        self.assertEqual(after.headers["Cache-Control"], "no-store")
        self.assertTrue(after.json()["providers"][1]["inherits_product_key"])
        environment = model_environment(self.settings.storage_root, "collector")
        self.assertEqual(environment["STUDIO_PRODUCT_API_KEY"], product["api_key"])
        self.assertNotIn("STUDIO_SEMANTIC_API_KEY", environment)
        overrides = json.loads(environment["STUDIO_COLLECTOR_MODEL_OVERRIDES"])
        self.assertEqual(overrides["semantic_api_key_env"], "STUDIO_PRODUCT_API_KEY")
        self.assertNotIn(product["api_key"], environment["STUDIO_COLLECTOR_MODEL_OVERRIDES"])
        if hasattr(stat, "S_IRGRP"):
            self.assertEqual(stat.S_IMODE(config_path(self.settings.storage_root, "collector").stat().st_mode) & 0o077, 0)

    def test_blank_key_keeps_current_value_only_for_same_service(self):
        provider = {"id": "prompt", "base_url": "https://legacy.example/v1", "model": "existing"}
        root = self.settings.legacy_video_auto_root
        config = "prompt_api_base_url: https://legacy.example/v1\nprompt_api_model: existing\n"
        (root / "config.yaml").write_text(config)
        (root / ".env").write_text("VIDEO_AUTO_PROMPT_API_KEY=legacy-secret-123\n")
        loaded = self.client.get("/api/model-config/background")
        self.assertEqual(loaded.json(), {"providers": [{**provider, "has_api_key": True}]})
        changed = {**provider, "base_url": "https://other.example/v1"}
        denied = self.save("background", changed)
        self.assertEqual(denied.status_code, 422)
        self.assertEqual(denied.json()["detail"]["code"], "MODEL_API_KEY_FOR_NEW_ORIGIN")
        self.assertEqual(model_environment(self.settings.storage_root, "background"), {})
        saved = self.save("background", {**provider, "model": "next"})
        self.assertEqual(saved.status_code, 200, saved.text)
        snapshot = model_environment(self.settings.storage_root, "background")
        self.assertEqual(snapshot["STUDIO_PROMPT_API_KEY"], "legacy-secret-123")
        self.assertEqual((root / "config.yaml").read_text(), config)
        rotated = self.save("background", {**changed, "api_key": "new-prompt-secret-456"})
        self.assertEqual(rotated.status_code, 200, rotated.text)
        env = model_environment(self.settings.storage_root, "background")
        self.assertEqual(json.loads(env["STUDIO_BACKGROUND_MODEL_OVERRIDES"])["prompt_api_base_url"], changed["base_url"])
        self.assertEqual(env["STUDIO_PROMPT_API_KEY"], "new-prompt-secret-456")
        self.assertEqual(model_environment(self.settings.storage_root, "collector"), {})

    def test_invalid_payloads_and_foreign_origin_never_echo_or_persist_keys(self):
        provider = {"id": "prompt", "base_url": "https://service.example/v1", "model": "test", "api_key": "sensitive-value-123"}
        results = [self.save("background", provider, headers={"Origin": "https://foreign.example"}),
                   self.save("background", {**provider, "unexpected": "sensitive-value-123"}),
                   self.save("background", {**provider, "base_url": "https://user:sensitive-value-123@service.example/v1"})]
        self.assertEqual([result.status_code for result in results], [403, 422, 422])
        self.assertTrue(all("sensitive-value-123" not in result.text for result in results))
        self.assertFalse(config_path(self.settings.storage_root, "background").is_file())
