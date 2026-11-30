"""Real SQLite: scoped recovery preserves paused batches and unknown requests."""
import copy
import hashlib
import json
from pathlib import Path
import unittest
from fastapi import HTTPException
from fastapi import FastAPI
from fastapi.testclient import TestClient
from app.domain import find, now
from app.integrations.production_routes import create_production_router
from test_background_wait_repair_sqlite import BackgroundWaitRepairSQLiteTests


class CurrentBackgroundRecoveryTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp=BackgroundWaitRepairSQLiteTests.asyncSetUp
    write_receipt=BackgroundWaitRepairSQLiteTests.write_receipt

    def cache(self):
        task=find(self.repo.state(),'tasks',self.task_id)
        context={'task_id':self.task_id,'context_id':'unit-context','country':task['country'],
            'keyword':task['keyword'],'product_id':task['product_id']}
        self.repo.mutate(lambda s:find(s,'tasks',self.task_id)['context'].update(task_context=context))
        source=self.root/'real-source-fixture.mp4';image=self.root/'real-image-fixture.png'
        source.write_bytes(b'unit-only-source');image.write_bytes(b'unit-only-reference')
        full={**context,'source_video':str(source),'product_images':[str(image)]}
        (self.directory/'context.json').write_text(json.dumps(full))
        identity={**context,'source_sha256':hashlib.sha256(source.read_bytes()).hexdigest(),
            'reference_sha256':[hashlib.sha256(image.read_bytes()).hexdigest()]}
        cache=self.directory.parent.parent/'cache'/'fixture-identity'
        (cache/'records').mkdir(parents=True)
        jobs=[{'id':f'BG{n:02d}','prompt':f'UNIT_ONLY scene {n}','negative_prompt':'UNIT_ONLY exclusion'} for n in range(1,21)]
        for job in jobs:
            (cache/'records'/(job['id']+'.json')).write_text(json.dumps({**context,**job,'status':'READY','cache_identity':cache.name}))
        (cache/'prompts.json').write_text(json.dumps({'method':'vision_api','identity':identity,'jobs':jobs}))
        (cache/'prompt_request.json').write_text(json.dumps({'identity':identity,'status':'response_saved'}))
        (cache/'prompt_response.json').write_text(json.dumps({'identity':identity,'response':{'choices':[{'message':{'content':'UNIT_ONLY'}}]}}))
        self.repo.mutate(lambda s:s['batches'].append({'id':'paused-original','status':'PAUSED','task_ids':[self.task_id],
            'items':[{'task_id':self.task_id,'status':'WAITING_MANUAL','stage':'prompt'}],
            'active_task_id':None,'summary':{},'created_at':now(),'updated_at':now()}))
        return cache

    async def test_scoped_button_recovers_twenty_records_without_resume_or_request(self):
        self.cache();before=self.repo.state()
        result=await self.service.recover_current_background(self.task_id)
        after=self.repo.state()
        self.assertEqual(result['registered_prompts'],20)
        self.assertEqual(result['paid_requests'],0)
        self.assertFalse(result['accepted']);self.assertFalse(result['batch_resumed'])
        self.assertEqual(after['batches'],before['batches']);self.assertEqual(after['runs'],before['runs'])
        self.assertEqual(len(after['prompts'])-len(before['prompts']),20)
        again=await self.service.recover_current_background(self.task_id)
        self.assertEqual(again['added_prompts'],0)
        self.service.start.assert_not_awaited();self.service.continue_task.assert_not_awaited()

    async def test_unknown_record_is_preserved_exactly_while_saved_result_is_registered(self):
        self.cache()
        self.repo.mutate(lambda s:s['runs'].append({'id':'unknown-live-history','task_id':self.task_id,'stage':'prompt',
            'provider':'LegacyPromptAdapter','status':'failed','progress':0,'logs':['must preserve'],'created_at':now(),'error_code':'UNKNOWN_EXTERNAL_REQUEST'}))
        before=copy.deepcopy(self.repo.state()['runs'])
        result=await self.service.recover_current_background(self.task_id)
        self.assertEqual(result['reason'],'UNKNOWN_EXTERNAL_REQUEST')
        self.assertEqual(result['registered_prompts'],20)
        self.assertEqual(before,self.repo.state()['runs'])

    async def test_foreign_record_cannot_be_registered(self):
        cache=self.cache();p=cache/'records/BG03.json';r=json.loads(p.read_text());r['task_id']='foreign';p.write_text(json.dumps(r))
        result=await self.service.recover_current_background(self.task_id)
        self.assertEqual(result['registered_prompts'],0)

    async def test_changed_source_is_not_treated_as_saved_prompt_evidence(self):
        self.cache();(self.root/'real-source-fixture.mp4').write_bytes(b'changed-source')
        result=await self.service.recover_current_background(self.task_id)
        self.assertEqual(result['registered_prompts'],0)

    async def test_live_worker_is_not_overwritten(self):
        self.cache();self.repo.mutate(lambda s:find(s,'runs',self.run_id).update(status='running'))
        before=self.repo.state()
        result=await self.service.recover_current_background(self.task_id)
        self.assertEqual(result['status'],'RUNNING');self.assertEqual(before,self.repo.state())

    async def test_stopped_task_and_person_review_cannot_be_reset(self):
        self.cache()
        for status,stage in [('CANCELLED','prompt'),('WAITING_REVIEW','review')]:
            self.repo.mutate(lambda s:find(s,'tasks',self.task_id).update(status=status,current_stage=stage))
            before=self.repo.state()
            with self.assertRaises(HTTPException):await self.service.recover_current_background(self.task_id)
            self.assertEqual(before,self.repo.state())

    async def test_real_http_entry_does_not_launch_a_batch(self):
        self.cache();app=FastAPI();app.include_router(create_production_router(self.service))
        with TestClient(app) as client:
            response=client.post('/api/production/recover-current',params={'task_id':self.task_id})
        self.assertEqual(response.status_code,200)
        self.assertFalse(response.json()['batch_resumed'])
        self.assertEqual(response.json()['registered_prompts'],20)
        self.service.start.assert_not_awaited();self.service.continue_task.assert_not_awaited()
