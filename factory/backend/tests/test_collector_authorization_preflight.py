import copy
import json
import threading
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock

from fastapi import HTTPException

from app.domain import find, now
from app.integrations.collector_service import CollectorService
from app.integrations.legacy.collector_adapter import LegacyCollectorAdapter
from tests import test_production_queue as queue_tests


class CollectorAuthorizationPreflightTests(IsolatedAsyncioTestCase):
    asyncSetUp = queue_tests.ProductionQueueTests.asyncSetUp
    asyncTearDown = queue_tests.ProductionQueueTests.asyncTearDown
    new_service = queue_tests.ProductionQueueTests.new_service
    tasks = queue_tests.ProductionQueueTests.tasks

    async def test_authorization_denial_pauses_at_boundary_without_worker_or_failed_run(self):
        adapter = LegacyCollectorAdapter(self.settings.legacy_tiktok_auto_root, self.settings.storage_root)
        adapter.dry_run = AsyncMock(side_effect=AssertionError("no browser launch without permission"))
        service = CollectorService(self.repository, self.hub, self.settings, adapter)
        task_id = self.tasks(1)[0]
        self.repository.mutate(lambda state: find(state, "tasks", task_id)["context"]["task_context"].update(
            video_id="123", video_url="https://www.tiktok.com/@unit/video/123"))
        original = self.repository.state()
        with self.assertRaises(HTTPException) as caught:
            await service.queue(task_id)
        self.assertEqual(caught.exception.detail["code"], "EXTERNAL_AUTHORIZATION_REQUIRED")
        self.assertEqual(self.repository.state()["runs"], original["runs"])
        adapter.dry_run.assert_not_awaited()

    async def test_permission_failure_is_not_a_task_failure_and_does_not_drain_batch(self):
        task_ids = self.tasks(3)
        self.service.collector.queue = AsyncMock(side_effect=HTTPException(409, {
            "code": "EXTERNAL_TASK_NOT_AUTHORIZED", "message": "isolated consent scope missing", "checks": []}))
        batch = await self.service.start(task_ids, stage="collector")
        self.service.cancels[batch["batch_id"]] = threading.Event()
        before = copy.deepcopy(self.repository.state()["runs"])
        await self.service.run(batch["batch_id"])
        state = self.repository.state()
        saved = find(state, "batches", batch["batch_id"])
        self.assertEqual(saved["status"], "PAUSED")
        self.assertEqual(find(state, "tasks", task_ids[0])["status"], "WAITING_MANUAL")
        self.assertTrue(all(row["status"] == "QUEUED" for row in saved["items"]))
        self.assertEqual(state["runs"], before)
        self.service.collector.queue.assert_awaited_once()

    async def authorization_batch(self, statuses, *, authorized=True, batch_status="PAUSED", unknown=False, reservation=False):
        task_ids = self.tasks(len(statuses))
        created = await self.service.start(task_ids, stage="collector")
        batch_id = created["batch_id"]
        def hold(state):
            batch = find(state, "batches", batch_id)
            batch.update(status=batch_status, active_task_id=None)
            for index, (task_id, status) in enumerate(zip(task_ids, statuses)):
                task = find(state, "tasks", task_id)
                task.update(status=status, current_stage="collector", collector_result={
                    "decision": "manual_review", "error_code": "EXTERNAL_TASK_NOT_AUTHORIZED",
                    "views": 1000, "likes": 20, "decision_reason": "product_reference_uncertain"})
                task["context"]["task_context"].update(video_id=str(123 + index),
                    video_url=f"https://www.tiktok.com/@unit/video/{123 + index}")
                batch["items"][index].update(status=status, stage="collector")
                state["runs"].append({"id": "old-authorization-run-" + str(index), "task_id": task_id,
                    "provider": "LegacyCollectorAdapter", "stage": "collector", "status": "failed", "progress": 100,
                    "created_at": now(), "finished_at": now(), "exit_code": 0,
                    "error_code": "UNKNOWN_EXTERNAL_REQUEST" if unknown else "EXTERNAL_TASK_NOT_AUTHORIZED",
                    "logs": ["isolated prior authorization denial; no paid request sent"]})
        self.repository.mutate(hold)
        directory = self.settings.storage_root / "external_budget"
        if authorized:
            directory.mkdir(parents=True, exist_ok=True)
            (directory / "active.json").write_text(json.dumps({"id": "isolated-resume-permit", "status": "APPROVED",
                "limits": {"vision": 100}, "task_ids": task_ids}))
        if reservation:
            (directory / "old-permit.json").write_text(json.dumps({"authorization_id": "old-permit", "requests": [
                {"family": "vision", "request_key": task_ids[0] + ":reference:previous-input", "status": "RESERVED"}]}))
        adapter = LegacyCollectorAdapter(self.settings.legacy_tiktok_auto_root, self.settings.storage_root)
        adapter.checkpoint = Mock(return_value={"phase": "AUTHORIZATION_RESUME_READY"})
        collector = CollectorService(self.repository, self.hub, self.settings, adapter)
        self.collector.can_resume_authorization = collector.can_resume_authorization
        self.service.launch = AsyncMock()
        return task_ids, batch_id, collector, adapter

    async def test_resume_requeues_original_authorization_holds_only_after_real_new_permission(self):
        statuses = ["WAITING_MANUAL", "WAITING_REVIEW", "FAILED"]
        task_ids, batch_id, collector, adapter = await self.authorization_batch(statuses, batch_status="COMPLETED_WITH_ERRORS")
        before = self.repository.state()
        self.assertTrue(all(collector.can_resume_authorization(identifier) for identifier in task_ids))
        result = await self.service.control("resume", batch_id=batch_id)
        after = self.repository.state()
        batch = find(after, "batches", batch_id)
        self.assertEqual(result["batch_id"], batch_id)
        self.assertEqual(len(after["batches"]), len(before["batches"]))
        self.assertEqual(batch["task_ids"], task_ids)
        self.assertEqual(batch["status"], "RUNNING")
        self.assertEqual([item["status"] for item in batch["items"]], ["QUEUED"] * 3)
        self.assertEqual(after["runs"], before["runs"])
        self.assertEqual(after["reviews"], before["reviews"])
        for identifier, old_status in zip(task_ids, statuses):
            task = find(after, "tasks", identifier)
            original = find(before, "tasks", identifier)
            self.assertEqual(task["status"], "QUEUED")
            self.assertEqual(task["context"]["production"]["previous_status"], old_status)
            self.assertEqual(task["context"]["production"]["requested_stage"], "collector")
            self.assertEqual(task["collector_result"], original["collector_result"])
            self.assertEqual(task["context"]["task_context"], original["context"]["task_context"])
        self.assertTrue(adapter.checkpoint.called)
        self.service.launch.assert_awaited_once_with(batch_id)
        self.assertEqual(self.collector.calls, [])
        self.assertEqual({path.name for path in (self.settings.storage_root / "external_budget").iterdir()}, {"active.json"})

    async def test_resume_without_permission_preserves_authorization_hold_and_does_not_launch(self):
        task_ids, batch_id, collector, adapter = await self.authorization_batch(["WAITING_MANUAL"], authorized=False)
        before = self.repository.state()
        self.assertFalse(collector.can_resume_authorization(task_ids[0]))
        with self.assertRaises(HTTPException) as caught:
            await self.service.control("resume", batch_id=batch_id)
        self.assertIn("NO_RESUMABLE_TASK", str(caught.exception.detail))
        after = self.repository.state()
        self.assertEqual(find(after, "tasks", task_ids[0]), find(before, "tasks", task_ids[0]))
        self.assertEqual(find(after, "batches", batch_id), find(before, "batches", batch_id))
        self.assertEqual(after["runs"], before["runs"])
        adapter.checkpoint.assert_not_called()
        self.service.launch.assert_not_awaited()

    async def test_resume_never_requeues_unknown_request_even_with_new_permission(self):
        task_ids, batch_id, collector, adapter = await self.authorization_batch(["WAITING_REVIEW"], unknown=True)
        before = self.repository.state()
        self.assertFalse(collector.can_resume_authorization(task_ids[0]))
        with self.assertRaises(HTTPException) as caught:
            await self.service.control("resume", batch_id=batch_id)
        self.assertIn("NO_RESUMABLE_TASK", str(caught.exception.detail))
        after = self.repository.state()
        self.assertEqual(find(after, "tasks", task_ids[0]), find(before, "tasks", task_ids[0]))
        self.assertEqual(after["runs"], before["runs"])
        adapter.checkpoint.assert_not_called()
        self.service.launch.assert_not_awaited()

    async def test_resume_existing_reservation_remains_frozen_despite_new_permission(self):
        task_ids, batch_id, collector, adapter = await self.authorization_batch(["WAITING_MANUAL"], reservation=True)
        before = self.repository.state()
        self.assertFalse(collector.can_resume_authorization(task_ids[0]))
        with self.assertRaises(HTTPException) as caught:
            await self.service.control("resume", batch_id=batch_id)
        self.assertIn("NO_RESUMABLE_TASK", str(caught.exception.detail))
        self.assertEqual(self.repository.state()["runs"], before["runs"])
        self.assertEqual(find(self.repository.state(), "tasks", task_ids[0])["status"], "WAITING_MANUAL")
        self.service.launch.assert_not_awaited()

    async def test_resume_cannot_promote_rejected_or_quarantined_tasks_with_authorization(self):
        task_ids, batch_id, collector, _adapter = await self.authorization_batch(["REJECTED", "QUARANTINED"])
        self.collector.can_resume_authorization = Mock(side_effect=AssertionError("terminal decisions cannot resume authorization"))
        with self.assertRaises(HTTPException):
            await self.service.control("resume", batch_id=batch_id)
        after = self.repository.state()
        self.assertEqual([find(after, "tasks", identifier)["status"] for identifier in task_ids], ["REJECTED", "QUARANTINED"])
        self.collector.can_resume_authorization.assert_not_called()
        self.service.launch.assert_not_awaited()
