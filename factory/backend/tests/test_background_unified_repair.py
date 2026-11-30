"""UNIT_ONLY: real SQLite and production repair dispatcher, no external calls."""
import asyncio
import unittest
from unittest.mock import AsyncMock, Mock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
from app.domain import find, now
from app.integrations.production_routes import create_production_router
from app.integrations.background_repair import matched_repair
import test_background_wait_repair_sqlite as fixtures


class UnifiedBackgroundRepairTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = fixtures.BackgroundWaitRepairSQLiteTests.asyncSetUp
    write_receipt = fixtures.BackgroundWaitRepairSQLiteTests.write_receipt

    async def test_existing_denial_is_rechecked_after_authorization_becomes_ready(self):
        await self.service.repair(self.task_id)
        self.service._external_authorization = Mock(return_value={'ready': True})
        self.service.reconcile_failure = AsyncMock(return_value={
            'accepted': True, 'batch_id': 'unit-recovered', 'message': 'UNIT_ONLY queued'})
        result = await self.service.repair(self.task_id)
        self.assertTrue(result['accepted'])
        self.service.reconcile_failure.assert_awaited_once_with(self.task_id)
        self.service.start.assert_not_awaited()
        task = find(self.repo.state(), 'tasks', self.task_id)
        self.assertEqual(task['context']['production']['one_click_repair']['batch_id'], 'unit-recovered')

    async def test_missing_permission_stays_explicit_and_creates_no_spending_scope(self):
        before = self.repo.state()
        app = FastAPI();app.include_router(create_production_router(self.service))
        with TestClient(app) as client:
            response = client.post('/api/production/repair', params={'task_id': self.task_id})
        result = response.json()
        self.assertEqual(response.status_code, 200)
        self.assertTrue(result['requires_authorization'])
        self.assertEqual(result['known_bug_id'], 'BG-AUTH-RECEIPT')
        self.assertFalse(result['accepted'])
        self.assertFalse((self.root/'external_budget/active.json').exists())
        self.assertEqual(len(self.repo.state()['runs']), len(before['runs']))
        self.service.start.assert_not_awaited(); self.service.continue_task.assert_not_awaited()

    async def test_older_unknown_external_request_outranks_newer_local_interruption(self):
        def save(state):
            state['runs'] += [
                dict(id='unknown-original',task_id=self.task_id,stage='background',provider='BackgroundRPAAdapter',
                     status='failed',error_code='UNKNOWN_EXTERNAL_REQUEST',progress=0,logs=[],created_at=now()),
                dict(id='new-local-failure',task_id=self.task_id,stage='compose',provider='LegacyComposeAdapter',
                     status='failed',error_code='PROCESS_CANCELLED',progress=0,logs=[],created_at=now())]
        self.repo.mutate(save)
        plan = self.service.repair_plan(self.task_id)
        self.assertEqual(plan['run_id'], 'unknown-original')
        self.assertEqual(plan['known_bug_id'], 'BG-UNKNOWN-REQUEST')
        self.assertFalse(plan['can_auto_repair'])
        self.service.reconcile_failure = AsyncMock(return_value={'accepted': False, 'status': 'WAITING_MANUAL'})
        await self.service.repair(self.task_id)
        self.service.start.assert_not_awaited()

    async def test_external_reconciliation_uses_same_entry_without_generic_retry(self):
        self.service.repair_plan = Mock(return_value=matched_repair({
            'action':'CONFIRM_EXTERNAL','status':'WAITING_MANUAL','can_auto_repair':False,
            'task_id':self.task_id,'stage':'background','error_code':'BACKGROUND_DOWNLOAD_PENDING'}))
        self.service.reconcile_failure = AsyncMock(return_value={'status':'WAITING_MANUAL','accepted':False})
        result = await self.service.repair(self.task_id)
        self.assertEqual(result['known_bug_id'], 'BG-EXTERNAL-RECEIPT')
        self.service.reconcile_failure.assert_awaited_once_with(self.task_id)
        self.service.start.assert_not_awaited()

    async def test_active_run_is_observed_without_repair_audit_or_parallel_work(self):
        self.repo.mutate(lambda s: find(s, 'runs', self.run_id).update(status='running'))
        before = self.repo.state()
        result = await self.service.repair(self.task_id)
        self.assertEqual(result['status'], 'RUNNING')
        self.assertEqual(self.repo.state(), before)
        self.service.start.assert_not_awaited()

    async def test_completed_task_cannot_be_reopened_by_repair(self):
        self.repo.mutate(lambda s:find(s, 'tasks', self.task_id).update(status='COMPLETED'))
        before=self.repo.state()
        result=await self.service.repair(self.task_id)
        self.assertEqual(result['status'],'BLOCKED')
        self.assertEqual(self.repo.state(),before)
        self.service.start.assert_not_awaited();self.service.continue_task.assert_not_awaited()

    async def test_current_dependency_wait_outranks_approved_historical_quality(self):
        def save(state):
            task = find(state, 'tasks', self.task_id)
            task['context']['production']['waiting'] = {'reason':'DEPENDENCY_NOT_READY','stage':'background','prompt_id':'unit-bg04'}
            state['prompts'].append({**state['prompts'][0],'id':'unit-bg04','task_id':self.task_id,'status':'READY','ordinal':4})
        self.repo.mutate(save)
        self.service._first_review_approved = Mock(return_value=True)
        plan = self.service.repair_plan(self.task_id)
        self.assertEqual(plan['action'],'RESTORE_BACKGROUND_DEPENDENCY')
        self.assertEqual(plan['known_bug_id'],'BG-RPA-CONSUMER')
        self.assertEqual(plan['prompt_id'],'unit-bg04')
        self.service._external_authorization = Mock(return_value={'ready':True})
        self.service._repair_rpa_dependency = AsyncMock(return_value=None)
        self.service.continue_task = AsyncMock(return_value={'accepted':True,'batch_id':'unit-bg04-batch'})
        result = await self.service.repair(self.task_id)
        self.assertTrue(result['accepted'])
        self.service.continue_task.assert_awaited_once_with(self.task_id,stage='background',prompt_id='unit-bg04',explicit=True)

    def test_catalogue_never_turns_unknown_label_into_permission(self):
        for action in ('NONE','CONFIRM_EXTERNAL','RETRY_LOCAL_STAGE'):
            result=matched_repair({'action':action,'can_auto_repair':False,'error_code':'NEW_UNSEEN_BUG'})
            self.assertFalse(result['can_auto_repair'])
            self.assertEqual(result['action'],action)

    async def test_completed_download_proof_unblocks_unknown_background_in_one_click_plan(self):
        run_id='unit-completed-background-unknown'
        def save(state):
            task=next(row for row in state['tasks'] if row['id']==self.task_id)
            task.update(status='WAITING_MANUAL',current_stage='background')
            task['context'].setdefault('production',{})['waiting']={
                'reason':'EXTERNAL_RESULT_REQUIRES_CONFIRMATION','stage':'background','prompt_id':'prompt-bg12'}
            state['runs'].append({'id':run_id,'task_id':self.task_id,'stage':'background',
                'provider':'BackgroundRPAAdapter','status':'waiting_review','error_code':'UNKNOWN_EXTERNAL_REQUEST',
                'progress':0,'logs':[],'created_at':'9999-12-31T00:00:00Z'})
        self.repo.mutate(save)
        proof={'completed':True,'ordinal':12,'prompt_id':'prompt-bg12','identity':'a'*64,
            'execution_id':'b'*32,'image_sha256':'c'*64,'response_sha256':'d'*64}
        with patch('app.integrations.production_service.bound_download_proof',return_value=proof):
            plan=self.service.repair_plan(self.task_id)
        self.assertEqual(plan['action'],'RECOVER_BOUND_BACKGROUND')
        self.assertEqual(plan['known_bug_id'],'BG-BOUND-IMAGE-DOWNLOAD')
        self.assertTrue(plan['can_auto_repair'])
        self.assertEqual(plan['run_id'],run_id)
        self.assertEqual(plan['download_proof'],proof)

    async def test_one_click_archives_verified_unknown_and_continues_without_rpa_retry(self):
        run_id='unit-completed-background-dispatch'
        prompt_id='prompt-bg12'
        def save(state):
            task=next(row for row in state['tasks'] if row['id']==self.task_id)
            task.update(status='WAITING_MANUAL',current_stage='background')
            task['context'].setdefault('production',{})['waiting']={
                'reason':'EXTERNAL_RESULT_REQUIRES_CONFIRMATION','stage':'background','prompt_id':prompt_id}
            state['runs'].append({'id':run_id,'task_id':self.task_id,'stage':'background',
                'provider':'BackgroundRPAAdapter','status':'waiting_review','error_code':'UNKNOWN_EXTERNAL_REQUEST',
                'error_message':'stale unknown result','progress':0,'logs':[],
                'created_at':'9999-12-31T00:00:00Z'})
        self.repo.mutate(save)
        proof={'completed':True,'ordinal':12,'prompt_id':prompt_id,'request_path':str(self.root/'BG12/request.json'),
            'identity':'a'*64,'execution_id':'b'*32,'handler_fingerprint':'c'*12,
            'image_sha256':'d'*64,'response_sha256':'e'*64}
        self.service.start_lock=asyncio.Lock()
        self.service.continue_task=AsyncMock(return_value={'accepted':True,'batch_id':'unit-bg12-batch'})
        self.service._repair_rpa_dependency=AsyncMock(side_effect=AssertionError('completed download must not restart RPA'))
        with patch('app.integrations.production_service.bound_download_proof',return_value=proof):
            result=await self.service.repair(self.task_id)
        self.assertTrue(result['accepted'])
        self.assertEqual(result['action'],'RECOVER_BOUND_BACKGROUND')
        self.assertEqual(result['paid_requests'],0)
        self.service.continue_task.assert_awaited_once_with(
            self.task_id,stage='background',prompt_id=prompt_id,explicit=True)
        self.service._repair_rpa_dependency.assert_not_awaited()
        state=self.repo.state()
        run=next(row for row in state['runs'] if row['id']==run_id)
        self.assertEqual(run['error_code'],'BACKGROUND_RESULT_VERIFIED_PENDING_CONTINUATION')
        task=next(row for row in state['tasks'] if row['id']==self.task_id)
        self.assertNotIn('waiting',task['context']['production'])
        history=task['context']['production']['verified_background_results']
        self.assertEqual(history[0]['original_error_code'],'UNKNOWN_EXTERNAL_REQUEST')
        self.assertEqual(history[0]['image_sha256'],proof['image_sha256'])
