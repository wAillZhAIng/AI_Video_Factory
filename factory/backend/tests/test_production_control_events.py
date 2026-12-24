import asyncio
import copy
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock

from fastapi import HTTPException

from app.integrations.collector_service import CollectorService
from app.integrations.production_service import ProductionService
from test_real_review import ReviewFixture


class ProductionControlEventTests(ReviewFixture, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.prepare()
        def prepare(state):
            task = state["tasks"][0]
            task.update(status="QUEUED", current_stage="collector", collector_result={})
            task["context"]["production"] = {"batch_id": "unit-batch"}
            review = copy.deepcopy(task)
            review.update(id="unit-review-task", status="WAITING_REVIEW")
            state["tasks"].append(review)
            state["batches"] = [{"id": "unit-batch", "status": "PAUSED", "task_ids": [task["id"], review["id"]],
                "items": [{"task_id": row["id"], "status": row["status"], "stage": "collector"} for row in state["tasks"]],
                "active_task_id": None, "summary": {}}]
        self.repository.mutate(prepare)
        self.production.launch = AsyncMock()
        self.production.collector = SimpleNamespace(can_resume_authorization=lambda _: False)
        self.production.source_review = SimpleNamespace(approval_record=lambda _: None)
        self.production._download_resume = lambda _: False
        self.production._local_resume = lambda _: False

    async def test_slow_repository_and_review_checks_do_not_block_event_loop(self):
        loop_thread = threading.get_ident()
        observed = []
        state, mutate, queue = self.repository.state, self.repository.mutate, self.repository.read_latest_batch
        def slow(function):
            def call(*args, **kwargs):
                observed.append(threading.get_ident())
                time.sleep(.02)
                return function(*args, **kwargs)
            return call
        self.repository.state = slow(state)
        self.repository.mutate = slow(mutate)
        self.repository.read_latest_batch = slow(queue)
        self.production.source_review.approval_record = slow(lambda _: None)
        self.production._download_resume = slow(lambda _: False)
        self.production._local_resume = slow(lambda _: False)
        ticks = 0
        operation = asyncio.create_task(self.production.control("resume", batch_id="unit-batch"))
        while not operation.done():
            ticks += 1
            await asyncio.sleep(.002)
        result = await operation
        self.assertEqual(result["batch_id"], "unit-batch")
        self.assertGreater(ticks, 20)
        self.assertTrue(observed)
        self.assertNotIn(loop_thread, observed)
        self.production.launch.assert_awaited_once_with("unit-batch")

    async def test_resume_handoff_uses_one_transaction_and_preserves_review(self):
        mutations = []
        mutate = self.repository.mutate
        self.repository.mutate = lambda callback: (mutations.append(callback), mutate(callback))[1]
        await self.production.control("resume", batch_id="unit-batch")
        self.assertEqual(len(mutations), 1)
        state = self.repository.state()
        self.assertEqual(state["batches"][0]["status"], "RUNNING")
        self.assertEqual(state["tasks"][1]["status"], "WAITING_REVIEW")
        self.assertEqual(state["batches"][0]["items"][1]["status"], "WAITING_REVIEW")
        self.assertEqual(sum(row["action"] == "production.resume" for row in state["audits"]), 1)

    async def test_resume_preserves_collection_lane_with_finished_downstream_items(self):
        def mark(state):
            state["batches"][0]["summary"] = {"lane": "collector"}
            state["batches"][0]["items"][1]["stage"] = "cutout"
        self.repository.mutate(mark)
        await self.production.control("resume", batch_id="unit-batch")
        state = self.repository.state()
        batch = state["batches"][0]
        self.assertEqual(batch["summary"]["lane"], "collector")
        self.assertEqual(self.production._batch_lane(state, batch), "collector")
        self.assertEqual(state["tasks"][1]["status"], "WAITING_REVIEW")

    async def test_resume_collection_while_newer_production_lane_is_running(self):
        def mark(state):
            state["batches"][0]["summary"] = {"lane": "collector"}
            state["batches"].append({"id": "newer-production", "status": "RUNNING", "task_ids": [],
                "items": [], "active_task_id": None, "summary": {"lane": "production"},
                "created_at": "2099-01-01T00:00:00+00:00"})
        self.repository.mutate(mark)
        await self.production.control("resume", batch_id="unit-batch")
        state = self.repository.state()
        self.assertEqual(state["batches"][0]["status"], "RUNNING")
        self.assertEqual(state["batches"][1]["status"], "RUNNING")
        self.production.launch.assert_awaited_once_with("unit-batch")

    async def test_stale_same_lane_batch_is_not_resumed(self):
        def mark(state):
            state["batches"][0]["summary"] = {"lane": "collector"}
            state["batches"].append({"id": "newer-collection", "status": "RUNNING", "task_ids": [],
                "items": [], "active_task_id": None, "summary": {"lane": "collector"},
                "created_at": "2099-01-01T00:00:00+00:00"})
        self.repository.mutate(mark)
        with self.assertRaises(HTTPException):
            await self.production.control("resume", batch_id="unit-batch")
        self.production.launch.assert_not_awaited()

    def save_collector_authorization_pause(self):
        def enter_collector(state):
            state["tasks"][0]["status"] = "CREATED"
            state["tasks"][0]["context"]["production"].update(requested_stage="collector", previous_status="CREATED")
            state["batches"][0].update(status="RUNNING", active_task_id="unit-task")
            state["batches"][0]["items"][0]["status"] = "RUNNING"
            state["batches"][0]["items"][1]["status"] = "QUEUED"
            state["tasks"][1]["status"] = "QUEUED"
            state["runs"] = [{"id": "completed-search", "task_id": "unit-task", "stage": "collector",
                "status": "success", "provider": "LegacyCollectorDiscoveryAdapter"}]
        self.repository.mutate(enter_collector)
        self.production._pause_dependency("unit-batch", "unit-task", "collector", {
            "code": "EXTERNAL_AUTHORIZATION_REQUIRED", "message": "采集费用许可缺失",
            "checks": [{"name": "Collector AI Authorization", "task_id": "unit-task", "family": "vision"}]})

    async def test_collector_resume_denial_does_not_requeue_or_touch_discovery(self):
        self.save_collector_authorization_pause()
        before = self.repository.state()
        message = "当前采集费用授权已用尽"
        self.production.collector.resume_authorization = Mock(return_value={"ready": False, "status": "WAITING_MANUAL",
            "family": "vision", "task_id": "unit-task", "message": message, "error_code": "EXTERNAL_BUDGET_EXHAUSTED"})
        self.production.readiness.check = AsyncMock()
        for _ in range(2):
            with self.assertRaises(HTTPException) as caught:
                await self.production.control("resume", batch_id="unit-batch")
            self.assertEqual(caught.exception.status_code, 409)
            self.assertEqual(caught.exception.detail["code"], "EXTERNAL_BUDGET_EXHAUSTED")
            self.assertEqual(caught.exception.detail["message"], message)
            self.assertEqual(caught.exception.detail["checks"][0]["task_id"], "unit-task")
        self.assertEqual(self.repository.state(), before)
        self.assertEqual(self.production.collector.resume_authorization.call_count, 2)
        self.production.readiness.check.assert_not_awaited()
        self.production.launch.assert_not_awaited()

    async def test_collector_resume_with_valid_scope_resumes_same_queue_and_keeps_search(self):
        self.save_collector_authorization_pause()
        before = self.repository.state()
        self.production.collector.resume_authorization = Mock(return_value={"ready": True})
        await self.production.control("resume", batch_id="unit-batch")
        self.production.collector.resume_authorization.assert_called_once_with("unit-task")
        self.production.launch.assert_awaited_once_with("unit-batch")
        result = self.repository.state()
        self.assertEqual(result["batches"][0]["status"], "RUNNING")
        self.assertEqual(result["batches"][0]["items"], before["batches"][0]["items"])
        self.assertEqual(result["runs"], before["runs"])
        self.assertEqual(result["tasks"][0]["status"], "QUEUED")
        self.assertNotIn("waiting", result["tasks"][0]["context"]["production"])

    async def test_verified_download_resume_does_not_require_paid_vision(self):
        self.save_collector_authorization_pause()
        collector = CollectorService.__new__(CollectorService)
        collector.repository = self.repository
        collector.authorization = Mock(return_value={"ready": False, "error_code": "EXTERNAL_AUTHORIZATION_REQUIRED"})
        collector.can_resume_download = Mock(side_effect=lambda task_id: task_id == "unit-task")
        self.production.collector = collector
        self.assertTrue(collector.resume_authorization("unit-task")["ready"])
        await self.production.control("resume", batch_id="unit-batch")
        self.production.launch.assert_awaited_once_with("unit-batch")

    async def test_reordered_head_cannot_consume_verified_collector_pause(self):
        self.save_collector_authorization_pause()
        def reorder(_):
            self.repository.mutate(lambda state: state["batches"][0]["items"].reverse())
            return {"ready": True}
        self.production.collector.resume_authorization = reorder
        with self.assertRaises(HTTPException) as caught:
            await self.production.control("resume", batch_id="unit-batch")
        self.assertIn("TASK_CHANGED", caught.exception.detail)
        self.assertEqual(self.repository.state()["batches"][0]["status"], "PAUSED")
        self.production.launch.assert_not_awaited()

    async def test_cancel_during_preflight_is_not_overwritten_by_late_resume(self):
        ready = self.production.readiness.check
        async def cancelled(*args, **kwargs):
            self.repository.mutate(lambda state: state["batches"][0].update(status="CANCELLED"))
            return await ready(*args, **kwargs)
        self.production.readiness.check = cancelled
        with self.assertRaises(HTTPException) as caught:
            await self.production.control("resume", batch_id="unit-batch")
        self.assertIn("BATCH_CHANGED", caught.exception.detail)
        self.assertEqual(self.repository.state()["batches"][0]["status"], "CANCELLED")
        self.production.launch.assert_not_awaited()

    async def test_simultaneous_launch_after_threaded_read_creates_only_one_worker(self):
        state = self.repository.state
        def slow_state():
            time.sleep(.02)
            return state()
        self.repository.state = slow_state
        release = asyncio.Event()
        async def running(_):
            await release.wait()
        self.production.run = AsyncMock(side_effect=running)
        await asyncio.gather(ProductionService.launch(self.production, "unit-batch"), ProductionService.launch(self.production, "unit-batch"))
        await asyncio.sleep(0)
        self.assertEqual(len(self.production.jobs), 1)
        self.production.run.assert_awaited_once_with("unit-batch")
        jobs = list(self.production.jobs.values())
        release.set()
        await asyncio.gather(*jobs)


if __name__ == "__main__":
    unittest.main()
