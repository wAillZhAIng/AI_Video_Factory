"""Serial-gate regressions: real SQLite and files, no external providers."""
import asyncio
import copy
import hashlib
import unittest
from unittest.mock import AsyncMock, patch
from fastapi import HTTPException
from test_ai_person_handoff import AIPersonHandoffTests


class PersonSerialQueueTests(AIPersonHandoffTests):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.first, self.second = self.task_id, 'serial-task-second'
        source, person = copy.deepcopy(self.source), copy.deepcopy(self.person)
        def prepare(s):
            first = next(t for t in s['tasks'] if t['id'] == self.first)
            first.update(status='COLLECTED', current_stage='person')
            first['context'].pop('source_watermark_reviews', None)
            first['context']['production']['current_person_asset_id'] = person['id']
            first['context']['production']['ai_person_handoff'] = {'status':'PENDING','run_id':'first-run',
                'person_asset_id':person['id'],'source_asset_id':source['id'],'source_sha256':source['sha256']}
            stored = next(a for a in s['assets'] if a['id'] == person['id'])
            stored['legacy_reference'].update(source_asset_id=source['id'],source_sha256=source['sha256'])
            second = copy.deepcopy(first); second['id'] = self.second
            second['context']['production']['current_person_asset_id'] = 'serial-person-second'
            second['context']['production']['ai_person_handoff'].update(run_id='second-run', person_asset_id='serial-person-second', source_asset_id='serial-source-second')
            src2=copy.deepcopy(source);src2.update(id='serial-source-second',task_id=self.second)
            p2=copy.deepcopy(stored);p2.update(id='serial-person-second',task_id=self.second)
            p2['legacy_reference']['source_asset_id']='serial-source-second'
            s['tasks'].append(second);s['assets'].extend([src2,p2]);s['settings']['production_policy']['auto_advance']=True
        self.media.repository.mutate(prepare)
        async def saved(task):
            wanted = 'serial-source-second' if task['id'] == self.second else source['id']
            return next(a for a in self.media.repository.state()['assets'] if a['id']==wanted), {}
        self.production._saved_context=AsyncMock(side_effect=saved)
        self.production._validate_ai_person_handoff=lambda state,tid,rid,pid,**kw: next(a for a in state['assets'] if a['id']==pid)
        self.production._alpha_available=lambda person: True
        self.production.resume_person_serial_queue=AsyncMock()

    async def register(self):
        return await self.production.start_person_serial_queue([self.first,self.second], "11111111-1111-4111-8111-111111111111")

    async def test_registration_order_duplicate_and_blockers(self):
        r=await self.register();self.assertEqual(r['status'],'ACTIVE');self.assertEqual(r['active_task_id'],self.first)
        self.assertEqual((await self.register())['queue_id'],r['queue_id'])
        state=self.media.repository.state();self.production._serial_guard(state,[self.first])
        for ids in ([self.second],['unrelated'],[self.first,self.second]):
            with self.assertRaises(HTTPException):self.production._serial_guard(state,ids)
        with self.assertRaises(HTTPException):await self.production.start_person_serial_queue([self.second,self.first], "22222222-2222-4222-8222-222222222222")
        self.assertEqual(len(next(t for t in state['tasks'] if t['id']==self.first)['context']['person_serial_queues']),1)

    async def test_watermark_unknown_and_user_pause_not_registered(self):
        def pending(s):next(t for t in s['tasks'] if t['id']==self.second)['context']['source_watermark_reviews']=[{'status':'pending','asset_id':'serial-source-second'}]
        self.media.repository.mutate(pending)
        with self.assertRaises(HTTPException):await self.register()
        self.assertEqual(self.production.person_serial_status()['status'],'NONE')
        def unknown(s):
            t=next(t for t in s['tasks'] if t['id']==self.second);t['context'].pop('source_watermark_reviews')
            s['runs'].append({'id':'unknown-paid-test','task_id':self.second,'provider':'BackgroundRPAAdapter','stage':'background','status':'failed','error_code':'UNKNOWN_EXTERNAL_REQUEST','progress':0,'logs':[],'created_at':'2026-10-28T00:00:00Z','resource_info':{}})
        self.media.repository.mutate(unknown)
        with self.assertRaises(HTTPException):await self.register()
        def paused(s):
            s['runs']=[r for r in s['runs'] if r['id']!='unknown-paid-test']
            s['batches'].append({'id':'paused-test','task_ids':[self.second],'items':[],'status':'PAUSED','summary':{},'created_at':'2026-10-28T00:00:00Z','updated_at':'2026-10-28T00:00:00Z'})
        self.media.repository.mutate(paused)
        with self.assertRaises(HTTPException):await self.register()
        self.assertEqual(self.production.person_serial_status()['status'],'NONE')

    async def test_completion_requires_all_20_real_media_and_first_review(self):
        await self.register()
        root=self.media.settings.storage_root
        f=root/'serial-background.png'; f.write_bytes(b'test-background-file')
        g=root/'serial-composition.mp4'; g.write_bytes(b'test-composition-file')
        h=lambda p:hashlib.sha256(p.read_bytes()).hexdigest()
        evidence=[]
        def seed(s):
            task = next(t for t in s['tasks'] if t['id']==self.first)
            task['status'] = 'RUNNING'
            task['context']['production']['batch_id'] = 'serial-first-batch'
            s['batches'].append({'id':'serial-first-batch','task_ids':[self.first], 'items':[{'task_id':self.first,'status':'RUNNING','stage':'compose'}], 'active_task_id':self.first, 'status':'RUNNING','summary':{},'created_at':'2026-10-28T00:00:00Z','updated_at':'2026-10-28T00:00:00Z'})
            template=copy.deepcopy(next(a for a in s['assets'] if a['id']==self.person['id']))
            for n in range(1,21):
                prompt={'id':f'serial-p{n}','task_id':self.first,'ordinal':n,'status':'READY','prompt':'p','negative_prompt':'','scene_type':'studio','fingerprint':f'serial-{n}','provider':'other','style':'test','lighting':'test','color':'test','aspect_ratio':'9:16'}
                s['prompts'].append(prompt)
                bg=copy.deepcopy(template);bg.update(id=f'serial-bg{n}',type='background',storage_path=str(f),sha256=h(f));bg['legacy_reference']={'prompt_id':prompt['id']}
                comp=copy.deepcopy(template);comp.update(id=f'serial-comp{n}',type='compose',storage_path=str(g),sha256=h(g));comp['legacy_reference']={'prompt_id':prompt['id']}
                s['assets'].extend([bg,comp]);evidence.append({'ordinal':n,'prompt_id':prompt['id'],'background_id':bg['id'],'background_sha256':bg['sha256'],'composition_id':comp['id'],'composition_sha256':comp['sha256']})
        self.media.repository.mutate(seed)
        person=self.media.repository.read_asset(self.person['id'])
        def lookup(task_id,kind,prompt_id=None,**kw):
            state=self.media.repository.state();return next((a for a in state['assets'] if a['task_id']==task_id and a['type']==kind and a['legacy_reference'].get('prompt_id')==prompt_id),None)
        self.production._asset=lookup
        self.production._first_review_approved=lambda *a:False
        with self.assertRaises(HTTPException):self.production._serial_complete(self.first,person,evidence)
        self.production._first_review_approved=lambda *a:True
        with self.assertRaises(HTTPException):self.production._serial_complete(self.first,person,evidence[:19])
        g.write_bytes(b'tampered')
        with self.assertRaises(HTTPException):self.production._serial_complete(self.first,person,evidence)
        self.assertEqual(self.production.person_serial_status()['active_task_id'],self.first)
        g.write_bytes(b'test-composition-file')
        # Explicit user pause at the exact completion boundary must never release second.
        self.media.repository.mutate(lambda st: next(b for b in st['batches'] if b['id']=='serial-first-batch').update(status='PAUSED'))
        with self.assertRaises(HTTPException): self.production._serial_complete(self.first,person,evidence)
        self.assertEqual(self.production.person_serial_status()['active_task_id'],self.first)
        self.media.repository.mutate(lambda st: next(b for b in st['batches'] if b['id']=='serial-first-batch').update(status='RUNNING'))
        def unknown(s):
            s['runs'].append({'id':'serial-unknown','task_id':self.first,'provider':'BackgroundRPAAdapter','stage':'background','status':'failed','error_code':'UNKNOWN_EXTERNAL_REQUEST','progress':0,'logs':[],'created_at':'2026-10-28T00:00:00Z','resource_info':{}})
        self.media.repository.mutate(unknown)
        with self.assertRaises(HTTPException): self.production._serial_complete(self.first,person,evidence)
        self.media.repository.mutate(lambda st: next(r for r in st['runs'] if r['id']=='serial-unknown').update(error_code='RESOLVED_TEST_ONLY'))
        self.production._serial_complete(self.first,person,evidence)
        # Simulate process loss immediately after this commit and before the
        # normal run() tail: old batch and task must already be terminal.
        saved=self.media.repository.state()
        batch=next(b for b in saved['batches'] if b['id']=='serial-first-batch')
        self.assertEqual(batch['status'],'COMPLETED_WITH_ERRORS')
        self.assertEqual(batch['items'][0]['status'],'WAITING_REVIEW')
        self.assertEqual(next(t for t in saved['tasks'] if t['id']==self.first)['status'],'WAITING_REVIEW')
        status=self.production.person_serial_status(self.second)
        self.assertEqual(status['active_task_id'],self.second);self.assertEqual(status['items'][0]['status'],'COMPLETED')
        self.production._serial_guard(self.media.repository.state(),[self.second])
        with self.assertRaises(HTTPException):self.production._serial_guard(self.media.repository.state(),[self.first])
        # Restart precisely after the atomic completion commit. The scheduler
        # must be able to queue only the selected second task exactly once.
        from types import MethodType, SimpleNamespace
        from app.integrations.production_service import ProductionService
        self.production.resume_person_serial_queue=MethodType(ProductionService.resume_person_serial_queue,self.production)
        self.production.source_review=SimpleNamespace(validate_approval=AsyncMock(return_value=True))
        async def restart_start(ids, **kwargs):
            def queued(st):
                task=next(t for t in st['tasks'] if t['id']==ids[0])
                task['context']['production']['ai_person_handoff'].update(status='ENQUEUED',batch_id='after-crash-second')
                task['status']='QUEUED'
                st['batches'].append({'id':'after-crash-second','task_ids':ids,'items':[{'task_id':ids[0],'status':'QUEUED','stage':'quality'}],'status':'QUEUED','summary':{},'created_at':'2026-10-28T00:00:00Z','updated_at':'2026-10-28T00:00:00Z'})
            self.media.repository.mutate(queued)
            return {'accepted':True,'batch_id':'after-crash-second'}
        self.production.start=AsyncMock(side_effect=restart_start);self.production.launch=AsyncMock()
        await self.production.resume_person_serial_queue()
        self.production.start.assert_awaited_once()
        self.assertEqual(self.production.start.await_args.args[0],[self.second])
        self.production.launch.assert_awaited_once_with('after-crash-second')
        await self.production.resume_person_serial_queue()
        self.production.start.assert_awaited_once()

    async def test_restart_resumes_only_current_and_does_not_start_paused_or_unknown(self):
        await self.register()
        def advance(s):
            t=next(t for t in s['tasks'] if t['id']==self.first)
            group=t['context']['person_serial_queues'][0]
            group['cursor']=1;group['completed'].append({'task_id':self.first,'person_asset_id':self.person['id'],'assets':[]})
        self.media.repository.mutate(advance)
        # Simulate a fresh service object after a crash at the safe cursor boundary.
        from types import MethodType
        from app.integrations.production_service import ProductionService
        self.production.resume_person_serial_queue=MethodType(ProductionService.resume_person_serial_queue,self.production)
        from types import SimpleNamespace
        self.production.source_review=SimpleNamespace(validate_approval=AsyncMock(return_value=True))
        async def start(ids, **kwargs):
            def queued(s):
                task=next(t for t in s['tasks'] if t['id']==ids[0])
                task['context']['production']['ai_person_handoff'].update(status='ENQUEUED',batch_id='serial-batch')
                task['status']='QUEUED'
                s['batches'].append({'id':'serial-batch','task_ids':ids,'items':[{'task_id':ids[0],'status':'QUEUED','stage':'quality'}],'status':'QUEUED','summary':{},'created_at':'2026-10-28T00:00:00Z','updated_at':'2026-10-28T00:00:00Z'})
            self.media.repository.mutate(queued)
            return {'accepted':True,'batch_id':'serial-batch'}
        self.production.start=AsyncMock(side_effect=start)
        self.production.launch=AsyncMock()
        await self.production.resume_person_serial_queue()
        self.production.start.assert_awaited_once()
        self.assertEqual(self.production.start.await_args.args[0],[self.second])
        self.production.launch.assert_awaited_once_with('serial-batch')
        await self.production.resume_person_serial_queue()
        self.production.start.assert_awaited_once()
        self.assertEqual(self.production.person_serial_status(self.second)['active_task_id'],self.second)

    async def test_start_normal_person_retains_existing_review_gate(self):
        # Existing non-AI, manually approved/geometry-PASS acceptance is delegated
        # to the established person review gate; it must never be silently skipped.
        def remove_marker(s):
            for t in s['tasks']:
                if t['id'] in {self.first,self.second}:t['context']['production'].pop('ai_person_handoff',None)
        self.media.repository.mutate(remove_marker)
        self.production._person_review_approved=lambda *a: False
        with self.assertRaises(HTTPException) as exc:await self.register()
        self.assertIn('PERSON_SERIAL_PERSON_REVIEW_REQUIRED',str(exc.exception.detail))
        self.production._person_review_approved=lambda *a: True
        r=await self.register();self.assertTrue(r['accepted']);self.assertEqual(r['active_task_id'],self.first)

    async def test_blocked_states_rejected_before_queue_created(self):
        for index, status in [(0,'FAILED'), (0,'WAITING_MANUAL'), (0,'COMPLETED'),
                              (1,'FAILED'), (1,'WAITING_MANUAL'), (1,'WAITING_REVIEW'), (1,'COMPLETED')]:
            who=[self.first,self.second][index]
            self.media.repository.mutate(lambda st: next(t for t in st['tasks'] if t['id']==who).update(status=status))
            with self.assertRaises(HTTPException): await self.register()
            self.assertEqual(self.production.person_serial_status()['status'],'NONE')
            self.media.repository.mutate(lambda st: next(t for t in st['tasks'] if t['id']==who).update(status='COLLECTED'))

    async def test_changed_media_exposes_wait_reason_after_restart(self):
        await self.register()
        from types import MethodType
        from app.integrations.production_service import ProductionService
        self.production.resume_person_serial_queue=MethodType(ProductionService.resume_person_serial_queue,self.production)
        path=self.source['storage_path']; original=open(path,'rb').read()
        try:
            with open(path,'ab') as f:f.write(b'changed')
            await self.production.resume_person_serial_queue()
            status=self.production.person_serial_status()
            self.assertEqual(status['active_task_id'],self.first)
            self.assertEqual(status['items'][0]['status'],'WAITING_MANUAL')
            self.assertEqual(status['error_code'],'PERSON_SERIAL_MEDIA_CHANGED')
            self.production.launch.assert_not_awaited()
        finally:
            with open(path,'wb') as f:f.write(original)

    async def test_cancel_is_idempotent_preserves_tasks_and_blocks_stale_dispatch(self):
        r=await self.register();queue_id=r['queue_id']
        before=self.media.repository.state()
        result=await self.production.cancel_person_serial_queue(queue_id)
        self.assertEqual(result['status'],'CANCELLED');self.assertIsNone(result['active_task_id'])
        self.assertEqual(result['task_ids'],[self.first,self.second]);self.assertEqual((await self.production.cancel_person_serial_queue(queue_id))['queue_id'],queue_id)
        after=self.media.repository.state()
        for tid in [self.first,self.second]:
            old=next(t for t in before['tasks'] if t['id']==tid);new=next(t for t in after['tasks'] if t['id']==tid)
            self.assertEqual(new['status'],old['status'])
            self.assertEqual(new['context']['production']['ai_person_handoff']['serial_cancelled_queue_id'],queue_id)
        self.assertEqual(len(before['assets']),len(after['assets']))
        self.production._serial_guard(after,['unrelated'])
        with self.assertRaises(HTTPException):await self.production.queue_ai_person_handoff(self.second,'second-run')
        with self.assertRaises(HTTPException):await self.production.queue_ai_person_handoff(self.second,'second-run',expected_serial_queue_id=queue_id)
        with self.assertRaises(HTTPException):await self.production.start_from_person_asset('serial-person-second',expected_serial_queue_id=queue_id)
        self.assertEqual(self.production.person_serial_status(self.second)['status'],'CANCELLED')

    async def test_cancel_waits_for_active_or_unknown_external_requests(self):
        r=await self.register();queue_id=r['queue_id']
        def add_run(s):s['runs'].append({'id':'serial-running','task_id':self.first,'provider':'BackgroundRPAAdapter','stage':'background','status':'running','error_code':None,'progress':0,'logs':[],'created_at':'2026-10-28T00:00:00Z','resource_info':{}})
        self.media.repository.mutate(add_run)
        with self.assertRaises(HTTPException):await self.production.cancel_person_serial_queue(queue_id)
        self.media.repository.mutate(lambda st:next(r for r in st['runs'] if r['id']=='serial-running').update(status='failed',error_code='UNKNOWN_EXTERNAL_REQUEST'))
        with self.assertRaises(HTTPException):await self.production.cancel_person_serial_queue(queue_id)
        self.assertEqual(self.production.person_serial_status()['status'],'ACTIVE')
        self.media.repository.mutate(lambda st:next(r for r in st['runs'] if r['id']=='serial-running').update(error_code='RESOLVED_TEST_ONLY'))
        self.assertEqual((await self.production.cancel_person_serial_queue(queue_id))['status'],'CANCELLED')

    async def test_cancelled_handoff_requires_user_one_click_to_resume(self):
        from types import SimpleNamespace
        r=await self.register();await self.production.cancel_person_serial_queue(r['queue_id'])
        self.production.source_review=SimpleNamespace(validate_approval=AsyncMock(return_value=True))
        self.production.start=AsyncMock(return_value={'accepted':True,'batch_id':'explicit-batch'})
        self.production.launch=AsyncMock()
        automatic=await self.service.resume_person_handoffs()
        self.assertTrue(all(not x.get('accepted') for x in automatic))
        self.production.start.assert_not_awaited()
        # Repair button passes the explicit permission through this handler.
        explicit=await self.service.resume_person_handoffs(task_id=self.second,expected_run_id='second-run',allow_serial_cancelled=True)
        self.assertTrue(explicit.get('accepted'));self.production.start.assert_awaited_once()
        self.assertEqual(self.production.start.await_args.args[0],[self.second])
        self.production.launch.assert_awaited_once_with('explicit-batch')

    async def test_explicit_new_queue_after_cancel_releases_cancelled_markers(self):
        first=await self.register();await self.production.cancel_person_serial_queue(first['queue_id'])
        again=await self.production.start_person_serial_queue([self.second,self.first], "22222222-2222-4222-8222-222222222222")
        self.assertNotEqual(first['queue_id'],again['queue_id'])
        self.assertEqual(again['active_task_id'],self.second)
        old = await self.production.cancel_person_serial_queue(first['queue_id'])
        self.assertEqual(old['status'],'CANCELLED');self.assertEqual(old['queue_id'],first['queue_id'])
        self.assertEqual(self.production.person_serial_status()['queue_id'],again['queue_id'])
        for tid in (self.first,self.second):
            task=self.media.repository.read_task(tid)
            self.assertNotIn('serial_cancelled_queue_id',task['context']['production']['ai_person_handoff'])

    async def test_request_id_concurrent_retries_conflict_and_restart_after_cancel(self):
        key = '11111111-1111-4111-8111-111111111111'
        first, second = await asyncio.gather(self.register(), self.register())
        self.assertEqual(first['queue_id'], second['queue_id'])
        self.assertEqual(first['request_id'], key)
        self.assertEqual(self.production.resume_person_serial_queue.await_count, 1)
        with self.assertRaises(HTTPException) as conflict:
            await self.production.start_person_serial_queue([self.second,self.first], key)
        self.assertEqual(conflict.exception.detail, 'PERSON_SERIAL_REQUEST_ID_CONFLICT')
        with self.assertRaises(HTTPException) as active:
            await self.production.start_person_serial_queue([self.first,self.second], '33333333-3333-4333-8333-333333333333')
        self.assertEqual(active.exception.detail, 'PERSON_SERIAL_QUEUE_ALREADY_ACTIVE')
        await self.production.cancel_person_serial_queue(first['queue_id'])
        from app.repository import StateRepository
        old = self.media.repository
        reopened = StateRepository(str(old.engine.url), old.seed_path, app_mode=old.app_mode)
        fresh = copy.copy(self.production)
        fresh.repository = reopened
        fresh.ai_person_handoff_lock, fresh.start_lock = asyncio.Lock(), asyncio.Lock()
        fresh.resume_person_serial_queue = AsyncMock()
        try:
            late = await fresh.start_person_serial_queue([self.first,self.second], key)
            self.assertEqual(late['queue_id'], first['queue_id'])
            self.assertEqual(late['status'], 'CANCELLED')
            fresh.resume_person_serial_queue.assert_not_awaited()
            again = await fresh.cancel_person_serial_queue(first['queue_id'])
            self.assertEqual(again['status'], 'CANCELLED')
            self.assertEqual(len(next(t for t in reopened.state()['tasks'] if t['id']==self.first)['context']['person_serial_queues']), 1)
        finally:
            reopened.engine.dispose()

    async def test_request_id_late_retry_cannot_reopen_completed_queue(self):
        first = await self.register()
        self.media.repository.mutate(lambda s: next(g for t in s['tasks'] for g in t.get('context',{}).get('person_serial_queues',[]) if g['id']==first['queue_id']).update(status='COMPLETED',cursor=2))
        late = await self.register()
        self.assertEqual(late['queue_id'],first['queue_id'])
        self.assertEqual(late['status'],'COMPLETED')
        self.assertEqual(self.production.resume_person_serial_queue.await_count,1)

    async def test_explicit_manual_approval_accepts_failed_ai_marker_and_rechecks_identity(self):
        def reviewed(s):
            for task in s['tasks']:
                if task['id'] in {self.first,self.second}:
                    p = task['context']['production']
                    p['ai_person_handoff']['status'] = 'FAILED'
                    p['manual_person_review'] = {'review_id':'review-'+task['id'], 'person_asset_id':p['current_person_asset_id']}
                    task['status'] = 'FAILED'
                    task['context']['ai_cutout_jobs'] = [{'run_id':'failed-'+task['id'], 'status':'FAILED', 'finished_at':'2026-10-28T00:00:00Z'}]
        self.media.repository.mutate(reviewed)
        def evidence(state, task_id, asset_id, *, require_approved):
            self.assertTrue(require_approved)
            task = next(t for t in state['tasks'] if t['id']==task_id)
            record = task['context']['production']['manual_person_review']
            if record.get('revoked') or record['person_asset_id'] != asset_id:
                raise HTTPException(409, 'MANUAL_PERSON_REVIEW_IDENTITY_CHANGED')
            return next(a for a in state['assets'] if a['id']==asset_id)
        self.production._manual_person_review_evidence = evidence
        result = await self.register()
        self.assertEqual(result['status'],'ACTIVE')
        state=self.media.repository.state()
        group=next(g for t in state['tasks'] for g in t.get('context',{}).get('person_serial_queues',[]))
        self.assertIsNone(group['items'][0]['ai_run_id'])
        self.production._serial_guard(state,[self.first])
        self.media.repository.mutate(lambda s: next(t for t in s['tasks'] if t['id']==self.first)['context']['production']['manual_person_review'].update(revoked=True))
        with self.assertRaises(HTTPException): self.production._serial_guard(self.media.repository.state(),[self.first])

    async def test_same_request_id_concurrent_independent_services_share_sqlite_transaction(self):
        from app.repository import StateRepository
        old=self.media.repository
        reopened=StateRepository(str(old.engine.url),old.seed_path,app_mode=old.app_mode)
        fresh=copy.copy(self.production)
        fresh.repository=reopened
        fresh.ai_person_handoff_lock,fresh.start_lock=asyncio.Lock(),asyncio.Lock()
        try:
            key='aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa'
            a,b=await asyncio.gather(self.production.start_person_serial_queue([self.first,self.second],key),
                                     fresh.start_person_serial_queue([self.first,self.second],key))
            self.assertEqual(a['queue_id'],b['queue_id'])
            state=reopened.state()
            groups=[g for t in state['tasks'] for g in t.get('context',{}).get('person_serial_queues',[]) if g.get('request_id')==key]
            self.assertEqual(len(groups),1)
        finally:
            reopened.engine.dispose()

    async def test_manual_failed_start_can_ignore_only_unrelated_paused_batch(self):
        def reviewed(s):
            for task in s['tasks']:
                if task['id'] in {self.first,self.second}:
                    p=task['context']['production'];p['manual_person_review']={'review_id':'human-'+task['id'],'person_asset_id':p['current_person_asset_id']}
                    task['status']='FAILED';task['context']['ai_cutout_jobs']=[{'run_id':'failed-'+task['id'],'status':'FAILED','finished_at':'2026-10-28T00:00:00Z'}]
            s['batches'].append({'id':'untouched-paused','task_ids':['other-task'],'items':[],'status':'PAUSED','summary':{},'created_at':'2026-10-28T00:00:00Z','updated_at':'2026-10-28T00:00:00Z'})
        self.media.repository.mutate(reviewed)
        self.production._manual_person_review_evidence=lambda state,tid,pid,**kw: next(a for a in state['assets'] if a['id']==pid)
        registration=await self.register()
        from app.integrations.production_readiness import STAGE_REQUIREMENTS
        self.production.readiness.check=AsyncMock(side_effect=lambda **kw:{'checks':[{'name':n,'status':'READY'} for n in STAGE_REQUIREMENTS[kw['stage']]]})
        self.production.registry=self.service.registry
        created=await self.production.start([self.first],retry=True,stage='quality',person_asset_id=self.person['id'],serial_queue_id=registration['queue_id'])
        self.assertTrue(created['accepted'])
        state=self.media.repository.state()
        self.assertEqual(next(b for b in state['batches'] if b['id']=='untouched-paused')['status'],'PAUSED')
        self.assertEqual(next(t for t in state['tasks'] if t['id']==self.first)['context']['ai_cutout_jobs'][-1]['status'],'FAILED')
        # A new failed production batch must not be automatically retried on restart.
        def fail_new(s):
            next(b for b in s['batches'] if b['id']==created['batch_id'])['status']='COMPLETED_WITH_ERRORS'
            next(t for t in s['tasks'] if t['id']==self.first)['status']='FAILED'
        self.media.repository.mutate(fail_new)
        from types import MethodType
        from app.integrations.production_service import ProductionService
        self.production.resume_person_serial_queue=MethodType(ProductionService.resume_person_serial_queue,self.production)
        self.production.start_from_person_asset=AsyncMock()
        await self.production.resume_person_serial_queue()
        self.production.start_from_person_asset.assert_not_awaited()
