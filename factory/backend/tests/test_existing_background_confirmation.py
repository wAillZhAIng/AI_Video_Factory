"""User-authorized existing-image selection saves intent only; no producer call."""
import copy
import json
import hashlib
from pathlib import Path
from unittest.mock import patch, AsyncMock, Mock
from fastapi import HTTPException
from test_late_bound_manual_person import ManualPersonLateDownloadTests
from app.integrations import production_service as module

class ExistingBackgroundConfirmationTests(ManualPersonLateDownloadTests):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.fixture.proof()
        self.production.rpa_runtime_repair=AsyncMock(side_effect=AssertionError('no consumer or provider at confirmation'))
        self.actual={'task_id':self.task_id,'run_id':'run-unit','execution_id':self.proof['execution_id'],
            'prompt_id':self.proof['prompt_id'],'original_turn':self.proof['prompt_turn_key'],
            'adopted_turn':'new-user-turn','conversation':self.fixture.request['chatgpt_url'],
            'first_review_id':'first-review-unit'}
        patcher=patch.object(module,'EXISTING_BACKGROUND_TARGET',self.actual,create=True)
        patcher.start();self.addCleanup(patcher.stop)
        def seed(state):
            state['tasks'][0]['context']['production']['first_composition']={'status':'PASS','human_review':'APPROVED',
                'review_id':'first-review-unit','person_asset_id':'person-unit'}
        self.repository.mutate(seed)
    async def test_explicit_confirmation_only_records_bound_intent_and_is_idempotent(self):
        before=self.repository.state()
        result=await self.production.confirm_existing_background(self.task_id,True)
        self.assertEqual(result['status'],'PENDING_CAPTURE');self.assertEqual(result['paid_requests'],0)
        after=self.repository.state();saved=after['tasks'][0]['context']['production']['existing_background_adoption']
        self.assertEqual(saved['original_turn'],self.actual['original_turn']);self.assertEqual(saved['adopted_turn'],'new-user-turn')
        self.assertEqual(saved['binding']['decision'],'ADOPT_EXISTING_IMAGE')
        self.assertNotEqual(saved['binding']['export_execution_id'],self.actual['execution_id'])
        self.assertEqual(after['runs'],before['runs']);self.assertEqual(after['batches'],before['batches'])
        self.production.rpa_runtime_repair.assert_not_awaited()
        again=await self.production.confirm_existing_background(self.task_id,True)
        self.assertEqual(result['confirmation_id'],again['confirmation_id'])
    async def test_missing_confirmation_or_changed_person_or_approval_rejected(self):
        for confirm in (False,None):
            with self.assertRaises(HTTPException):await self.production.confirm_existing_background(self.task_id,confirm)
        before=self.repository.state()
        for mutate in (lambda s:s['reviews'][0].update(status='pending'),
                       lambda s:s['tasks'][0]['context']['production'].update(current_person_asset_id='foreign'),
                       lambda s:s['tasks'][0]['context']['production']['first_composition'].update(human_review='REJECTED')):
            self.repository.value=copy.deepcopy(before);self.repository.mutate(mutate)
            with self.assertRaises(HTTPException):await self.production.confirm_existing_background(self.task_id,True)

    async def test_confirmed_selection_produces_specific_unpaid_capture_plan(self):
        await self.production.confirm_existing_background(self.task_id,True)
        state=self.repository.state();task=state['tasks'][0]
        plan=self.production._existing_background_capture_plan(state,task)
        self.assertEqual(plan['action'],'ADOPT_EXISTING_BACKGROUND')
        self.assertTrue(plan['can_auto_repair']);self.assertEqual(plan['paid_requests'],0)
        state['reviews'][0]['status']='pending'
        self.assertFalse(self.production._existing_background_capture_plan(state,task)['can_auto_repair'])

    async def test_tampered_export_identity_or_confirmation_never_produces_ready_plan(self):
        await self.production.confirm_existing_background(self.task_id,True)
        base=self.repository.state()
        for field in ('export_identity','confirmation_id','adopted_turn_key'):
            state=copy.deepcopy(base);task=state['tasks'][0]
            task['context']['production']['existing_background_adoption']['binding'][field]='foreign'
            self.assertFalse(self.production._existing_background_capture_plan(state,task)['can_auto_repair'])

    async def test_one_click_publishes_only_independent_capture_ticket_once(self):
        await self.production.confirm_existing_background(self.task_id,True)
        state=self.repository.state();task=state['tasks'][0]
        plan=self.production._existing_background_capture_plan(state,task)
        with patch('app.integrations.production_service.unresolved_business_tickets',return_value=None), \
             patch.object(self.production,'_existing_background_consumer_ready',return_value=True):
            result=await self.production._queue_existing_background_capture(self.task_id,plan)
            self.assertTrue(result['accepted']);self.assertEqual(result['paid_requests'],0)
            self.assertNotEqual(result['execution_id'],self.actual['execution_id'])
            ticket=self.fixture.queue/(result['execution_id']+'.json')
            self.assertTrue(ticket.is_file())
            again=self.production._existing_background_capture_plan(self.repository.state(),self.repository.state()['tasks'][0])
            self.assertFalse(again['can_auto_repair'])
        self.production.rpa_runtime_repair.assert_not_awaited()

    async def test_original_download_watcher_does_not_compete_with_explicit_choice(self):
        await self.production.confirm_existing_background(self.task_id,True)
        def pending(state):
            state['tasks'][0]['context']['production']['bound_download_recovery']={
                'status':'PENDING','person_asset_id':'person-unit','run_id':'run-unit'}
        self.repository.mutate(pending)
        with patch('app.integrations.production_service.bound_download_proof',side_effect=AssertionError('old watcher must not run')):
            await self.production._resume_completed_bound_downloads()

    async def test_consumer_slot_requires_running_status_and_real_integer_zero(self):
        from app.integrations.shadowbot_runtime_repair import APP_ID,APP_NAME
        client=Mock(); running={'appId':APP_ID,'appName':APP_NAME,'taskId':'only-consumer','status':'running'}
        state={'loggedIn':True,'task':{'running':running,'queueLength':0}}
        client.request.return_value=state
        with patch('app.integrations.shadowbot_runtime_repair.ShadowbotLocalClient',return_value=client), \
             patch('app.integrations.shadowbot_runtime_repair._accepted_empty_name_consumer',return_value={'task_id':'only-consumer'}):
            self.assertTrue(self.production._existing_background_consumer_ready())
            for value in (False,None,1):
                state['task']['queueLength']=value
                self.assertFalse(self.production._existing_background_consumer_ready())
            state['task']['queueLength']=0;running['status']='stopped'
            self.assertFalse(self.production._existing_background_consumer_ready())

    async def test_ready_capture_validation_failure_is_visible_and_not_retried(self):
        await self.production.confirm_existing_background(self.task_id,True)
        saved=self.repository.state()['tasks'][0]['context']['production']['existing_background_adoption']
        response=Path(saved['export_request_path']).parent/'rpa_response.json'
        response.parent.mkdir(parents=True);response.write_text('{"status":"READY"}')
        with patch.object(self.production,'_resume_existing_background_adoption',new=AsyncMock(
                side_effect=HTTPException(409,'EXISTING_BACKGROUND_EVIDENCE_CHANGED'))) as resume:
            await self.production._resume_ready_existing_background_adoptions()
            await self.production._resume_ready_existing_background_adoptions()
        self.assertEqual(resume.await_count,1)
        state=self.repository.state();rec=state['tasks'][0]['context']['production']['existing_background_adoption']
        self.assertEqual(rec['verification_error'],'EXISTING_BACKGROUND_EVIDENCE_CHANGED')
        self.assertEqual(self.production._existing_background_capture_plan(state,state['tasks'][0])['status'],'WAITING_MANUAL')

    async def test_one_click_replays_same_ready_capture_after_ledger_fix_once(self):
        await self.production.confirm_existing_background(self.task_id,True)
        def failed(state):
            state['tasks'][0]['context']['production']['existing_background_adoption']['verification_error']='EXISTING_BACKGROUND_VALIDATION_FAILED'
        self.repository.mutate(failed)
        record=self.repository.state()['tasks'][0]['context']['production']['existing_background_adoption']
        directory=Path(record['export_request_path']).parent;directory.mkdir(parents=True)
        (directory/'adopted_background.png').write_bytes(b'unit-existing-image')
        (directory/'rpa_response.json').write_text(json.dumps({'status':'READY',
            'capture_handler_sha256':record['capture_handler_sha256'], 'capture_policy':'approved-existing-turn-pair-capture-v1'}))
        with patch('app.integrations.existing_background_adoption.LEDGER_SELECTION_POLICY','target-authorization-first-v1',create=True), \
             patch('app.integrations.existing_background_adoption.validate_adoption',return_value={'status':'VALIDATED','adoption_key':'f'*64}), \
             patch('app.integrations.existing_background_adoption.capture_original_ledger',return_value=(b'ledger','e'*64)), \
             patch('app.integrations.production_service.unresolved_business_tickets',return_value=None):
            state=self.repository.state();plan=self.production._existing_background_capture_plan(state,state['tasks'][0])
            self.assertEqual(plan['action'],'RETRY_EXISTING_BACKGROUND_LOCAL_VALIDATION')
            from app.integrations.background_repair import matched_repair
            self.assertEqual(matched_repair(plan)['known_bug_id'],'BG-ADOPTION-LEDGER-APPROVAL-DOC')
            result=await self.production._retry_existing_background_local_validation(self.task_id,plan)
            self.assertTrue(result['accepted']);self.assertEqual(result['paid_requests'],0)
            after=self.repository.state();current=after['tasks'][0]['context']['production']['existing_background_adoption']
            self.assertFalse(current.get('verification_error'))
            self.assertEqual(current['verification_error_history'][0]['error_code'],'EXISTING_BACKGROUND_VALIDATION_FAILED')
            self.assertEqual(len(current['local_validation_replays']),1)
            self.assertFalse((directory/'background_image_request.json').exists())
            self.assertEqual(after['runs'][0]['error_code'],'UNKNOWN_EXTERNAL_REQUEST')
            self.assertFalse(self.production._existing_background_capture_plan(after,after['tasks'][0])['can_auto_repair'])
            self.repository.mutate(lambda s:s['tasks'][0]['context']['production']['existing_background_adoption'].update(
                verification_error='EXISTING_BACKGROUND_VALIDATION_FAILED'))
            spent=self.repository.state()
            self.assertFalse(self.production._existing_background_capture_plan(spent,spent['tasks'][0])['can_auto_repair'])

    async def test_verified_independent_image_registers_and_requeues_original_batch_preserving_unknown(self):
        await self.production.confirm_existing_background(self.task_id,True)
        state=self.repository.state();record=state['tasks'][0]['context']['production']['existing_background_adoption']
        directory=Path(record['export_request_path']).parent;directory.mkdir(parents=True)
        image=directory/'adopted_background.png';image.write_bytes(b'UNIT-ONLY-image')
        digest=hashlib.sha256(image.read_bytes()).hexdigest()
        response={'status':'READY','capture_handler_sha256':record['capture_handler_sha256'],
            'capture_policy':'approved-existing-turn-pair-capture-v1'}
        (directory/'rpa_response.json').write_text(json.dumps(response))
        self.production._fingerprint=lambda *a,**k:'background-fingerprint'
        def register(task,evidence,kind,run_id,*,prompt_id=None):
            row={'id':'independent-image','task_id':task['id'],'type':kind,'status':'READY',
                'registry_status':'registered','sha256':evidence['sha256'],'source_system':evidence['source_system'],
                'storage_path':evidence['path'],'legacy_reference':{**evidence['legacy_reference'],'prompt_id':prompt_id}}
            self.repository.mutate(lambda s:s['assets'].append(row));return row
        self.production.registry.register=register
        old_run=copy.deepcopy(state['runs'][0]);old_batch=state['batches'][0]['id']
        with patch('app.integrations.existing_background_adoption.validate_adoption',return_value={'status':'VALIDATED',
                'image_sha256':digest,'adoption_key':'e'*64}), \
             patch('app.integrations.existing_background_adoption.capture_original_ledger',return_value=(b'unit-ledger','f'*64)), \
             patch('app.integrations.existing_background_adoption.reconciled_existing_background',return_value={
                 'original_run_id':'run-unit','image_asset_id':'independent-image','adoption_key':'e'*64}), \
             patch('app.integrations.production_service.unresolved_business_tickets',return_value=None):
            result=await self.production._resume_existing_background_adoption(self.task_id)
        self.assertTrue(result['accepted']);self.assertEqual(result['batch_id'],old_batch)
        after=self.repository.state();self.assertEqual(after['runs'][0],old_run)
        self.assertEqual(after['runs'][0]['error_code'],'UNKNOWN_EXTERNAL_REQUEST')
        self.assertEqual(after['batches'][0]['status'],'QUEUED')
        selected=after['tasks'][0]['context']['production']['existing_background_adoption']
        self.assertEqual(selected['status'],'CONSUMED');self.assertEqual(selected['resolution']['image_asset_id'],'independent-image')
        self.assertEqual(after['assets'][-1]['source_system'],'MANUAL_EXTERNAL_RETRY')
