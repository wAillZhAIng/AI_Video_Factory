"""Scoped policy/checkpoint reads against a small isolated SQLite database."""
import copy
from datetime import datetime, timezone
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import AsyncMock, patch

from fastapi import HTTPException
from sqlalchemy import event, update
from sqlalchemy.orm import Session

from app import models as m
from app.integrations.production_service import DEFAULT_POLICY, ProductionService, ProductionStopped
from app.repository import StateRepository


SEED = Path(__file__).parents[1] / "app/seed.json"


class ProductionPollPerformanceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.repository = StateRepository(
            "sqlite:///" + str(Path(self.temp.name) / "poll.db"), SEED, app_mode="integration")
        self.addCleanup(self.repository.engine.dispose)
        self._set_policy({})
        stamp = datetime.now(timezone.utc)
        with Session(self.repository.engine) as session:
            session.add(m.ProductionBatch(id="unit-poll-batch", status="RUNNING", task_ids=[], items=[],
                active_task_id=None, summary={}, created_at=stamp, updated_at=stamp))
            session.commit()
        # Exercise only these helpers: no provider construction, app lifespan,
        # task launch, recovery watcher, or external dependency inspection.
        self.production = ProductionService.__new__(ProductionService)
        self.production.repository = self.repository
        self.production.closing = False
        self.production.cancels = {"unit-poll-batch": threading.Event()}
        for name in ("state", "_read"):
            guard = patch.object(self.repository, name,
                side_effect=AssertionError("poll helpers must not read whole-state history"))
            guard.start()
            self.addCleanup(guard.stop)

    def _set_policy(self, policy):
        with self.repository.engine.begin() as connection:
            connection.execute(update(m.FactorySettings).where(m.FactorySettings.id == "settings").values(
                production_policy=policy))

    def _set_batch_status(self, status):
        with self.repository.engine.begin() as connection:
            connection.execute(update(m.ProductionBatch).where(m.ProductionBatch.id == "unit-poll-batch").values(
                status=status))

    async def test_policy_defaults_merge_and_observe_committed_settings_updates(self):
        original_defaults = copy.deepcopy(DEFAULT_POLICY)
        self.assertEqual(self.production.policy(), DEFAULT_POLICY)
        # Safety switches remain authoritative; this optimization adds no cache
        # and must not silently enable automatic production after an update.
        self._set_policy({"auto_advance": False, "auto_resume": False, "person_review_required": True})
        self.assertEqual(self.production.policy(), {
            **DEFAULT_POLICY, "auto_advance": False, "auto_resume": False, "person_review_required": True})
        self._set_policy({"auto_advance": True, "retry_limit": 0})
        self.assertEqual(self.production.policy(), {**DEFAULT_POLICY, "auto_advance": True, "retry_limit": 0})
        self.assertEqual(DEFAULT_POLICY, original_defaults)

    async def test_checkpoint_reads_only_status_and_leaves_running_batch_unchanged(self):
        statements = []
        def capture(_connection, _cursor, statement, _parameters, _context, _executemany):
            statements.append(statement)
        event.listen(self.repository.engine, "before_cursor_execute", capture)
        try:
            await self.production._checkpoint("unit-poll-batch")
        finally:
            event.remove(self.repository.engine, "before_cursor_execute", capture)
        selects = [statement for statement in statements if statement.lstrip().upper().startswith("SELECT")]
        self.assertEqual(len(selects), 1)
        self.assertIn("production_batches.status", selects[0])
        for field in ("task_ids", "items", "summary", "active_task_id"):
            self.assertNotIn(field, selects[0])
        self.assertFalse(any(statement.lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE"))
            for statement in statements))
        self.assertEqual(self.repository.read_batch_status("unit-poll-batch"), "RUNNING")

    async def test_paused_checkpoint_rechecks_after_resume(self):
        self._set_batch_status("PAUSED")
        async def resume(_delay):
            self._set_batch_status("RUNNING")
        with patch("app.integrations.production_service.asyncio.sleep", new=AsyncMock(side_effect=resume)) as sleep:
            await self.production._checkpoint("unit-poll-batch")
        sleep.assert_awaited_once_with(.25)

    async def test_paused_checkpoint_observes_cancellation_after_wait(self):
        self._set_batch_status("PAUSED")
        async def cancel(_delay):
            self._set_batch_status("CANCELLED")
        with patch("app.integrations.production_service.asyncio.sleep", new=AsyncMock(side_effect=cancel)) as sleep:
            with self.assertRaises(ProductionStopped):
                await self.production._checkpoint("unit-poll-batch")
        sleep.assert_awaited_once_with(.25)

    async def test_cancelled_checkpoint_stops_without_waiting(self):
        self._set_batch_status("CANCELLED")
        with patch("app.integrations.production_service.asyncio.sleep", new=AsyncMock()) as sleep:
            with self.assertRaises(ProductionStopped):
                await self.production._checkpoint("unit-poll-batch")
        sleep.assert_not_awaited()

    async def test_local_cancel_event_still_stops_checkpoint(self):
        self.production.cancels["unit-poll-batch"].set()
        with self.assertRaises(ProductionStopped):
            await self.production._checkpoint("unit-poll-batch")

    async def test_service_shutdown_still_stops_checkpoint(self):
        self.production.closing = True
        with self.assertRaises(ProductionStopped):
            await self.production._checkpoint("unit-poll-batch")

    async def test_missing_batch_preserves_find_404_before_cancel_lookup(self):
        with self.assertRaises(HTTPException) as caught:
            await self.production._checkpoint("unit-missing-batch")
        self.assertEqual(caught.exception.status_code, 404)
        self.assertEqual(caught.exception.detail, "指定记录不存在")


if __name__ == "__main__":
    unittest.main()
