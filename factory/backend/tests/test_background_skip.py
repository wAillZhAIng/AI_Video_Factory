"""One-click skip tests: no external requests and no production database writes."""
import copy
import sqlite3
import json
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

from fastapi import HTTPException

from app.integrations import factory_shadowbot_chatgpt as desktop
from app.integrations.background_download_repair import bound_download_proof
from app.integrations.production_service import ProductionService, _serial_run_has_unresolved_external_result
from app.integrations.shadowbot_runtime_repair import unresolved_business_tickets
from app.integrations.source_review import SourceWatermarkReview
import test_late_bound_download as fixtures
from test_real_review import MemoryRepository


class BackgroundSkipTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.case=fixtures.LateBoundOriginalBatchTests('runTest')
        await self.case.asyncSetUp()
        self.addCleanup(self.case.fixture.doCleanups)
        p=self.case.production
        self.production=p
        self.repository=p.repository
        self.directory=self.case.fixture.directory
        self.task_id=self.case.task_id
        self.run_id=self.case.state['runs'][0]['id']
        self.storage=self.case.fixture.fixture.storage
        response=self.directory/'rpa_response.json'
        response.write_bytes(response.read_bytes())
        p._videofusion_auto_composition_policy=Mock(return_value=True)
        p._uses_videofusion_policy=Mock(return_value=True)
        def seed(state):
            prod=state['tasks'][0]['context']['production']
            prod.update(automatic=True,active_prompt_id='prompt-unit',
                        results={'background:prompt-unit':{'run_id':self.run_id}})
        self.repository.mutate(seed)

    def plan(self):
        state=self.repository.state()
        return self.production._background_skip_plan(state,state['tasks'][0])

    async def test_click_preserves_failure_and_requeues_same_batch_once(self):
        initial=self.repository.state()
        plan=self.plan()
        self.assertEqual(plan['action'],'SKIP_INTERRUPTED_BACKGROUND')
        self.assertIn('BG02',plan['message']); self.assertIn('BG03',plan['message'])
        self.assertEqual(initial,self.repository.state())
        before=(self.directory/'rpa_response.json').read_bytes()
        outcome=await self.production._skip_interrupted_background(self.task_id,plan)
        self.assertEqual(outcome['batch_id'],'original-batch')
        result=self.repository.state()
        self.assertEqual(result['runs'],initial['runs'])
        self.assertEqual((self.directory/'rpa_response.json').read_bytes(),before)
        self.assertEqual(result['batches'][1],initial['batches'][1])
        self.assertEqual(result['batches'][0]['items'][0]['status'],'QUEUED')
        self.assertFalse(_serial_run_has_unresolved_external_result(result,result['runs'][0],self.storage))
        with self.assertRaises(HTTPException):
            await self.production._skip_interrupted_background(self.task_id,plan)
        self.assertEqual(result,self.repository.state())

    async def test_active_worker_or_unfinished_recovery_cannot_be_skipped(self):
        initial=self.repository.state()
        self.repository.mutate(lambda s:s['runs'][0].update(status='running'))
        self.assertIsNone(self.plan())
        self.repository.value=initial
        self.assertIsNotNone(self.plan())
        # A newer claim means the old failed response does not settle it.
        claim=self.case.fixture.queue/(self.case.fixture.request['execution_id']+'.download-recovery-'+desktop.HANDLER_FINGERPRINT+'.claim.json')
        claim.write_bytes(self.case.fixture.recovery_claim.read_bytes())
        self.assertIsNone(self.plan())

    async def test_source_review_uses_exact_skip_and_still_blocks_unknown_results(self):
        class SourceOriginReached(Exception):
            pass

        source_review = SourceWatermarkReview(self.repository, self.production.settings,
            Mock(_verified_source_origin=Mock(side_effect=SourceOriginReached)), vidbee=object())
        before = self.repository.state()
        with self.assertRaisesRegex(HTTPException, 'UNKNOWN_EXTERNAL_REQUEST'):
            source_review.evidence(self.task_id, allow_active=True)
        await self.production._skip_interrupted_background(self.task_id, self.plan())
        with self.assertRaises(SourceOriginReached):
            source_review.evidence(self.task_id, allow_active=True)
        state = self.repository.state()
        self.assertEqual(state['runs'], before['runs'])
        self.assertIsNone(bound_download_proof(self.production.settings, state, state['tasks'][0], state['runs'][0]))

        self.repository.mutate(lambda s: s['runs'].append({**s['runs'][0], 'id': 'another-unknown'}))
        with self.assertRaisesRegex(HTTPException, 'UNKNOWN_EXTERNAL_REQUEST'):
            source_review.evidence(self.task_id, allow_active=True)
        self.repository.value = state
        (self.directory/'rpa_response.json').write_text('{}')
        with self.assertRaisesRegex(HTTPException, 'UNKNOWN_EXTERNAL_REQUEST'):
            source_review.evidence(self.task_id, allow_active=True)

    async def test_resume_existing_skip_requeues_original_batch_and_retires_stale_download_intent(self):
        await self.production._skip_interrupted_background(self.task_id, self.plan())

        def stall(state):
            task = state['tasks'][0]
            task.update(status='WAITING_REVIEW', current_stage='person')
            task['context']['production'].update(
                waiting={'reason':'VIDEOFUSION_SOURCE_NOT_VERIFIED', 'stage':'person'},
                bound_download_recovery={'status':'PENDING', 'run_id':self.run_id})
            state['batches'][0].update(status='COMPLETED_WITH_ERRORS')
            state['batches'][0]['items'][0].update(status='WAITING_REVIEW', stage='person')

        self.repository.mutate(stall)
        snapshot = self.repository.state()
        plan = self.production._background_skip_plan(snapshot, snapshot['tasks'][0], resume=True)
        self.assertEqual(plan['action'], 'RESUME_SKIPPED_BACKGROUND')
        result = await self.production._skip_interrupted_background(self.task_id, plan)
        self.assertEqual(result['batch_id'], 'original-batch')
        state = self.repository.state()
        production = state['tasks'][0]['context']['production']
        self.assertEqual(production['background_skips'], snapshot['tasks'][0]['context']['production']['background_skips'])
        self.assertEqual(production['bound_download_recovery']['status'], 'SKIPPED')
        self.assertEqual(state['runs'], snapshot['runs'])
        self.assertEqual(state['batches'][0]['items'][0]['status'], 'QUEUED')
        with self.assertRaisesRegex(HTTPException, 'BACKGROUND_SKIP_STATE_CHANGED'):
            await self.production._skip_interrupted_background(self.task_id, plan)

    async def test_same_ticket_is_fenced_in_worker_and_global_gate_after_skip(self):
        outcome=await self.production._skip_interrupted_background(self.task_id,self.plan())
        self.assertTrue(outcome['accepted'])
        state=self.repository.state()
        db=self.storage.parent/'skip.sqlite'
        with sqlite3.connect(db) as conn:
            conn.executescript("create table tasks (id text, context text); create table audit_logs (task_id text, entity_id text, action text); create table processing_runs (id text, task_id text, provider text, stage text, status text);")
            conn.execute("insert into tasks values (?,?)",(self.task_id,json.dumps(state['tasks'][0]['context'])))
            for a in state['audits']:
                conn.execute("insert into audit_logs values (?,?,?)",(a.get('task_id'),a.get('entity_id'),a.get('action')))
            r=state['runs'][0]
            conn.execute("insert into processing_runs values (?,?,?,?,?)",(r['id'],r['task_id'],r['provider'],r['stage'],r['status']))
        with patch.object(desktop,'rpa_database_path',return_value=db):
            self.assertIsNone(unresolved_business_tickets(self.storage))
            self.assertEqual(desktop.main({'request_path':str(self.case.fixture.request_path)})['status'],'skipped')
            self.assertFalse(desktop.next_request(str(self.case.fixture.queue)))
            (self.directory/'rpa_response.json').write_text('{}')
            self.assertEqual(unresolved_business_tickets(self.storage),'RPA_BUSINESS_REQUEST_UNCONFIRMED')


class BackgroundSkipPipelineTests(unittest.IsolatedAsyncioTestCase):
    async def test_pipeline_does_not_ship_skipped_first_or_last_and_composes_next(self):
        svc=ProductionService.__new__(ProductionService)
        prompts=[{'id':f'p{i}','ordinal':i,'status':'READY','prompt':'p','negative_prompt':'n','scene_type':'s'} for i in range(1,21)]
        skips={f'p{i}':{'ordinal':i,'batch_id':'batch','person_asset_id':'person'} for i in (1,3,20)}
        task={'id':'task','status':'COMPLETED','context':{'production':{'videofusion_policy':{'source_asset_id':'source'},'background_skips':skips}}}
        svc.repository=MemoryRepository({'tasks':[copy.deepcopy(task)]})
        svc._uses_videofusion_policy=Mock(return_value=True)
        svc._videofusion_auto_composition_policy=Mock(return_value=True)
        svc._person_review_approved=Mock(return_value=True)
        svc._resolved_person_quality=Mock(return_value={'status':'PASS'})
        svc._videofusion_person_quality_accepted=Mock(return_value=True)
        svc._first_composition_checkpoint=Mock()
        svc._videofusion_first_composition_verified=Mock(return_value=True)
        svc._verified_composition_manifest=Mock(return_value='verified')
        svc._task_checkpoint=AsyncMock()
        svc._repair_rpa_dependency=AsyncMock(return_value=None)
        svc._serial_complete=Mock()
        svc._prompts_for_context=Mock(return_value=prompts)
        made=set()
        async def record(batch,task,stage,context,prompt=None):
            made.add((stage,prompt['id']))
            return {'status':'READY'}
        svc._video_stage=AsyncMock(side_effect=record)
        svc._asset=lambda task,stage,prompt,**kw: {'id':f'{stage}-{prompt}','sha256':'hash'} if (stage,prompt) in made else None
        await svc._post_person_pipeline('batch',task,{'id':'source'},{'id':'person'},{})
        expected=[i for i in range(1,21) if i not in (1,3,20)]
        self.assertEqual([c.kwargs['prompt']['ordinal'] for c in svc._video_stage.call_args_list if c.args[2]=='background'],expected)
        self.assertEqual([c.kwargs['prompt']['ordinal'] for c in svc._video_stage.call_args_list if c.args[2]=='compose'],expected)
        self.assertEqual(svc._first_composition_checkpoint.call_args.args[4]['id'],'compose-p2')
        self.assertEqual(svc._serial_complete.call_args.kwargs['skipped_ordinals'],(1,3,20))
