"""Queue receipts precede work; cancellation cannot orphan a committed queue."""
import asyncio
import threading
from unittest.mock import AsyncMock
from test_person_serial_queue import PersonSerialQueueTests

class PersonSerialAsyncReceiptTests(PersonSerialQueueTests):
    async def test_receipt_returns_while_resume_is_blocked(self):
        entered, release = asyncio.Event(), asyncio.Event()
        async def slow_resume(*, expected_queue_id=None):
            entered.set()
            await release.wait()
        self.production.resume_person_serial_queue = AsyncMock(side_effect=slow_resume)
        try:
            result = await asyncio.wait_for(self.register(), 5)
            self.assertTrue(result['accepted'])
            self.assertEqual(result['status'], 'ACTIVE')
            self.assertEqual(result['task_ids'], [self.first, self.second])
            await asyncio.wait_for(entered.wait(), 2)
            self.assertFalse(release.is_set())
            self.assertEqual(self.production.person_serial_status()['queue_id'], result['queue_id'])
            await self.register()
            self.assertEqual(self.production.resume_person_serial_queue.await_count, 1)
        finally:
            release.set()
            await asyncio.sleep(0)

    async def test_disconnect_during_commit_wakes_persisted_queue(self):
        started, release = threading.Event(), threading.Event()
        original = self.production.repository.mutate
        def slow_commit(fn, *args, **kwargs):
            started.set()
            if not release.wait(10): raise RuntimeError('test release timed out')
            return original(fn, *args, **kwargs)
        self.production.repository.mutate = slow_commit
        self.production.resume_person_serial_queue = AsyncMock()
        task = asyncio.create_task(self.register())
        try:
            self.assertTrue(await asyncio.to_thread(started.wait, 5))
            task.cancel()
            with self.assertRaises(asyncio.CancelledError): await task
        finally:
            release.set()
        for _ in range(100):
            await asyncio.sleep(.05)
            if self.production.resume_person_serial_queue.await_count: break
        self.assertEqual(self.production.resume_person_serial_queue.await_count, 1)
        self.assertEqual(self.production.person_serial_status()['status'], 'ACTIVE')

    async def test_cancelled_queue_wake_does_not_discard_new_queue_wake(self):
        entered, release, second_wake = asyncio.Event(), asyncio.Event(), asyncio.Event()
        seen = []
        async def blocked_resume(*, expected_queue_id=None):
            seen.append(expected_queue_id)
            if len(seen) == 1:
                entered.set()
                await release.wait()
            else:
                second_wake.set()
        self.production.resume_person_serial_queue = AsyncMock(side_effect=blocked_resume)
        try:
            first = await asyncio.wait_for(self.register(), 5)
            await asyncio.wait_for(entered.wait(), 2)
            cancelled = await self.production.cancel_person_serial_queue(first['queue_id'])
            self.assertEqual(cancelled['status'], 'CANCELLED')
            second = await self.production.start_person_serial_queue([self.second,self.first], '22222222-2222-4222-8222-222222222222')
            self.assertNotEqual(first['queue_id'], second['queue_id'])
            self.assertEqual(second['status'], 'ACTIVE')
            self.assertFalse(second_wake.is_set())
            release.set()
            await asyncio.wait_for(second_wake.wait(), 2)
            self.assertEqual(seen, [first['queue_id'],second['queue_id']])
            self.assertEqual(self.production.person_serial_status()['queue_id'], second['queue_id'])
            # Exercise the real entrypoint too: a late wake for A must not
            # dispatch any work from the currently active queue B.
            from types import MethodType
            from app.integrations.production_service import ProductionService
            self.production.resume_person_serial_queue=MethodType(ProductionService.resume_person_serial_queue,self.production)
            self.production.start_from_person_asset=AsyncMock()
            self.production.queue_ai_person_handoff=AsyncMock()
            await self.production.resume_person_serial_queue(expected_queue_id=first['queue_id'])
            self.production.start_from_person_asset.assert_not_awaited()
            self.production.queue_ai_person_handoff.assert_not_awaited()
        finally:
            release.set()
