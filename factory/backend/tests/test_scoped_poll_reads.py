"""Real SQLite large-history/read-lock/API concurrency; no workers or models."""
import asyncio
import copy
import json
import threading
import time
import unittest
from unittest.mock import patch

import httpx
from sqlalchemy import event, update
from sqlalchemy.orm import Session
from app import models as m
from unittest.mock import AsyncMock
from app.domain import now
from tests.test_asset_registry_routes import AssetRegistryRouteTests


class ScopedPollReadTests(unittest.TestCase):
    def setUp(self):
        self.fixture=AssetRegistryRouteTests();self.fixture.setUp();self.addCleanup(self.fixture.tearDown)
        self.app=self.fixture.app;self.repo=self.app.state.repository;self.client=self.fixture.client
        self.task_id='unit-assets-task'

    def test_task_context_and_quality_match_full_projection_in_all_scopes(self):
        def add(state):
            task=next(row for row in state['tasks']if row['id']==self.task_id)
            other={**copy.deepcopy(task),'id':'unit-other-integration'};state['tasks'].append(other)
            for asset in ('unit-person','unit-source'):
                state['quality_assessments'].append({'id':'unit-q-'+asset,'task_id':self.task_id,'asset_id':asset,
                    'processing_run_id':'unit-person-run','status':'FAIL','quality_score':72.,'metrics':{'evidence':'retained'},
                    'issue_segments':[{'issue':'UNIT_REAL_FAILURE'}],'fingerprint':'unit','created_at':now()})
            for identifier,ids in [('unit-batch-one',[self.task_id]),('unit-batch-multi',[self.task_id,other['id']]),('unit-batch-mock',[self.task_id,state['tasks'][0]['id']])]:
                state['batches'].append({'id':identifier,'status':'PAUSED','task_ids':ids,'items':[],
                    'active_task_id':None,'summary':{},'created_at':now(),'updated_at':now()})
        self.repo.mutate(add)
        for scope in ('raw','production','history','technical'):
            full=self.repo.state(scope=scope);actual=self.repo.read_task_context(self.task_id,scope=scope)
            for key in ('tasks','stages','assets','prompts','runs','errors','audits','reviews','quality_assessments'):
                expected=[row for row in full[key]if row.get('task_id',row['id'])==self.task_id]
                self.assertEqual(actual[key],expected,(scope,key))
            self.assertEqual(actual['batches'],[row for row in full['batches']if self.task_id in row['task_ids']])
            self.assertEqual(self.repo.read_quality(task_id=self.task_id,scope=scope),
                [row for row in full['quality_assessments']if row['task_id']==self.task_id])
            self.assertEqual(self.repo.read_quality(scope=scope),full['quality_assessments'])
        self.assertEqual(self.client.get('/api/tasks/no-such').status_code,404)
        self.assertEqual(self.client.get('/api/tasks/tsk-1001').status_code,404)

    def test_row_reads_do_not_wait_on_whole_state_lock_and_return_detached_records(self):
        held=threading.Event();release=threading.Event()
        def holder():
            with self.repo.lock:held.set();release.wait(5)
        thread=threading.Thread(target=holder);thread.start();self.assertTrue(held.wait(1))
        try:
            started=time.monotonic()
            task=self.repo.read_task(self.task_id);asset=self.repo.read_asset('unit-person');run=self.repo.read_run('unit-person-run')
            self.assertLess(time.monotonic()-started,.5)
            self.assertEqual(task['id'],self.task_id);self.assertEqual(asset['task_id'],self.task_id);self.assertEqual(run['task_id'],self.task_id)
            task['context']['local-only']='not-saved';self.assertNotIn('local-only',self.repo.read_task(self.task_id)['context'])
        finally:release.set();thread.join(1)

    def test_single_row_read_sees_committed_data_without_partial_writer_state(self):
        original=self.repo.read_task(self.task_id)['context']
        changed={**original,'committed-proof':'new evidence'}
        with self.repo.engine.begin()as connection:
            connection.execute(update(m.Task).where(m.Task.id==self.task_id).values(context=changed))
            self.assertEqual(self.repo.read_task(self.task_id)['context'],original)
        self.assertEqual(self.repo.read_task(self.task_id)['context'],changed)

    def test_async_readiness_task_validation_does_not_block_event_loop(self):
        original=self.repo.read_task
        def delayed(task_id):time.sleep(.15);return original(task_id)
        async def exercise():
            ticks=0;stop=asyncio.Event()
            async def heartbeat():
                nonlocal ticks
                while not stop.is_set():await asyncio.sleep(.01);ticks+=1
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app),base_url='http://unit')as client:
                beat=asyncio.create_task(heartbeat())
                try:
                    with patch.object(self.repo,'read_task',side_effect=delayed),patch.object(self.repo,'_read',side_effect=AssertionError('whole-state lookup forbidden')),patch.object(self.app.state.production.readiness,'check',new=AsyncMock(return_value={'status':'UNIT'})):
                        for path in ('/api/production/readiness','/api/collector/preflight'):
                            response=await client.get(path+'?task_id='+self.task_id);self.assertEqual(response.status_code,200,response.text)
                finally:stop.set();await beat
            self.assertGreaterEqual(ticks,10)
        asyncio.run(exercise())

    def test_queue_poll_reads_committed_snapshot_without_whole_state_lock(self):
        class BusyStateLock:
            def __enter__(self):
                raise AssertionError("queue polling must not wait behind whole-state history work")
            def __exit__(self, *args):
                return False
        with patch.object(self.repo, 'lock', BusyStateLock()):
            response = self.client.get('/api/production/queue')
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['concurrency'], 1)

    def test_task_quality_and_running_production_poll_never_load_whole_state(self):
        def running(state):
            next(row for row in state['runs']if row['id']=='unit-person-run').update(status='running',provider='VideoFusionStudio')
        self.repo.mutate(running)
        statements=[]
        def capture(_connection,_cursor,statement,_parameters,_context,_executemany):statements.append(statement)
        event.listen(self.repo.engine,'before_cursor_execute',capture);self.addCleanup(event.remove,self.repo.engine,'before_cursor_execute',capture)
        with patch.object(self.repo,'_read',side_effect=AssertionError('whole-state decode forbidden')):
            detail=self.client.get('/api/tasks/'+self.task_id);self.assertEqual(detail.status_code,200,detail.text)
            self.assertEqual(self.client.get('/api/quality?task_id='+self.task_id).status_code,200)
            plan=self.client.get('/api/production/repair-plan?task_id='+self.task_id)
            self.assertEqual(plan.status_code,200,plan.text);self.assertEqual(plan.json()['status'],'RUNNING')
            self.assertFalse(plan.json()['can_auto_repair'])
        self.assertTrue(any('WHERE tasks.id ='in s for s in statements))
        active=[s for s in statements if 'processing_runs.status IN' in s]
        self.assertEqual(len(active),1);self.assertNotIn('resource_info',active[0]);self.assertNotIn('logs',active[0])

    def test_large_history_parallel_poll_keeps_heartbeat_and_all_evidence(self):
        """A real >20MB DB fixture, 4 poll lanes, heartbeat, and no _read shortcut."""
        def large(state):
            target=next(row for row in state['tasks']if row['id']==self.task_id)
            target['context']['retained-large-history']={'value':'x'*6_000_000,'scope':'UNIT historical evidence, never deleted',
                'frames':[{'frame_index':i,'metrics':{'alpha_ratio':.01418,'bbox':[12,24,96,192]},'issues':['ALPHA_UNDERFLOW','SOURCE_HAND_ALPHA_LOW']}for i in range(12000)]}
            source_task=state['tasks'][0];source_run=state['runs'][0]
            for index in range(16):
                task=copy.deepcopy(source_task);task.update(id=f'unit-history-{index}',context={'history':'h'*512_000})
                state['tasks'].append(task)
                for j in range(4):
                    run=copy.deepcopy(source_run);run.update(id=f'unit-history-run-{index}-{j}',run_id=f'unit-history-run-{index}-{j}',task_id=task['id'],
                        status='failed',resource_info={'evidence':'r'*128_000})
                    state['runs'].append(run)
            next(row for row in state['runs']if row['id']=='unit-person-run').update(status='running',provider='VideoFusionStudio')
        self.repo.mutate(large)
        before=self.repo.read_task(self.task_id)['context']['retained-large-history']
        results={}
        async def exercise():
            gaps=[];last=time.monotonic();stop=asyncio.Event()
            async def beat():
                nonlocal last
                while not stop.is_set():
                    await asyncio.sleep(.01);current=time.monotonic();gaps.append(current-last);last=current
            paths=['/api/tasks/'+self.task_id,'/api/quality?task_id='+self.task_id,
                '/api/production/repair-plan?task_id='+self.task_id,'/api/production/queue']
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app),base_url='http://unit')as client:
                ticker=asyncio.create_task(beat())
                database_heartbeats=0
                async def db_heartbeat():
                    nonlocal database_heartbeats
                    while not stop.is_set():
                        await asyncio.to_thread(self.repo.update_processing_run_event,self.task_id,'unit-person-run',{'last_heartbeat':now()})
                        database_heartbeats+=1
                        await asyncio.sleep(.01)
                database_ticker=asyncio.create_task(db_heartbeat())
                async def lane(path):
                    for _ in range(2):
                        response=await client.get(path);self.assertEqual(response.status_code,200,response.text[:200])
                        results[path]=response.json()
                try:
                    with patch.object(self.repo,'_read',side_effect=AssertionError('unrelated whole-state history must not load')):
                        await asyncio.wait_for(asyncio.gather(*(lane(path)for path in paths)),timeout=12)
                finally:stop.set();await ticker;await database_ticker
            self.assertGreater(len(gaps),2);self.assertLess(max(gaps),1.0,('heartbeat gaps',gaps))
            self.assertGreaterEqual(database_heartbeats,1)
            self.assertIsNotNone(self.repo.read_run('unit-person-run')['last_heartbeat'])
            return {'maximum_heartbeat_gap_seconds':round(max(gaps),4),'heartbeat_ticks':len(gaps),'database_heartbeats':database_heartbeats,'parallel_poll_requests':8}
        timing=asyncio.run(exercise())
        self.assertEqual(results['/api/tasks/'+self.task_id]['task']['context']['retained-large-history'],before)
        self.assertEqual(results['/api/production/repair-plan?task_id='+self.task_id]['status'],'RUNNING')
        self.assertEqual(self.repo.read_task(self.task_id)['context']['retained-large-history'],before)
        print('LARGE_HISTORY_POLL',json.dumps(timing,sort_keys=True))


if __name__=='__main__':unittest.main()
