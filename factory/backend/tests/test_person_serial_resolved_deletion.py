import asyncio
import copy
from types import SimpleNamespace
import unittest

from fastapi import HTTPException

from app.integrations.asset_registry import file_hash
from app.integrations.production_service import ProductionService, _resolved_adoption_run
import test_runtime_adoption_canonical as fixtures


class SnapshotRepository:
    def __init__(self, state):
        self.saved = copy.deepcopy(state)

    def state(self):
        return copy.deepcopy(self.saved)

    def mutate(self, change):
        candidate = self.state()
        change(candidate)
        self.saved = candidate


class PersonSerialResolvedDeletionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        fixture = fixtures.CanonicalRuntimeAdoptionTests('runTest')
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        self.root = fixture.root
        state = fixture.state
        self.task_id = fixture.task['id']
        self.original_run = copy.deepcopy(state['runs'][0])
        self.group = fixture.task['context']['person_serial_queues'][0]
        self.group.update(status='ACTIVE', cursor=0, items=self.group['items'][:1], completed=[])
        self.batch = state['batches'][0]
        self.batch.update(status='COMPLETED_WITH_ERRORS', active_task_id=None)
        self.batch['items'][0].update(status='FAILED', stage='compose')
        fixture.task.update(status='FAILED', current_stage='compose')
        fixture.task['context']['production']['batch_id'] = self.batch['id']
        self.service = ProductionService.__new__(ProductionService)
        self.service.settings = SimpleNamespace(storage_root=self.root)
        self.service.repository = self.repository = SnapshotRepository(state)
        self.service.start_lock = asyncio.Lock()
        self.service.ai_person_handoff_lock = asyncio.Lock()
        self.assertTrue(_resolved_adoption_run(state, self.original_run, self.root))

    async def test_cancel_accepts_exact_reconciled_history_and_preserves_media_and_raw_runs(self):
        before = self.repository.state()
        result = await self.service.cancel_person_serial_queue(self.group['id'])
        self.assertEqual(result['status'], 'CANCELLED')
        after = self.repository.state()
        for key in ('runs', 'assets', 'batches', 'reviews'):
            self.assertEqual(after[key], before[key])
        self.assertEqual(after['tasks'][0]['status'], 'FAILED')
        self.assertEqual(after['audits'][-1]['action'], 'production.person_serial_cancelled')

    async def test_cancel_still_blocks_another_unknown_or_tampered_proof(self):
        before = self.repository.state()
        foreign = {**self.original_run, 'id': 'different-original-run'}
        self.repository.mutate(lambda state: state['runs'].append(foreign))
        with self.assertRaises(HTTPException) as refused:
            await self.service.cancel_person_serial_queue(self.group['id'])
        self.assertIn('PERSON_SERIAL_UNKNOWN_OR_RUNNING', refused.exception.detail)
        self.assertEqual(self.service.person_serial_status()['status'], 'ACTIVE')
        self.repository.saved = before
        self.repository.mutate(lambda state: state['reviews'][0].update(status='rejected'))
        with self.assertRaises(HTTPException) as refused:
            await self.service.cancel_person_serial_queue(self.group['id'])
        self.assertIn('PERSON_SERIAL_UNKNOWN_OR_RUNNING', refused.exception.detail)

    async def test_completed_twenty_reconcile_old_history_at_live_batch_boundary(self):
        evidence = []
        background_path = self.root / 'serial-background.png'
        composition_path = self.root / 'serial-composition.mp4'
        background_path.write_bytes(b'test background')
        composition_path.write_bytes(b'test composition')

        def prepare(state):
            batch = state['batches'][0]
            batch.update(status='RUNNING', active_task_id=self.task_id)
            batch['items'][0].update(status='RUNNING')
            state['tasks'][0].update(status='RUNNING')
            for ordinal in range(1, 21):
                prompt_id = f'prompt-{ordinal}'
                if ordinal != 9:
                    state['prompts'].append({'id': prompt_id, 'ordinal': ordinal, 'task_id': self.task_id, 'status': 'READY'})
                row = {'ordinal': ordinal, 'prompt_id': prompt_id}
                for kind, label, path in (('background', 'background', background_path), ('compose', 'composition', composition_path)):
                    if kind == 'background' and ordinal == 9:
                        asset = next(asset for asset in state['assets'] if asset['id'] == 'adopted')
                    else:
                        asset = {'id': f'{label}-{ordinal}', 'task_id': self.task_id, 'type': kind,
                                 'sha256': file_hash(path), 'storage_path': str(path),
                                 'legacy_reference': {'prompt_id': prompt_id}}
                        state['assets'].append(asset)
                    row[f'{label}_id'] = asset['id']
                    row[f'{label}_sha256'] = asset['sha256']
                evidence.append(row)

        self.repository.mutate(prepare)
        self.service._asset = lambda task_id, kind, prompt_id, **_: next((asset for asset in self.repository.state()['assets']
            if asset['task_id'] == task_id and asset['type'] == kind and asset.get('legacy_reference', {}).get('prompt_id') == prompt_id), None)
        self.service._first_review_approved = lambda *_: True
        guard = self.service._serial_guard
        self.service._serial_guard = lambda state, task_ids: guard(state, task_ids, verify_media=False)
        person = next(asset for asset in self.repository.state()['assets'] if asset['id'] == 'person')
        self.service._serial_complete(self.task_id, person, evidence)
        after = self.repository.state()
        group = after['tasks'][0]['context']['person_serial_queues'][0]
        self.assertEqual(group['status'], 'COMPLETED')
        self.assertEqual(group['completed'][0]['assets'], evidence)
        self.assertEqual(after['batches'][0]['status'], 'COMPLETED_WITH_ERRORS')
        self.assertEqual(after['tasks'][0]['status'], 'WAITING_REVIEW')
        self.assertEqual(after['runs'], [self.original_run])
