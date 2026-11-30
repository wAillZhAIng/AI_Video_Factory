import copy
import json
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from app.integrations.asset_registry import file_hash
import test_person_serial_resolved_deletion as fixtures


class PersonSerialFinalizationRecoveryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        fixture = fixtures.PersonSerialResolvedDeletionTests('runTest')
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        self.service, self.repository, self.task_id = fixture.service, fixture.repository, fixture.task_id
        self.queue_id = fixture.group['id']
        root = fixture.root
        state = self.repository.saved
        task = state['tasks'][0]
        task['context']['task_context'] = {'context_id': 'test-composition-context'}
        production = task['context']['production']
        group = task['context']['person_serial_queues'][0]
        member = group['items'][0]
        person = next(a for a in state['assets'] if a['id'] == member['person_asset_id'])
        person['probe_metadata'] = {'frame_count': 8}
        self.quality = {'id': 'saved-quality', 'fingerprint': 'fixture-quality', 'status': 'PASS',
                        'processing_run_id': 'quality-run'}
        state['quality_assessments'] = [self.quality]
        quality_path = root / 'quality-report.json'
        quality_path.write_text(json.dumps(self.quality))
        first = production['first_composition']
        first.update(quality_id=self.quality['id'], quality_fingerprint=self.quality['fingerprint'],
                     quality_report_path=str(quality_path), quality_report_sha256=file_hash(quality_path))

        last_run_id = 'last-successful-compose'
        state['runs'].append({'id': 'quality-run', 'task_id': self.task_id, 'stage': 'quality', 'status': 'success',
                             'created_at': '2030-01-01T01:00:00Z', 'finished_at': '2030-01-01T01:05:00Z'})
        state['runs'].append({'id': last_run_id, 'task_id': self.task_id, 'stage': 'compose', 'status': 'success',
            'created_at': '2030-01-01T02:00:00Z', 'finished_at': '2030-01-01T02:05:00Z'})
        state['errors'] = [{'id':'historic-finalization-error', 'task_id':self.task_id, 'stage':'compose',
            'provider':'FactoryProductionQueue', 'code':'PRODUCTION_ERROR', 'message':'UNKNOWN_EXTERNAL_RESULT',
            'created_at':'2030-01-01T02:06:00Z'}]
        state['batches'][0]['updated_at'] = '2030-01-01T02:07:00Z'
        production.update(active_run_id=last_run_id, active_prompt_id='prompt-20',
                          results={'compose:prompt-20': {'run_id': last_run_id, 'status': 'READY'}})

        for ordinal in range(1, 21):
            prompt_id = f'prompt-{ordinal}'
            if ordinal != 9:
                state['prompts'].append({'id':prompt_id, 'task_id':self.task_id, 'status':'READY', 'ordinal':ordinal})
            for kind, original in (('background', 'first-background'), ('compose', 'first-composition')):
                if ordinal == 9 and kind == 'background':
                    bg = next(a for a in state['assets'] if a['id'] == 'adopted')
                    continue
                path = root / f'{kind}-{ordinal}.media'
                if ordinal == 1:
                    # The canonical adoption verifier binds these exact two first assets and hashes.
                    asset = next(a for a in state['assets'] if a['id'] == original)
                    asset['storage_path'] = str(path)
                else:
                    path.write_bytes(f'{kind}-{ordinal}'.encode())
                    asset = {'id':f'{kind}-{ordinal}', 'task_id':self.task_id, 'type':kind, 'storage_path':str(path),
                             'sha256':file_hash(path)}
                    state['assets'].append(asset)
                asset['legacy_reference'] = {'prompt_id':prompt_id}
                if kind == 'background':
                    bg = asset
                    continue
                manifest_path = root / f'composition-{ordinal}.json'
                manifest_path.write_text(json.dumps({'schema':'factory.composition.v1', 'status':'READY',
                    'full_decode_verified':True, 'cutout_inference_executions':0, 'task_id':self.task_id,
                    'context_id':'test-composition-context', 'person_asset_id':person['id'], 'background_asset_id':bg['id'],
                    'rgb_sha256':member['rgb_sha256'], 'alpha_sha256':member['alpha_sha256'], 'source_sha256':member['source_sha256'],
                    'background_sha256':bg['sha256'], 'output_sha256':asset['sha256'],
                    'source_media':{'frame_count':8}, 'output_media':{'frame_count':8}}))
                asset['legacy_reference']['manifest_path'] = str(manifest_path)
                if ordinal == 1:
                    first['manifest_sha256'] = file_hash(manifest_path)
                else:
                    state['reviews'].append({'id':f'composition-review-{ordinal}', 'task_id':self.task_id,
                                              'asset_id':asset['id'], 'status':'pending'})
                if ordinal == 20:
                    asset['legacy_reference']['processing_run_id'] = last_run_id

        self.service.registry = SimpleNamespace(allowed_path=lambda value: Path(value).resolve())
        self.service.providers = {'compose':SimpleNamespace(assets=SimpleNamespace(implementation_fingerprint=lambda _: {}))}
        self.service._asset = lambda task_id, kind, prompt_id, *, state, **_: next((asset for asset in state['assets']
            if asset['task_id'] == task_id and asset['type'] == kind and asset.get('legacy_reference', {}).get('prompt_id') == prompt_id), None)
        self.service._resolved_person_quality = lambda *_: self.quality
        self.service._first_review_approved = lambda *_: True
        guard = self.service._serial_guard
        self.service._serial_guard = lambda state, task_ids: guard(state, task_ids, verify_media=False)
        # Canonical existing-image fixture keeps the same raw UNKNOWN receipt.
        # For this test, only synthesize first-media hash reads; other files use real bytes.
        first_paths = {next(a for a in state['assets'] if a['id'] == name)['storage_path']:
            next(a for a in state['assets'] if a['id'] == name)['sha256'] for name in ('first-background','first-composition')}
        hash_fixture = patch('app.integrations.production_service.file_hash', side_effect=lambda path:
            first_paths[str(path)] if str(path) in first_paths else file_hash(path))
        hash_fixture.start()
        self.addCleanup(hash_fixture.stop)
        self.service.launch = AsyncMock(side_effect=AssertionError('reconciliation must not launch'))
        self.service.start_from_person_asset = AsyncMock(side_effect=AssertionError('reconciliation must not dispatch'))
        self.last_manifest = root / 'composition-20.json'

    async def test_normal_resume_records_verified_terminal_tail_without_dispatch(self):
        before = self.repository.state()
        await self.service.resume_person_serial_queue(expected_queue_id=self.queue_id)
        after = self.repository.state()
        queue = after['tasks'][0]['context']['person_serial_queues'][0]
        self.assertEqual(queue['status'], 'COMPLETED')
        self.assertEqual(queue['cursor'], 1)
        self.assertEqual(queue['completed'][0]['recovered_finalization_error_id'], 'historic-finalization-error')
        self.assertEqual(len(queue['completed'][0]['assets']), 20)
        self.assertEqual(after['tasks'][0]['status'], 'WAITING_REVIEW')
        for key in ('runs', 'errors', 'assets', 'reviews'):
            self.assertEqual(before[key], after[key])
        self.service.launch.assert_not_awaited()
        self.service.start_from_person_asset.assert_not_awaited()
        self.assertFalse(await self.service._reconcile_serial_finalization(self.queue_id))

    async def test_rejects_tampered_composition_manifest(self):
        before = self.repository.state()
        self.last_manifest.write_text('{}')
        self.assertFalse(await self.service._reconcile_serial_finalization(self.queue_id))
        self.assertEqual(self.repository.state(), before)

    async def test_rechecks_files_at_commit(self):
        before = self.repository.state()
        original_mutate = self.repository.mutate

        def replace_at_commit(change):
            self.last_manifest.write_text('{}')
            return original_mutate(change)

        self.repository.mutate = replace_at_commit
        self.assertFalse(await self.service._reconcile_serial_finalization(self.queue_id))
        self.assertEqual(self.repository.state(), before)

    async def test_refuses_another_remaining_member_or_an_active_batch(self):
        original = self.repository.state()
        group = self.repository.saved['tasks'][0]['context']['person_serial_queues'][0]
        group['items'].append(copy.deepcopy(group['items'][0]))
        self.assertFalse(await self.service._reconcile_serial_finalization(self.queue_id))
        self.repository.saved = original
        self.repository.saved['batches'][0]['status'] = 'PAUSED'
        self.assertFalse(await self.service._reconcile_serial_finalization(self.queue_id))
        self.assertEqual(self.repository.saved['tasks'][0]['status'], 'FAILED')
