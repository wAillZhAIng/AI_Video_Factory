import base64
import asyncio
import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from app.integrations.input_routes import create_input_router
from app.config import Settings
from app.integrations.collector_service import CollectorService
from app.integrations.production_service import ProductionService
from app.integrations.production_readiness import STAGE_REQUIREMENTS
from app.repository import StateRepository
from app.realtime import ProductionHub
from test_real_collector import FakeCollector, RULES
from test_real_review import MemoryRepository


PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+j1ioAAAAASUVORK5CYII=")


class CollectorAutostartTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.settings = SimpleNamespace(storage_root=Path(self.temp.name),
            legacy_tiktok_auto_root=Path(self.temp.name), legacy_tiktok_auto_python=Path(sys.executable), production_recovery_enabled=False)
        self.repository = MemoryRepository({"tasks": [{"id": "new-task", "status": "CREATED", "execution_mode": "integration",
            "context": {"task_context": {"context_id": "new-context"}}}], "runs": [], "audits": [],
            "batches": [{"id": "busy-batch", "status": "RUNNING"}]})
        self.collector = SimpleNamespace(create=AsyncMock(return_value={"task_id": "new-task", "rule_id": "new-rule"}),
            repository=self.repository, settings=self.settings)
        self.production = SimpleNamespace(start=AsyncMock(return_value={"accepted": True, "batch_id": "new-batch", "status": "queued"}),
            launch=AsyncMock(), continue_task=AsyncMock(return_value={"accepted": True, "batch_id": "busy-batch"}),
            readiness=SimpleNamespace(check=AsyncMock(return_value={"ready": True})))

    def tearDown(self):
        self.temp.cleanup()

    def client(self, *, connected=True):
        router = create_input_router(self.collector, self.settings, self.production if connected else None)
        image = router.input_service.save_image(PNG, "product.png")
        self.row = {"country": "墨西哥", "keyword": "Sujetador", "product_images": [image["path"]]}
        app = FastAPI()
        app.include_router(router)
        return TestClient(app)

    def test_default_keeps_create_only_contract(self):
        with self.client() as client:
            response = client.post("/api/collector/create-batch", json={"rows": [self.row]})
        self.assertEqual(response.status_code, 201)
        self.assertFalse(response.json()["started"])
        self.production.start.assert_not_called()
        self.production.launch.assert_not_called()

    def test_explicit_autostart_uses_collector_stage_and_launches_batch(self):
        with self.client() as client:
            response = client.post("/api/collector/create-batch", json={"rows": [self.row], "start_collection": True})
        self.assertEqual(response.status_code, 201)
        result = response.json()
        self.assertTrue(result["started"])
        self.assertEqual(result["batch_id"], "new-batch")
        self.assertEqual(result["status"], "queued")
        self.production.start.assert_awaited_once_with(["new-task"], stage="collector")
        self.production.launch.assert_awaited_once_with("new-batch")

    def test_only_new_tasks_start_not_historical_duplicates_or_invalid_rows(self):
        self.collector.create.side_effect = [{"task_id": "old-task", "status": "duplicate", "created": False},
                                             {"task_id": "new-task"}]
        with self.client() as client:
            response = client.post("/api/collector/create-batch", json={"rows": [self.row, self.row,
                {**self.row, "country": ""}], "start_collection": True})
        result = response.json()
        self.assertEqual(len(result["duplicates"]), 1)
        self.assertEqual(len(result["rejected"]), 1)
        self.assertEqual(result["created"], [{"task_id": "new-task"}])
        self.production.start.assert_awaited_once_with(["new-task"], stage="collector")
        self.production.launch.assert_awaited_once_with("new-batch")

    def test_all_duplicates_never_launch_historical_tasks(self):
        self.collector.create.return_value = {"task_id": "old-task", "status": "duplicate", "created": False}
        with self.client() as client:
            response = client.post("/api/collector/create-batch", json={"rows": [self.row], "start_collection": True})
        self.assertFalse(response.json()["started"])
        self.assertFalse(response.json()["created"])
        self.production.start.assert_not_called()
        self.production.launch.assert_not_called()

    def test_preflight_failure_preserves_created_ids_and_diagnostic_checks(self):
        detail = {"code": "PRODUCTION_NOT_READY", "message": "Execution 未就绪", "checks": [{"name": "Execution", "status": "BLOCKED"}]}
        self.production.start.side_effect = HTTPException(409, detail)
        with self.client() as client:
            response = client.post("/api/collector/create-batch", json={"rows": [self.row], "start_collection": True})
        self.assertEqual(response.status_code, 201)
        result = response.json()
        self.assertFalse(result["started"])
        self.assertEqual(result["created"][0]["task_id"], "new-task")
        self.assertEqual(result["start_error"], {**detail, "error_code": "PRODUCTION_NOT_READY"})
        self.production.launch.assert_not_called()

    def test_active_batch_conflict_persists_intent_and_queues_same_created_task(self):
        self.production.start.side_effect = HTTPException(409, "BATCH_ALREADY_ACTIVE")
        with self.client() as client:
            response = client.post("/api/collector/create-batch", json={"rows": [self.row], "start_collection": True})
        result = response.json()
        self.assertTrue(result["started"])
        self.assertEqual(result["created"][0]["task_id"], "new-task")
        self.assertEqual(result["batch_id"], "busy-batch")
        self.production.continue_task.assert_awaited_once_with("new-task", stage="collector", explicit=True)
        self.production.launch.assert_awaited_once_with("busy-batch")
        self.assertEqual(self.repository.state()["tasks"][0]["context"]["collector_start_intent"]["status"], "QUEUED")

    def test_active_batch_with_missing_readiness_does_not_queue_or_launch(self):
        self.production.start.side_effect = HTTPException(409, "BATCH_ALREADY_ACTIVE")
        self.production.readiness.check.return_value = {"ready": False, "checks": [{"name": "TikTok", "status": "MISSING"}]}
        with self.client() as client:
            response = client.post("/api/collector/create-batch", json={"rows": [self.row], "start_collection": True})
        self.assertEqual(response.json()["start_error"]["code"], "PRODUCTION_NOT_READY")
        self.production.continue_task.assert_not_called()
        self.production.launch.assert_not_called()
        self.assertEqual(self.repository.state()["tasks"][0]["context"]["collector_start_intent"]["status"], "BLOCKED")

    def test_not_connected_preserves_created_task_without_launch(self):
        with self.client(connected=False) as client:
            response = client.post("/api/collector/create-batch", json={"rows": [self.row], "start_collection": True})
        result = response.json()
        self.assertFalse(result["started"])
        self.assertEqual(result["created"][0]["task_id"], "new-task")
        self.assertEqual(result["start_error"]["code"], "PRODUCTION_NOT_CONNECTED")
        self.production.start.assert_not_called()
        self.production.launch.assert_not_called()


    def test_autostart_boolean_is_strict_before_any_task_creation(self):
        with self.client() as client:
            for value in ("true", "false", 1, 0, None, [], {}):
                with self.subTest(value=value):
                    response = client.post("/api/collector/create-batch", json={"rows": [self.row], "start_collection": value})
                    self.assertEqual(response.status_code, 422)
        self.collector.create.assert_not_called()
        self.production.start.assert_not_called()
        self.production.launch.assert_not_called()


class CollectorAutostartSQLiteTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.settings = Settings(app_mode="integration", integration_dry_run=False,
            database_url="sqlite:///" + str(self.root / "queue.db"), storage_root=self.root / "storage")
        self.seed = Path(__file__).resolve().parents[1] / "app/seed.json"
        self.repository = StateRepository(self.settings.database_url, self.seed, app_mode="integration")
        self.addCleanup(self.repository.engine.dispose)
        self.rule_patch = patch("app.integrations.collector_service.read_production_rules", return_value=RULES)
        self.rule_patch.start()
        self.addCleanup(self.rule_patch.stop)
        self.collector = CollectorService(self.repository, ProductionHub(), self.settings, FakeCollector())
        self.production = ProductionService(self.repository, ProductionHub(), self.settings, self.collector)
        self.production.launch = AsyncMock()
        self.production.readiness.check = AsyncMock(return_value={"ready": True,
            "checks": [{"name": name, "status": "READY"} for name in STAGE_REQUIREMENTS["collector"]]})
        self.router = create_input_router(self.collector, self.settings, self.production)
        image = self.router.input_service.save_image(PNG, "product.png")
        self.row = {"country": "墨西哥", "keyword": "queue contract", "product_images": [image["path"]]}
        self.app = FastAPI()
        self.app.include_router(self.router)

    def active_batch(self, status="RUNNING", stage="collector"):
        task_id = asyncio.run(self.collector.create(self.row))["task_id"]
        def change(state):
            task = next(t for t in state["tasks"] if t["id"] == task_id)
            task.update(status="RUNNING", current_stage=stage)
            task["context"]["production"] = {"batch_id": "existing-batch", "automatic": True, "requested_stage": stage}
            lane = "collector" if stage == "collector" else "production"
            state["batches"].append({"id": "existing-batch", "status": status, "task_ids": [task_id],
                "items": [{"task_id": task_id, "status": "RUNNING", "stage": stage}], "active_task_id": task_id,
                "summary": {"lane": lane}, "created_at": "2026-10-13T00:00:00Z", "updated_at": "2026-10-13T00:00:00Z"})
        self.repository.mutate(change)
        return task_id

    def test_collector_lane_runs_concurrently_with_running_production_batch(self):
        self.active_batch(status="RUNNING", stage="compose")
        with TestClient(self.app) as client:
            result = client.post("/api/collector/create-batch", json={"rows": [self.row], "start_collection": True}).json()
        self.assertTrue(result["started"], result)
        state = self.repository.state()
        self.assertEqual(len(state["batches"]), 2)
        lanes = {b["summary"].get("lane") for b in state["batches"]}
        self.assertEqual(lanes, {"production", "collector"})
        self.production.launch.assert_awaited_once()

    def test_running_batch_append_uses_real_production_service_and_sqlite_readback(self):
        old_id = self.active_batch()
        with TestClient(self.app) as client:
            result = client.post("/api/collector/create-batch", json={"rows": [self.row, self.row], "start_collection": True}).json()
        self.assertTrue(result["started"], result)
        ids = [row["task_id"] for row in result["created"]]
        state = self.repository.state()
        self.assertEqual(len(state["batches"]), 1)
        batch = state["batches"][0]
        self.assertEqual(batch["active_task_id"], old_id)
        self.assertEqual(batch["status"], "RUNNING")
        self.assertEqual(batch["task_ids"], ids + [old_id])
        self.assertEqual([t["status"] for t in state["tasks"] if t["id"] in ids], ["QUEUED", "QUEUED"])
        self.assertEqual(state["runs"], [])
        reopened = StateRepository(self.settings.database_url, self.seed, app_mode="integration")
        self.addCleanup(reopened.engine.dispose)
        tasks = [t for t in reopened.state()["tasks"] if t["id"] in ids]
        self.assertTrue(all(t["context"]["collector_start_intent"]["status"] == "QUEUED" for t in tasks))
        self.assertTrue(all(t["context"]["production"]["requested_stage"] == "collector" for t in tasks))
        self.production.launch.assert_awaited_once_with("existing-batch")
        self.assertEqual(self.collector.adapter.calls, 0)

    def test_user_paused_batch_stays_paused_without_launch(self):
        old_id = self.active_batch("PAUSED")
        with TestClient(self.app) as client:
            result = client.post("/api/collector/create-batch", json={"rows": [self.row], "start_collection": True}).json()
        self.assertEqual(result["status"], "PAUSED")
        self.assertIn("暂停", result["message"])
        batch = self.repository.state()["batches"][0]
        self.assertEqual(batch["status"], "PAUSED")
        self.assertEqual(batch["active_task_id"], old_id)
        self.production.launch.assert_not_called()
        self.assertEqual(self.collector.adapter.calls, 0)

    def test_pending_creation_intent_survives_restart_and_resumes_only_requested_task(self):
        self.active_batch("PAUSED")
        ids = [asyncio.run(self.collector.create(self.row))["task_id"] for _ in range(2)]
        def pending(state):
            task = next(t for t in state["tasks"] if t["id"] == ids[0])
            fingerprint = hashlib.sha256(json.dumps(task["context"]["task_context"], sort_keys=True, ensure_ascii=False).encode()).hexdigest()
            task["context"]["collector_start_intent"] = {"status": "PENDING", "stage": "collector", "context_fingerprint": fingerprint}
        self.repository.mutate(pending)
        reopened = StateRepository(self.settings.database_url, self.seed, app_mode="integration")
        self.addCleanup(reopened.engine.dispose)
        self.collector.repository = reopened
        self.production.repository = reopened
        with TestClient(self.app):
            pass
        tasks = {t["id"]: t for t in reopened.state()["tasks"]}
        self.assertEqual(tasks[ids[0]]["status"], "QUEUED")
        self.assertEqual(tasks[ids[1]]["status"], "CREATED")
        self.assertNotIn("collector_start_intent", tasks[ids[1]]["context"])
        self.assertEqual(reopened.state()["batches"][0]["status"], "PAUSED")
        self.production.launch.assert_not_called()

    def test_start_created_endpoint_reuses_task_identity_and_rejects_already_queued(self):
        self.active_batch("PAUSED")
        task_id = asyncio.run(self.collector.create(self.row))["task_id"]
        with TestClient(self.app) as client:
            response = client.post("/api/collector/start-created", json={"task_ids": [task_id]})
            self.assertEqual(response.status_code, 202, response.text)
            self.assertEqual(response.json()["queued_task_ids"], [task_id])
            self.assertEqual(client.post("/api/collector/start-created", json={"task_ids": [task_id]}).status_code, 409)
        self.assertEqual(len(self.repository.state()["tasks"]), 2)
        self.production.launch.assert_not_called()
