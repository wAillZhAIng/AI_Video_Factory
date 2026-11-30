import asyncio
import copy
import hashlib
import json
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi import FastAPI, HTTPException
from httpx import ASGITransport, AsyncClient

from app.config import Settings
from app.domain import find, now
from app.integrations.collector_service import CollectorService
from app.integrations.contracts import TaskContext
from app.integrations.legacy.collector_adapter import LegacyCollectorAdapter
from app.integrations.production_routes import create_production_router
from app.integrations.production_rules import factory_rule_snapshot
from app.integrations.production_service import ProductionService
from app.repository import StateRepository
from tests.test_production_queue import ReadyDependencies

VALUES = {"min_views": 100, "min_likes": 1, "product_match_min_confidence": .85,
    "overlay_requirement": "absent", "watermark_requirement": "absent", "subtitle_requirement": "absent"}


class DetectionRecoveryTests(unittest.IsolatedAsyncioTestCase):
    async def test_known_pre_api_capture_failure_can_resume_without_accepting_other_uncertainty(self):
        from app.integrations.legacy.collector_worker import detection_resume_ready
        state = copy.deepcopy(self.saved)
        state["row"].update(reason="product_reference_uncertain", error="product preview: video_capture_output_directory_mismatch")
        state["result"].update(decision_reason="product_reference_uncertain", error_message=state["row"]["error"])
        self.assertTrue(detection_resume_ready(state))
        unsafe = copy.deepcopy(state)
        unsafe["row"]["reference_product_match_method"] = "semantic_vision_api"
        self.assertFalse(detection_resume_ready(unsafe))
        unsafe = copy.deepcopy(state)
        unsafe["row"]["error"] = "product preview: timeout"
        unsafe["result"]["error_message"] = unsafe["row"]["error"]
        self.assertFalse(detection_resume_ready(unsafe))
        unsafe = copy.deepcopy(state)
        unsafe["result"]["error_code"] = "UNKNOWN_EXTERNAL_REQUEST"
        self.assertFalse(detection_resume_ready(unsafe))

    async def test_legacy_missing_player_result_can_restore_from_verified_original_metrics(self):
        saved = copy.deepcopy(self.saved)
        error = "product preview: product preview capture failed: no_visible_video"
        saved["row"].update(reason="product_reference_uncertain", error=error)
        saved["result"].update(decision_reason="product_reference_uncertain", error_message=error)
        self.raw.write_text(json.dumps(saved["row"]))
        self.checkpoint.write_text(json.dumps(saved))
        self.repository.mutate(lambda state: find(state, "tasks", self.task_id).update(collector_result=saved["result"]))
        plan = self.production.detection_restore_plan(self.batch_id)
        self.assertEqual(plan["eligible_task_ids"], [self.task_id])
        response = await self.production.restore_detection(self.batch_id, confirmed=True, fingerprint=plan["fingerprint"])
        self.assertEqual(response["status"], "PAUSED")
        restored = find(self.repository.state(), "tasks", self.task_id)
        self.assertEqual(restored["status"], "QUEUED")
        self.assertEqual(restored["collector_result"], saved["result"])
        self.adapter.collect_one.assert_not_called()

    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name).resolve()
        self.storage = self.root / "storage"
        self.storage.mkdir()
        self.legacy = self.root / "readonly-legacy"
        self.legacy.mkdir()
        self.config = self.legacy / "config.yaml"
        self.config.write_text("unit_only: true\n")
        self.config_hash = hashlib.sha256(self.config.read_bytes()).hexdigest()
        self.settings = Settings(app_mode="integration", integration_dry_run=False,
            storage_root=self.storage, legacy_tiktok_auto_root=self.legacy,
            legacy_video_auto_root=self.root / "video-auto", database_url="sqlite:///" + str(self.root / "unit.db"))
        self.repository = StateRepository(self.settings.database_url, Path(__file__).parents[1] / "app/seed.json")
        self.hub = SimpleNamespace(broadcast=AsyncMock())
        self.adapter = LegacyCollectorAdapter(self.legacy, self.storage)
        self.adapter.dry_run = lambda _context: {"ok": True, "checks": []}
        self.adapter.collect_one = AsyncMock()
        self.collector = CollectorService(self.repository, self.hub, self.settings, self.adapter)
        self.collector.rules = lambda: {"sha256": self.config_hash, "rules": {"accepted_product_match": "pass"}}
        self.production = ProductionService(self.repository, self.hub, self.settings, self.collector)
        self.production.readiness = ReadyDependencies()
        self.reference = self.storage / "reference.png"
        self.reference.write_bytes(b"isolated-reference-not-production")
        self.reference_hash = hashlib.sha256(self.reference.read_bytes()).hexdigest()
        self.reference_fingerprint = hashlib.sha256(self.reference_hash.encode()).hexdigest()[:16]
        self.task_id, self.batch_id = "detection-unit-task", "detection-unit-batch"
        budget = self.storage / "external_budget"
        budget.mkdir()
        (budget / "active.json").write_text(json.dumps({"id": "isolated-detection-consent", "status": "APPROVED",
            "task_ids": [self.task_id], "limits": {"vision": 6}}))
        template = copy.deepcopy(self.repository.state()["tasks"][0])
        self.context = {"task_id": self.task_id, "project_id": template["project_id"], "country": "MX",
            "keyword": "isolated unit product", "product_id": template["product_id"], "product_images": [str(self.reference)],
            "source_document": "isolated-unit", "source_row": 2, "context_id": "detection-unit-context",
            "video_id": "7674021735338937614", "video_url": "https://www.tiktok.com/@unit/video/7674021735338937614",
            "factory_rules": factory_rule_snapshot(VALUES)}
        self.context = TaskContext.model_validate(self.context).model_dump(exclude_none=True)
        self.metadata = self.storage / "projects" / template["project_id"] / "tasks" / self.task_id / "metadata"
        self.raw = self.metadata / "origin-run" / "collector-legacy-row.json"
        self.raw.parent.mkdir(parents=True)
        self.row = {"country": "MX", "keyword": self.context["keyword"], "context_id": self.context["context_id"],
            "source_document": "isolated-unit", "source_row": 2, "video_id": self.context["video_id"], "url": self.context["video_url"],
            "likes": 40, "views": 2000, "metric_source": "isolated-bound-dom", "metric_evidence": "isolated-stats",
            "decision": "manual_review", "reason": "factory_detection_unverified",
            "reference_image_fingerprint": self.reference_fingerprint}
        self.raw.write_text(json.dumps(self.row))
        self.result = {**self.context, "decision": "manual_review", "decision_reason": "factory_detection_unverified",
            "views": 2000, "likes": 40, "metric_source": "isolated-bound-dom", "metric_evidence": "isolated-stats",
            "legacy_csv_path": str(self.legacy / "output/candidates.csv"),
            "legacy_result_reference": {"raw_result_path": str(self.raw)}}
        self.checkpoint = self.metadata / "collector-state.json"
        self.saved = {"status": "finished", "identity": hashlib.sha256(json.dumps(self.context, ensure_ascii=False, sort_keys=True).encode()).hexdigest(),
            "selected_hit": {"url": self.context["video_url"], "video_id": self.context["video_id"]},
            "row": copy.deepcopy(self.row), "result": copy.deepcopy(self.result), "recovery_evidence": {
                **{key: self.context[key] for key in ("country", "keyword", "context_id", "source_document", "source_row", "video_id", "video_url")},
                "completed_stages": ["metrics"], "config_sha256": self.config_hash,
                "factory_rules_sha256": self.context["factory_rules"]["sha256"], "reference_image_fingerprint": self.reference_fingerprint}}
        self.checkpoint.write_text(json.dumps(self.saved))
        self.original_task = {**template, "id": self.task_id, "source_video_id": None,
            "status": "QUARANTINED", "current_stage": "collector", "execution_mode": "integration", "collector_result": copy.deepcopy(self.result),
            "context": {"task_context": copy.deepcopy(self.context), "production_rules": self.collector.rules(),
                "collector_auto_triage": {"reason": "factory_detection_unverified", "decision": "QUARANTINED"},
                "collector_auto_triage_history": [{"id": "original-triage", "idempotency_key": "original-evidence"}],
                "production": {"batch_id": self.batch_id, "previous_status": "CREATED", "requested_stage": "collector"}},
            "created_at": now(), "updated_at": now()}
        self.pending_id, self.rejected_id = "detection-unit-pending", "detection-unit-rejected"
        def populate(state):
            state["tasks"].append(copy.deepcopy(self.original_task))
            for identifier, status in ((self.pending_id, "QUEUED"), (self.rejected_id, "REJECTED")):
                task = copy.deepcopy(self.original_task)
                task.update(id=identifier, status=status, collector_result={})
                task["context"]["task_context"].update(task_id=identifier, video_id=None, video_url=None)
                state["tasks"].append(task)
            state["runs"].append({"id": "origin-detection-run", "task_id": self.task_id, "stage": "collector",
                "provider": "LegacyCollectorAdapter", "status": "success", "logs": ["metrics only"], "progress": 100,
                "created_at": now(), "finished_at": now(), "exit_code": 0})
            state["collector"].append({**state["collector"][0], "id": "detection-unit-row", "last_task_id": self.task_id, "status": "QUARANTINED"})
            state["legacy_bindings"].append({"id": "detection-unit-binding", "task_id": self.task_id, "project_id": template["project_id"],
                "product_id": template["product_id"], "source_system": "TikTok_Auto", "context_id": self.context["context_id"], "created_at": now()})
            state["stages"].append({"id": self.task_id + "-collector", "task_id": self.task_id, "name": "collector", "status": "skipped",
                "start_time": None, "end_time": now(), "duration": 0, "retry_count": 0, "error": "AUTO_QUARANTINED"})
            state["batches"].append({"id": self.batch_id, "status": "PAUSED",
                "task_ids": [self.pending_id, self.rejected_id, self.task_id],
                "items": [{"task_id": self.pending_id, "status": "QUEUED", "stage": "collector"},
                    {"task_id": self.rejected_id, "status": "REJECTED", "stage": "collector"},
                    {"task_id": self.task_id, "status": "QUARANTINED", "stage": "collector"}],
                "active_task_id": self.rejected_id, "summary": {}, "created_at": now(), "updated_at": now()})
        self.repository.mutate(populate)

    async def asyncTearDown(self):
        await self.production.shutdown()
        self.repository.engine.dispose()
        self.temp.cleanup()

    async def test_plan_and_restore_preserve_identity_history_and_prior_results(self):
        before, contents = self.repository.state(), self.checkpoint.read_bytes()
        plan = self.production.detection_restore_plan(self.batch_id)
        self.assertEqual(plan["eligible_task_ids"], [self.task_id])
        result = await self.production.restore_detection(self.batch_id, confirmed=True, fingerprint=plan["fingerprint"])
        self.assertEqual(result["paid_requests_submitted"], 0)
        current = self.repository.state()
        task = find(current, "tasks", self.task_id)
        self.assertEqual(task["status"], "QUEUED")
        self.assertEqual(task["collector_result"], self.result)
        self.assertEqual(task["context"]["task_context"], self.context)
        self.assertEqual(task["context"]["collector_auto_triage_history"], [{"id": "original-triage", "idempotency_key": "original-evidence"}])
        self.assertEqual(current["runs"], before["runs"])
        self.assertEqual(current["reviews"], before["reviews"])
        self.assertEqual(self.checkpoint.read_bytes(), contents)
        batch = find(current, "batches", self.batch_id)
        self.assertEqual(batch["status"], "PAUSED")
        self.assertIsNone(batch["active_task_id"])
        self.assertEqual([item["task_id"] for item in batch["items"]], [self.task_id, self.pending_id, self.rejected_id])
        self.adapter.collect_one.assert_not_called()

    async def test_changed_reference_and_rules_are_excluded(self):
        self.reference.write_bytes(b"changed after original metrics")
        self.assertEqual(self.production.detection_restore_plan(self.batch_id)["excluded"][0]["reason"], "DETECTION_REFERENCE_CHANGED")
        self.reference.write_bytes(b"isolated-reference-not-production")
        self.config_hash = "changed-configuration"
        self.assertEqual(self.production.detection_restore_plan(self.batch_id)["excluded"][0]["reason"], "DETECTION_RULES_CHANGED")

    async def test_receipt_and_unknown_reservation_are_not_replayed(self):
        receipt = self.raw.parent / "product-ai-receipt.json"
        receipt.write_text("{}")
        self.assertEqual(self.production.detection_restore_plan(self.batch_id)["excluded"][0]["reason"], "EXISTING_EXTERNAL_RECEIPT")
        receipt.unlink()
        ledger = self.storage / "external_budget/history.json"
        ledger.parent.mkdir(exist_ok=True)
        ledger.write_text(json.dumps({"requests": [{"request_key": self.task_id + ":reference:old", "status": "RESERVED"}]}))
        self.assertEqual(self.production.detection_restore_plan(self.batch_id)["excluded"][0]["reason"], "EXISTING_EXTERNAL_RESERVATION")

    async def test_changed_plan_or_missing_confirmation_never_mutates(self):
        plan = self.production.detection_restore_plan(self.batch_id)
        with self.assertRaises(HTTPException):
            await self.production.restore_detection(self.batch_id, confirmed=False, fingerprint=plan["fingerprint"])
        self.raw.write_text("{}")
        with self.assertRaises(HTTPException):
            await self.production.restore_detection(self.batch_id, confirmed=True, fingerprint=plan["fingerprint"])
        self.assertEqual(find(self.repository.state(), "tasks", self.task_id)["status"], "QUARANTINED")

    async def test_active_run_blocks_restore_and_ordinary_retry_still_blocks_quarantine(self):
        with self.assertRaises(HTTPException) as error:
            await self.collector.queue(self.task_id, detection_resume=True)
        self.assertIn("COLLECTOR_QUARANTINED", error.exception.detail)
        self.repository.mutate(lambda state: find(state, "runs", "origin-detection-run").update(status="running"))
        with self.assertRaises(HTTPException):
            self.production.detection_restore_plan(self.batch_id)
        self.assertEqual(find(self.repository.state(), "tasks", self.task_id)["status"], "QUARANTINED")

    async def test_queue_carries_only_worker_flag_without_changing_context(self):
        plan = self.production.detection_restore_plan(self.batch_id)
        await self.production.restore_detection(self.batch_id, confirmed=True, fingerprint=plan["fingerprint"])
        self.repository.mutate(lambda state: find(state, "batches", self.batch_id).update(active_task_id=self.task_id))
        queued = await self.collector.queue(self.task_id, detection_resume=True)
        self.assertIn(":detection-resume:", find(self.repository.state(), "runs", queued["run_id"])["idempotency_key"])
        self.adapter.collect_one.return_value = {**self.result, "decision": "rejected",
            "decision_reason": "product_reference_mismatch", "reference_product_match": "fail", "product_match": "fail"}
        await self.collector.run(self.task_id, queued["run_id"])
        self.assertTrue(self.adapter.collect_one.call_args.kwargs["detection_resume"])
        self.assertEqual(self.adapter.collect_one.call_args.args[0], self.context)
        self.assertEqual(len([row for row in self.repository.state()["runs"] if row["task_id"] == self.task_id]), 2)
        self.assertEqual(find(self.repository.state(), "runs", "origin-detection-run")["status"], "success")

    async def test_restore_routes_validate_confirmation_and_do_not_launch(self):
        app = FastAPI()
        app.include_router(create_production_router(self.production))
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://isolated") as client:
            response = await client.get("/api/production/batches/" + self.batch_id + "/restore-detection")
            self.assertEqual(response.status_code, 200)
            self.assertEqual((await client.post("/api/production/batches/" + self.batch_id + "/restore-detection",
                json={"confirmed": "yes", "fingerprint": response.json()["fingerprint"]})).status_code, 422)
            applied = await client.post("/api/production/batches/" + self.batch_id + "/restore-detection",
                json={"confirmed": True, "fingerprint": response.json()["fingerprint"]})
            self.assertEqual(applied.status_code, 202, applied.text)
        self.assertEqual(self.production.jobs, {})
        self.adapter.collect_one.assert_not_called()

    async def test_production_consumes_detection_checkpoint_without_search_or_new_batch(self):
        plan = self.production.detection_restore_plan(self.batch_id)
        await self.production.restore_detection(self.batch_id, confirmed=True, fingerprint=plan["fingerprint"])
        self.repository.mutate(lambda state: find(state, "batches", self.batch_id).update(status="RUNNING", active_task_id=self.task_id))
        self.production.cancels[self.batch_id] = threading.Event()
        self.collector.expand_search = AsyncMock(side_effect=AssertionError("must reuse discovery"))
        self.adapter.collect_one.return_value = {**self.result, "decision": "rejected", "decision_reason": "product_reference_mismatch",
            "reference_product_match": "fail", "product_match": "fail"}
        await self.production._task(self.batch_id, self.task_id)
        self.collector.expand_search.assert_not_called()
        self.assertTrue(self.adapter.collect_one.call_args.kwargs["detection_resume"])
        self.assertEqual(self.adapter.collect_one.call_args.args[0], self.context)
        self.assertEqual(find(self.repository.state(), "tasks", self.task_id)["context"]["production"]["detection_resume"]["status"], "COMPLETED")
        self.assertEqual(len(self.repository.state()["batches"]), 1)
        self.assertEqual(find(self.repository.state(), "tasks", self.task_id)["status"], "REJECTED")

    async def test_pre_submit_failure_retries_with_original_detection_flag_and_preserved_history(self):
        plan = self.production.detection_restore_plan(self.batch_id)
        await self.production.restore_detection(self.batch_id, confirmed=True, fingerprint=plan["fingerprint"])
        self.repository.mutate(lambda state: find(state, "batches", self.batch_id).update(status="RUNNING", active_task_id=self.task_id))
        queued = await self.collector.queue(self.task_id, detection_resume=True)
        failure = {**self.result, "error_code": "COLLECTOR_ERROR", "error_message": "isolated pre-submit Chrome error",
            "legacy_result_reference": {**self.result["legacy_result_reference"], "detection_resume_not_started": {
                "request_status": "NOT_SUBMITTED", "checkpoint_preserved": True, "checkpoint_sha256": hashlib.sha256(self.checkpoint.read_bytes()).hexdigest(),
                "paid_requests": 0, "search_count": 0}}}
        success = {**self.result, "decision": "rejected", "decision_reason": "product_reference_mismatch",
            "reference_product_match": "fail", "product_match": "fail"}
        self.adapter.collect_one.side_effect = [failure, success]
        with patch("app.integrations.collector_service.load_policy", return_value={"enabled": True,
                "safe_pre_submit_retry_limit": 2, "retry_backoff_seconds": .001}):
            await self.collector.run(self.task_id, queued["run_id"])
        self.assertEqual(self.adapter.collect_one.await_count, 2)
        self.assertTrue(all(call.kwargs["detection_resume"] for call in self.adapter.collect_one.call_args_list))
        self.assertTrue(all(call.args[0] == self.context for call in self.adapter.collect_one.call_args_list))
        current = self.repository.state()
        self.assertEqual(find(current, "runs", queued["run_id"])["status"], "failed")
        self.assertEqual(find(current, "tasks", self.task_id)["context"]["production"]["detection_retry_history"][0]["run_id"], queued["run_id"])

    async def test_pre_submit_retry_without_proof_or_with_reservation_is_blocked(self):
        plan = self.production.detection_restore_plan(self.batch_id)
        await self.production.restore_detection(self.batch_id, confirmed=True, fingerprint=plan["fingerprint"])
        self.repository.mutate(lambda state: find(state, "batches", self.batch_id).update(status="RUNNING", active_task_id=self.task_id))
        queued = await self.collector.queue(self.task_id, detection_resume=True)
        self.repository.mutate(lambda state: (find(state, "tasks", self.task_id).update(status="FAILED"),
            find(state, "runs", queued["run_id"]).update(status="failed", error_code="COLLECTOR_ERROR")))
        self.collector.active.pop(queued["run_id"], None)
        self.assertFalse(self.collector._rearm_detection_retry(self.task_id, queued["run_id"]))
        proof = {"request_status": "NOT_SUBMITTED", "checkpoint_preserved": True,
            "checkpoint_sha256": hashlib.sha256(self.checkpoint.read_bytes()).hexdigest(), "paid_requests": 0, "search_count": 0}
        self.repository.mutate(lambda state: (find(state, "tasks", self.task_id)["collector_result"].update(error_code="COLLECTOR_ERROR"),
            find(state, "tasks", self.task_id)["collector_result"]["legacy_result_reference"].update(detection_resume_not_started=proof)))
        ledger = self.storage / "external_budget/history.json"
        ledger.parent.mkdir(exist_ok=True)
        ledger.write_text(json.dumps({"requests": [{"request_key": self.task_id + ":reference:reserved"}]}))
        self.assertFalse(self.collector._rearm_detection_retry(self.task_id, queued["run_id"]))
        self.adapter.collect_one.assert_not_called()

