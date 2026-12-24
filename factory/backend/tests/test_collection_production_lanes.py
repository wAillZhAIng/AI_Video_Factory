"""A finished source leaves collection ownership before downstream admission."""
import copy
import threading
import unittest
from unittest.mock import AsyncMock, Mock

from app.integrations.production_service import ProductionService
from app.integrations.source_queue_guards import SourceQueueGuards
from test_real_review import MemoryRepository


class CollectionLaneTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.batch = {'id': 'batch', 'status': 'RUNNING', 'active_task_id': 'source',
                      'task_ids': ['source', 'next'], 'summary': {'lane': 'collector'},
                      'items': [{'task_id': 'source', 'status': 'RUNNING', 'stage': 'collector'},
                                {'task_id': 'next', 'status': 'QUEUED', 'stage': 'collector'}]}
        self.repository = MemoryRepository({'batches': [self.batch], 'tasks': [
            {'id': 'source', 'status': 'COLLECTED', 'current_stage': 'collector'}]})
        self.production = object.__new__(ProductionService)
        self.production.repository = self.repository
        self.production._history_disabled = Mock(return_value=False)
        self.production._summary = Mock(return_value={})

    def test_release_finished_source_while_next_collection_is_queued(self):
        self.production._item_update('batch', 'source', 'COLLECTED', 'cutout')
        batch = self.repository.state()['batches'][0]
        self.assertIsNone(batch['active_task_id'])
        self.assertFalse(SourceQueueGuards.batch_busy_for_task(batch, 'source'))
        self.assertTrue(SourceQueueGuards.batch_busy_for_task(batch, 'next'))
        self.assertEqual(batch['status'], 'RUNNING')
        self.assertEqual(batch['summary']['lane'], 'collector')

    def test_active_collection_and_unmarked_production_still_block(self):
        self.assertTrue(SourceQueueGuards.batch_busy_for_task(self.batch, 'source'))
        batch = copy.deepcopy(self.batch)
        batch.update(active_task_id='next', summary={'lane': 'production'})
        batch['items'][0].update(status='WAITING_REVIEW', stage='cutout')
        self.assertTrue(SourceQueueGuards.batch_busy_for_task(batch, 'source'))

    async def test_runner_hands_off_after_releasing_source(self):
        self.repository.execution_disabled = Mock(return_value=False)
        self.production.cancels = {'batch': threading.Event()}
        self.production._checkpoint = AsyncMock()
        self.production._task_checkpoint = AsyncMock()
        self.production._task = AsyncMock()
        self.production.event = AsyncMock()
        self.production._batch_update = Mock()
        self.production.summary = Mock(return_value={})
        self.production._resume_pending_external_recoveries = AsyncMock()
        self.production.resume_person_serial_queue = AsyncMock()
        # The next source remains owned by collection while handoff executes.
        def claim(batch_id):
            if not hasattr(self, 'claimed'):
                self.claimed = True
                return 'source'
            self.repository.mutate(lambda state: state['batches'][0]['items'][1].update(status='COLLECTED'))
            return None
        self.production._claim_next = claim
        async def handoff(task_id):
            batch = self.repository.state()['batches'][0]
            self.assertFalse(SourceQueueGuards.batch_busy_for_task(batch, task_id))
            self.assertTrue(SourceQueueGuards.batch_busy_for_task(batch, 'next'))
        self.production.collector = Mock(_auto_handoff_source=AsyncMock(side_effect=handoff))
        await self.production.run('batch')
        self.production.collector._auto_handoff_source.assert_awaited_once_with('source')

    async def test_failed_collector_releases_slot_and_runs_next_without_touching_composition(self):
        def prepare(state):
            state['tasks'].append({'id': 'next', 'status': 'QUEUED', 'current_stage': 'collector'})
            state['batches'].append({'id': 'composition', 'status': 'RUNNING',
                'active_task_id': 'person', 'summary': {'lane': 'production'}})
        self.repository.mutate(prepare)
        self.repository.execution_disabled = Mock(return_value=False)
        self.production.closing = False
        self.production.cancels = {'batch': threading.Event()}
        self.production._checkpoint = AsyncMock()
        self.production._task_checkpoint = AsyncMock()
        self.production.event = AsyncMock()
        self.production.summary = Mock(return_value={})
        self.production._resume_pending_external_recoveries = AsyncMock()
        self.production.resume_person_serial_queue = AsyncMock()
        self.production.collector = Mock(_auto_handoff_source=AsyncMock())
        self.repository.mutate(lambda state: state['batches'][0]['items'][0].update(status='QUEUED'))
        visited = []
        async def execute(batch_id, task_id):
            visited.append(task_id)
            status = 'FAILED' if task_id == 'source' else 'REJECTED'
            self.repository.mutate(lambda state: next(row for row in state['tasks'] if row['id'] == task_id).update(status=status))
        self.production._task = execute
        await self.production.run('batch')
        state = self.repository.state()
        self.assertEqual(visited, ['source', 'next'])
        self.assertEqual(state['batches'][0]['status'], 'COMPLETED_WITH_ERRORS')
        self.assertIsNone(state['batches'][0]['active_task_id'])
        self.assertEqual(state['batches'][1]['status'], 'RUNNING')
        self.assertEqual(state['batches'][1]['active_task_id'], 'person')
