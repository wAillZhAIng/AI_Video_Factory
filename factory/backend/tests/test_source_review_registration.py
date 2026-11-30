"""Isolated persisted-source contracts; fixture media is not production evidence."""
import copy
import json
import shutil
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from app.domain import find, now, task_stage
from app.integrations.collector_service import CollectorService
from app.integrations.collector_triage import record_machine_decision
from app.integrations.input_routes import create_input_router
from app.integrations.legacy.collector_worker import write_json
from tests import test_source_review as source_review_fixtures

POLICY = {"enabled": True, "safe_pre_submit_retry_limit": 0, "retry_backoff_seconds": 0}


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "local media tools unavailable")
class SourceReviewRegistrationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        finish = CollectorService._finish

        def finish_with_metric_evidence(collector, task_id, run_id, result, process, started):
            result.update(metric_source="isolated metrics fixture", metric_evidence={"scope": "TEST", "views": 100000, "likes": 2000})
            write_json(self.directory / run_id / "collector-result.json", result)
            return finish(collector, task_id, run_id, result, process, started)

        with (patch("app.integrations.source_review.SourceWatermarkReview.register_pending", return_value=None),
                patch.object(CollectorService, "_finish", finish_with_metric_evidence)):
            await source_review_fixtures.SourceReviewTests.asyncSetUp(self)

    def reset_missing_review(self, *, for_run=False):
        if for_run:
            self.run_id = "unit-later-collector-run"
            (self.directory / self.run_id).mkdir()
        def reset(state):
            task = find(state, "tasks", self.task_id)
            task.update(status="WAITING_REVIEW", current_stage="collector", collector_result=copy.deepcopy(self.result))
            if for_run:
                task.update(status="COLLECTING")
                state["runs"].append({"id": self.run_id, "task_id": self.task_id, "stage": "collector",
                    "provider": "LegacyCollectorAdapter", "status": "queued", "progress": 0, "logs": [], "created_at": now(),
                    "idempotency_key": self.task_id + ":semantic-protocol-retry:0"})
            else:
                record_machine_decision(state, task, self.result, POLICY, run_id=self.run_id)
            task_stage(state, self.task_id, "review").update(status="pending", error=None)
        self.repository.mutate(reset)
        self.collector.source_reviews.vidbee.verify_completed_once = AsyncMock(side_effect=AssertionError("registration must not query or submit VidBee"))

    async def finish_collector(self):
        write_json(self.directory / self.run_id / "collector-result.json", self.result)
        collect = AsyncMock(return_value={**copy.deepcopy(self.result), "_process": {"pid": 12345, "exit_code": 0}})
        self.collector.adapter = SimpleNamespace(collect_one=collect)
        self.collector.active[self.run_id] = threading.Event()
        with patch("app.integrations.collector_service.load_policy", return_value=POLICY):
            await self.collector.run(self.task_id, self.run_id)
        collect.assert_awaited_once()
        self.collector.source_reviews.vidbee.verify_completed_once.assert_not_awaited()
        return self.repository.state()

    def task(self):
        return find(self.repository.state(), "tasks", self.task_id)

    def assert_pending_not_approved(self, state):
        task = find(state, "tasks", self.task_id)
        reviews = [row for row in state["reviews"] if row["task_id"] == self.task_id]
        self.assertEqual(len(reviews), 1)
        review = reviews[0]
        self.assertEqual(review["status"], "pending")
        self.assertEqual(review["issues"], ["WATERMARK_UNVERIFIED"])
        self.assertEqual(task["status"], "WAITING_REVIEW")
        self.assertEqual(task["current_stage"], "review")
        self.assertEqual(task["collector_result"]["decision"], "manual_review")
        self.assertEqual(task["collector_result"]["decision_reason"], "watermark_unverified")
        self.assertEqual(task["context"]["collector_auto_triage"]["decision"], "QUARANTINED")
        self.assertEqual(task["context"]["collector_auto_triage_history"][-1]["decision"], "QUARANTINED")
        self.assertEqual(task_stage(state, self.task_id, "review")["status"], "waiting_review")
        self.assertFalse(any(row["task_id"] == self.task_id and row["type"] in {"person", "compose", "final"} for row in state["assets"]))
        return review

    async def test_real_finish_triage_quarantine_registers_verified_source_review(self):
        self.reset_missing_review(for_run=True)
        state = await self.finish_collector()
        review = self.assert_pending_not_approved(state)
        before = self.repository.state()
        self.assertEqual(self.collector.source_reviews.register_pending(self.task_id), review["id"])
        self.assertEqual(self.repository.state(), before)
        events = self.hub.broadcast.await_args_list
        completed = [item.args[0] for item in events if item.args[0].type == "STAGE_COMPLETED" and item.args[0].stage == "collector"]
        self.assertEqual(completed[-1].status, "WAITING_REVIEW")

    async def test_unknown_semantic_response_stays_quarantined_without_review(self):
        self.reset_missing_review(for_run=True)
        response = self.directory / "legacy-work/data/semantic_analysis/unit-semantic/attempt-001/response.json"
        payload = json.loads(response.read_text())
        payload["status"] = "unknown"
        write_json(response, payload)
        state = await self.finish_collector()
        self.assertEqual(self.task()["status"], "QUARANTINED")
        self.assertFalse(any(row["task_id"] == self.task_id for row in state["reviews"]))
        self.assertTrue(any(row["task_id"] == self.task_id and row["action"] == "source.watermark_review_not_ready" for row in state["audits"]))

    async def test_product_conflict_cannot_be_reclassified_as_watermark_review(self):
        self.reset_missing_review(for_run=True)
        self.result["reference_product_match"] = "fail"
        state = await self.finish_collector()
        self.assertEqual(self.task()["status"], "QUARANTINED")
        self.assertEqual(self.task()["context"]["collector_auto_triage"]["reason"], "PRODUCT_EVIDENCE_CONFLICT")
        self.assertFalse(any(row["task_id"] == self.task_id for row in state["reviews"]))

    async def test_source_without_full_decode_cannot_enter_watermark_review(self):
        self.reset_missing_review(for_run=True)
        def clear_fixture_source_verification(state):
            find(state, "assets", self.asset["id"])["registry_status"] = "unverified"
            find(state, "tasks", self.task_id)["source_video_id"] = None
        self.repository.mutate(clear_fixture_source_verification)
        self.result["source_asset_metadata"]["full_decode_verified"] = False
        state = await self.finish_collector()
        self.assertEqual(self.task()["status"], "FAILED")
        self.assertEqual(find(state, "runs", self.run_id)["error_code"], "SOURCE_SNAPSHOT_VERIFICATION_REQUIRED")
        self.assertFalse(any(row["task_id"] == self.task_id for row in state["reviews"]))

    async def test_formal_source_review_route_is_idempotent_and_zero_external(self):
        self.reset_missing_review()
        history = copy.deepcopy(self.task()["context"]["collector_auto_triage_history"])
        self.collector.adapter.collect_one = AsyncMock(side_effect=AssertionError("no collector replay"))
        app = FastAPI()
        app.include_router(create_input_router(self.collector, self.settings))
        with TestClient(app) as client:
            response = client.post(f"/api/collector/tasks/{self.task_id}/source-review")
            self.assertEqual(response.status_code, 200, response.text)
            saved = response.json()
            self.assertEqual(saved["status"], "WAITING_REVIEW")
            self.assertEqual(saved["review_status"], "pending")
            self.assertEqual(saved["asset_id"], self.asset["id"])
            self.assertEqual(saved["scope"], "SOURCE_WATERMARK_ONLY")
            self.assertEqual((saved["paid_requests"], saved["search_count"], saved["download_submission_count"]), (0, 0, 0))
            after = self.repository.state()
            again = client.post(f"/api/collector/tasks/{self.task_id}/source-review")
            self.assertEqual(again.status_code, 200, again.text)
            self.assertEqual(again.json(), saved)
            self.assertEqual(self.repository.state(), after)
        self.assert_pending_not_approved(after)
        self.assertEqual(self.task()["context"]["collector_auto_triage_history"], history)
        self.collector.adapter.collect_one.assert_not_awaited()
        self.collector.source_reviews.vidbee.verify_completed_once.assert_not_awaited()
        self.assertFalse(self.verify_calls)

    def blocked_route(self, *, code, status):
        self.reset_missing_review()
        app = FastAPI()
        app.include_router(create_input_router(self.collector, self.settings))
        def blocking(state):
            state["runs"].append({"id": "isolated-blocking-run", "task_id": self.task_id, "stage": "collector",
                "provider": "LegacyCollectorAdapter", "status": status, "error_code": code,
                "progress": 0, "logs": [], "created_at": now()})
        self.repository.mutate(blocking)
        original = self.repository.state()
        with TestClient(app) as client:
            response = client.post(f"/api/collector/tasks/{self.task_id}/source-review")
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(self.task()["status"], "QUARANTINED")
        self.assertFalse(any(row["task_id"] == self.task_id for row in self.repository.state()["reviews"]))
        self.assertEqual(self.repository.state(), original)
        self.collector.source_reviews.vidbee.verify_completed_once.assert_not_awaited()

    async def test_source_review_route_keeps_unknown_request_blocked(self):
        self.blocked_route(code="UNKNOWN_EXTERNAL_REQUEST", status="failed")

    async def test_source_review_route_keeps_active_task_blocked(self):
        self.blocked_route(code=None, status="running")

    async def test_explicit_cancel_during_registration_is_preserved(self):
        self.reset_missing_review()
        strict_evidence = self.collector.source_reviews.evidence
        def evidence_then_cancel(*args, **kwargs):
            proof = strict_evidence(*args, **kwargs)
            self.repository.mutate(lambda state: find(state, "tasks", self.task_id).update(status="CANCELLED"))
            return proof
        with patch.object(self.collector.source_reviews, "evidence", side_effect=evidence_then_cancel), self.assertRaises(HTTPException):
            self.collector.source_reviews.register_pending(self.task_id)
        self.assertEqual(self.task()["status"], "CANCELLED")
        self.assertFalse(any(row["task_id"] == self.task_id for row in self.repository.state()["reviews"]))

