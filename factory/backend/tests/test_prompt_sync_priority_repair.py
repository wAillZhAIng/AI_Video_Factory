import asyncio, copy
from types import MethodType
from unittest.mock import AsyncMock, Mock, patch
from fastapi import HTTPException
from app.domain import find
from app.integrations.production_service import ProductionService
from test_background_current_recovery import CurrentBackgroundRecoveryTests

class PromptSyncPriorityTests(CurrentBackgroundRecoveryTests):
    async def ready_sync(self):
        self.cache()
        def seed(s):
            task=find(s,'tasks',self.task_id)
            task.update(status='WAITING_REVIEW',current_stage='prompt')
            find(s,'runs',self.run_id).update(status='waiting_review',error_code='TENCENT_SYNC_UNCONFIRMED')
            task['context'].setdefault('person_serial_queues',[]).append({'id':'queue-sync','request_id':'request-sync',
                'status':'ACTIVE','cursor':0,'items':[{'task_id':self.task_id,'person_asset_id':'person-sync'}],
                'completed':[],'created_at':'2026-01-01T00:00:00Z'})
            task['context']['production']['results']={'prompt':{'run_id':self.run_id,'status':'WAITING_REVIEW','error_code':'TENCENT_SYNC_UNCONFIRMED'}}
        self.repo.mutate(seed)
        outcome=await self.service.recover_current_background(self.task_id)
        self.assertEqual(outcome['registered_prompts'],20)
        self.service._ai_cutout_repair_plan=Mock(return_value={'status':'READY_TO_REPAIR','action':'REPAIR_AI_CUTOUT','stage':'cutout','error_code':'AI_INTERRUPTED'})
        self.service._assert_prompt_sync_no_unknown=Mock()

    async def test_current_sync_diagnostic_outranks_old_ai_interruption(self):
        await self.ready_sync()
        plan=self.service.repair_plan(self.task_id)
        self.assertEqual(plan['action'],'RECONCILE_PROMPT_SYNC')
        self.assertEqual(plan['known_bug_id'],'BG-PROMPT-SYNC')
        self.assertEqual(plan['run_id'],self.run_id)
        self.service._ai_cutout_repair_plan.assert_called_once()

    async def test_exact_run_records_and_cache_can_propose_background_only(self):
        await self.ready_sync()
        before=self.repo.state()
        self.service.continue_task=AsyncMock(return_value={'accepted':True,'batch_id':'safe-bg'})
        result=await self.service._reconcile_unconfirmed_prompt_sync(self.task_id,self.run_id)
        self.assertTrue(result['accepted']);self.assertEqual(result['sync_status'],'UNCONFIRMED')
        self.assertEqual(result['paid_requests'],0)
        args=self.service.continue_task.await_args
        self.assertEqual(args.kwargs['stage'],'background')
        self.assertEqual(args.kwargs['verified_prompt_sync']['run_id'],self.run_id)
        self.assertEqual(before,self.repo.state())

    async def test_wrong_run_incomplete_duplicate_and_tampered_records_never_continue(self):
        await self.ready_sync()
        before=self.repo.state(); original=copy.deepcopy(before['prompts'])
        for problem in ('wrongrun','missing','duplicate','tamper'):
            def alter(s):
                prompts=[p for p in s['prompts'] if p['task_id']==self.task_id and p['status']=='READY']
                if problem=='wrongrun':prompts[0]['processing_run_id']='wrong-run'
                if problem=='missing':prompts[0]['status']='failed'
                if problem=='duplicate':prompts[0]['ordinal']=2
                if problem=='tamper':prompts[0]['prompt']='changed'
            self.repo.mutate(alter)
            with self.subTest(problem=problem), self.assertRaises(HTTPException): await self.service._reconcile_unconfirmed_prompt_sync(self.task_id,self.run_id)
            self.repo.mutate(lambda s:s.update(prompts=copy.deepcopy(original)))
        self.service.continue_task.assert_not_awaited()

    async def test_unknown_or_another_current_queue_never_continues(self):
        await self.ready_sync()
        self.repo.mutate(lambda s:find(s,'tasks',self.task_id)['context']['person_serial_queues'][0]['items'][0].update(task_id='different'))
        outcome=await self.service._reconcile_unconfirmed_prompt_sync(self.task_id,self.run_id)
        self.assertFalse(outcome['accepted']);self.service.continue_task.assert_not_awaited()

    async def test_stale_prompt_run_does_not_override_later_run(self):
        await self.ready_sync()
        self.repo.mutate(lambda s:s['runs'].append({'id':'later-background-run','task_id':self.task_id,'stage':'background',
            'provider':'BackgroundRPAAdapter','status':'failed','error_code':'UNKNOWN_EXTERNAL_REQUEST',
            'logs':[],'progress':0,'created_at':'2099-01-01T00:00:00Z'}))
        plan=self.service.repair_plan(self.task_id)
        self.assertNotEqual(plan['action'],'RECONCILE_PROMPT_SYNC');self.assertEqual(plan['error_code'],'UNKNOWN_EXTERNAL_REQUEST')

    async def test_continue_task_binds_same_queue_and_preserves_unknown_sync(self):
        await self.ready_sync()
        # This exercises actual SQLite queuing with the file-identity entry guard
        # replaced only because this fixture uses tiny synthetic assets.
        self.service._serial_guard=Mock();self.service._external_authorization_hold=Mock(return_value=None)
        self.service._first_review_approved=Mock(return_value=False)
        self.service.policy=Mock(return_value={'auto_advance':True})
        self.service.start_lock=asyncio.Lock()
        self.service.continue_task=MethodType(ProductionService.continue_task,self.service)
        def history(s):
            own=next(b for b in s['batches'] if b['id']=='paused-original')
            own['task_ids']=['unrelated-history'];own['items']=[{'task_id':'unrelated-history','status':'PAUSED','stage':'prompt'}]
        self.repo.mutate(history)
        with patch('app.integrations.production_service.unresolved_business_tickets',return_value=None):
            result=await self.service._reconcile_unconfirmed_prompt_sync(self.task_id,self.run_id)
        self.assertTrue(result['accepted']); state=self.repo.state(); task=find(state,'tasks',self.task_id)
        self.assertEqual(task['context']['production']['requested_stage'],'background')
        self.assertEqual(task['context']['production']['prompt_sync_unconfirmed']['status'],'UNCONFIRMED')
        self.assertEqual(find(state,'runs',self.run_id)['error_code'],'TENCENT_SYNC_UNCONFIRMED')
        self.assertEqual(next(b for b in state['batches'] if b['id']=='paused-original')['status'],'PAUSED')

    async def test_one_click_button_preserves_sync_evidence_and_queues_only_background(self):
        await self.ready_sync()
        self.service._serial_guard=Mock(); self.service._external_authorization_hold=Mock(return_value=None)
        self.service._first_review_approved=Mock(return_value=False)
        self.service.policy=Mock(return_value={'auto_advance':True})
        self.service.start_lock=asyncio.Lock()
        self.service.continue_task=MethodType(ProductionService.continue_task,self.service)
        def history(s):
            b=next(b for b in s['batches'] if b['id']=='paused-original')
            b['task_ids']=['unrelated-history'];b['items']=[{'task_id':'unrelated-history','status':'PAUSED','stage':'prompt'}]
        self.repo.mutate(history)
        before=self.repo.state()
        with patch('app.integrations.production_service.unresolved_business_tickets',return_value=None):
            result=await self.service.repair(self.task_id)
        after=self.repo.state();task=find(after,'tasks',self.task_id)
        self.assertTrue(result['accepted']);self.assertEqual(result['action'],'RECONCILE_PROMPT_SYNC')
        self.assertEqual(result['sync_status'],'UNCONFIRMED');self.assertEqual(result['paid_requests'],0)
        self.assertEqual(task['context']['production']['requested_stage'],'background')
        self.assertEqual(task['context']['production']['prompt_sync_unconfirmed']['status'],'UNCONFIRMED')
        self.assertEqual(find(after,'runs',self.run_id),find(before,'runs',self.run_id))
        self.assertEqual(after['prompts'],before['prompts'])
        self.service.start.assert_not_awaited()

    async def test_unknown_ai_plan_beats_prompt_sync_even_when_sync_is_later(self):
        await self.ready_sync()
        self.service._ai_cutout_repair_plan.return_value={'repair_domain':'ai_cutout','status':'WAITING_MANUAL',
            'action':'NONE','stage':'cutout','known_bug_id':'AI-UNKNOWN-REQUEST','error_code':'UNKNOWN_EXTERNAL_RESULT'}
        plan=self.service.repair_plan(self.task_id)
        self.assertEqual(plan['known_bug_id'],'AI-UNKNOWN-REQUEST');self.assertNotEqual(plan['action'],'RECONCILE_PROMPT_SYNC')
        self.service.continue_task.assert_not_awaited()

    async def test_diagnostic_blocks_unresolved_manual_cloud_safety(self):
        await self.ready_sync()
        self.service._assert_prompt_sync_no_unknown.side_effect=HTTPException(409,'UNKNOWN_EXTERNAL_RESULT')
        plan=self.service.repair_plan(self.task_id)
        self.assertEqual(plan['known_bug_id'],'AI-UNKNOWN-REQUEST');self.assertFalse(plan['can_auto_repair'])
        self.service.continue_task.assert_not_awaited()

    async def test_actual_manual_cloud_result_and_composition_check_are_blocked(self):
        fake={'tasks':[{'id':'task','context':{'production':{'manual_person_review':{'source_asset_id':'src'}},
              'post_pixel_hand_reviews':[{'status':'OUTCOME_UNKNOWN','identity':{'source_sha256':'sha','review_identity':{'provider':'cloud'}}}],
              'person_serial_queues':[{'id':'queue','status':'ACTIVE','cursor':0,'items':[{'task_id':'task','source_asset_id':'src'}]}]}}],
              'assets':[{'id':'src','task_id':'task','type':'source','sha256':'sha'}],'runs':[]}
        self.service._assert_prompt_sync_no_unknown=MethodType(ProductionService._assert_prompt_sync_no_unknown,self.service)
        with self.assertRaises(HTTPException): self.service._assert_prompt_sync_no_unknown(fake,'task')
        fake['tasks'][0]['context'].pop('post_pixel_hand_reviews')
        fake['tasks'][0]['context']['production']['ai_composition_checks']=[{'status':'STARTED'}]
        with self.assertRaises(HTTPException): self.service._assert_prompt_sync_no_unknown(fake,'task')

    async def test_unknown_after_proof_is_rechecked_in_lock_and_commit(self):
        for failing_call in (2,3):
            await self.ready_sync()
            self.service._serial_guard=Mock();self.service._external_authorization_hold=Mock(return_value=None)
            self.service._first_review_approved=Mock(return_value=False)
            self.service.policy=Mock(return_value={'auto_advance':True})
            self.service.start_lock=asyncio.Lock()
            self.service.continue_task=MethodType(ProductionService.continue_task,self.service)
            def history(s):
                b=next(b for b in s['batches'] if b['id']=='paused-original')
                b['task_ids']=['unrelated-history'];b['items']=[{'task_id':'unrelated-history','status':'PAUSED','stage':'prompt'}]
            self.repo.mutate(history)
            self.service._assert_prompt_sync_no_unknown=Mock(side_effect=([None]*(failing_call-1))+[HTTPException(409,'UNKNOWN_EXTERNAL_RESULT')])
            before=self.repo.state()
            with patch('app.integrations.production_service.unresolved_business_tickets',return_value=None):
                with self.assertRaises(HTTPException): await self.service._reconcile_unconfirmed_prompt_sync(self.task_id,self.run_id)
            after=self.repo.state()
            self.assertEqual(after['batches'],before['batches']);self.assertEqual(after['prompts'],before['prompts'])
            self.assertEqual(find(after,'runs',self.run_id),find(before,'runs',self.run_id))
            # Restore a fresh isolated fixture for the second phase.
            if failing_call==2:
                await self.asyncTearDown() if hasattr(self,'asyncTearDown') else asyncio.sleep(0)
                await self.asyncSetUp()
